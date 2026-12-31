from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Sequence
from typing import Any
from core.grounding.anchor_verifier import compact
from .cleaning import _chapter_heading_parts, _is_chapter_header_cell, _is_chapter_placeholder, _is_empty_format_table_row, _is_pure_blank_signature, _is_table_header_row, _looks_like_noise
from .normalize import _extract_word_outline_product, _is_trusted_word_product_candidate, _norm_table_header, _table_product_column
from .schemas import MAX_UNIT_CHARS, _ACTION_HINT_RE, _AUX_HEADER_NAMES, _CHAPTER_HEAD_RE, _CLAUSE_CODE_RE, _CLAUSE_START_RE, _PRODUCT_HEADER_NAMES, _REQ_HEADER_NAMES, _SEQ_HEADER_NAMES, _SUBSTANTIVE_NUM_UNIT_RE, _TIMELINE_METADATA_RE, _VERIFY_HEADER_NAMES, _WORD_BANNER_RE, _is_strict_must_extract, _marker_level, _pkg_attr, _tender_error, _word_cell_source_text

def _analyze_word_table_columns(
    header_cells: Sequence[dict[str, Any]],
) -> tuple[int | None, int | None, int | None, bool, bool]:
    """Identify semantic grid columns (req, verify, product) in a Word header row."""
    if not _is_table_header_row([str(c.get("text") or "") for c in header_cells]):
        return None, None, None, False, False
    req_cols: list[int] = []
    verify_cols: list[int] = []
    prod_cols: list[int] = []
    seq_cols: list[int] = []
    other_safe = True
    for cell in header_cells:
        if int(cell.get("span", 1)) != 1:
            other_safe = False
            continue
        col = int(cell.get("col", 0))
        label = _norm_table_header(str(cell.get("text") or ""))
        if not label:
            continue
        if label in _REQ_HEADER_NAMES:
            req_cols.append(col)
        elif label in _VERIFY_HEADER_NAMES:
            verify_cols.append(col)
        elif label in _PRODUCT_HEADER_NAMES:
            prod_cols.append(col)
        elif label.lower() in _SEQ_HEADER_NAMES or label in _SEQ_HEADER_NAMES:
            seq_cols.append(col)
        elif label not in _AUX_HEADER_NAMES:
            other_safe = False
    prod_conflict = len(prod_cols) >= 2
    prod_col = prod_cols[0] if len(prod_cols) == 1 else None
    verify_col = verify_cols[0] if len(verify_cols) == 1 else None
    unique_req = len(req_cols) == 1 and other_safe and not len(verify_cols) > 1
    req_col = req_cols[0] if unique_req else None
    return req_col, verify_col, prod_col, prod_conflict, unique_req

def _cell_at_grid_col(row_cells: Sequence[dict[str, Any]], target_col: int) -> dict[str, Any] | None:
    for cell in row_cells:
        col = int(cell.get("col", 0))
        span = int(cell.get("span", 1))
        if col <= target_col < col + span:
            return cell
    return None

def _iter_physical_line_units(units: Iterable[Any], *, max_chunk_chars: int | None = 5000) -> Iterator[Any]:
    """Lazily split source lines or structured Word table cells into independently anchored units."""
    from types import SimpleNamespace
    emitted_count = 0
    active_chapter_id: str | None = None
    pending_outline_product: str | None = None

    def _next_piece(piece: SimpleNamespace) -> SimpleNamespace:
        nonlocal emitted_count
        piece.physical_index = emitted_count
        if not getattr(piece, "ordinal", 0):
            piece.ordinal = emitted_count + 1
        emitted_count += 1
        return piece

    for unit in units:
        meta = getattr(unit, "meta", None) or {}
        block_type = getattr(unit, "block_type", None) or meta.get("block_type")
        chapter_id = getattr(unit, "chapter_id", None)
        chapter_path = getattr(unit, "chapter_path", "")
        chapter_classification = getattr(unit, "chapter_classification", None)
        domain = getattr(unit, "requirement_domain", "technical")
        location_label = str(getattr(unit, "source_page_or_section", None) or getattr(unit, "page_or_section", "") or "")
        unit_segments = list(getattr(unit, "source_segments", ()) or ())
        companion_lines = set(getattr(unit, "companion_lines", ()) or ())
        unit_parsed_ordinal = int(getattr(unit, "ordinal", 0) or 0)

        if chapter_id != active_chapter_id:
            active_chapter_id = chapter_id
            pending_outline_product = None

        if block_type == "paragraph":
            raw = str(getattr(unit, "raw_text", "") or "")
            lines = [line.strip() for line in raw.splitlines() if line.strip()]
            outline_level = getattr(unit, "outline_level", meta.get("outline_level"))
            if (
                outline_level is not None
                and int(outline_level) >= 1
                and domain == "technical"
                and chapter_classification != "commercial_core"
                and len(lines) == 1
            ):
                outline_prod = _extract_word_outline_product(lines[0])
                if outline_prod is not None:
                    pending_outline_product = outline_prod
                    continue
            if (
                outline_level is not None
                and len(lines) == 1
                and not _marker_level(lines[0])
                and not _CLAUSE_CODE_RE.search(lines[0])
                and _CHAPTER_HEAD_RE.match(lines[0])
            ):
                pending_outline_product = None
                continue
            pending_outline_product = None
            block_index = meta.get("block_index")
            has_line_index_tags = any("merged_line_index" in s for s in unit_segments)
            for line_index, line in enumerate(lines):
                if has_line_index_tags:
                    line_segs = [dict(s) for s in unit_segments if int(s.get("merged_line_index", -1)) == line_index]
                elif len(lines) == 1 and unit_segments:
                    line_segs = [dict(s) for s in unit_segments]
                else:
                    non_synth_segs = [dict(s) for s in unit_segments if not s.get("synthetic")]
                    line_segs = [non_synth_segs[line_index]] if line_index < len(non_synth_segs) else []
                if not line_segs:
                    line_segs = [{
                        "parsed_ordinal": unit_parsed_ordinal,
                        "page": location_label,
                        "start": 0,
                        "end": len(line),
                        "block_index": block_index,
                        "line_index": line_index,
                        "source": "companion_docx" if line in companion_lines else "primary",
                        "synthetic": False,
                    }]
                non_synth_line_segs = [s for s in line_segs if not s.get("synthetic")]
                is_comp_line = (
                    (bool(non_synth_line_segs) and all(s.get("source") == "companion_docx" for s in non_synth_line_segs))
                    or (line in companion_lines)
                )
                line_spans: list[dict[str, Any]] = []
                text_cursor = 0
                for seg_item in line_segs:
                    if seg_item.get("synthetic"):
                        sep_txt = str(seg_item.get("text") or "")
                        if sep_txt and line[text_cursor:text_cursor + len(sep_txt)] == sep_txt:
                            text_cursor += len(sep_txt)
                        continue
                    seg_len = max(0, int(seg_item.get("end", 0)) - int(seg_item.get("start", 0)))
                    if seg_len > 0 and text_cursor + seg_len <= len(line):
                        seg_piece_text = line[text_cursor:text_cursor + seg_len]
                        text_cursor += seg_len
                    else:
                        seg_piece_text = line if len(non_synth_line_segs) == 1 else str(seg_item.get("text") or "")
                    line_spans.append({
                        "role": "paragraph",
                        "page_or_section": seg_item.get("page", location_label),
                        "parsed_ordinal": int(seg_item.get("parsed_ordinal", unit_parsed_ordinal) or unit_parsed_ordinal),
                        "page": seg_item.get("page", location_label),
                        "start": int(seg_item.get("start", 0)),
                        "end": int(seg_item.get("end", len(seg_piece_text))),
                        "block_index": seg_item.get("block_index", block_index),
                        "line_index": line_index,
                        "source": seg_item.get("source", "primary"),
                        "text": seg_piece_text,
                    })
                first_block = next((s.get("block_index") for s in non_synth_line_segs if s.get("block_index") is not None), block_index)
                if max_chunk_chars is not None and max_chunk_chars > 0:
                    while len(line) > max_chunk_chars:
                        yield _next_piece(SimpleNamespace(
                            raw_text=line[:max_chunk_chars],
                            chapter_id=chapter_id,
                            chapter_path=chapter_path,
                            chapter_classification=chapter_classification,
                            requirement_domain=domain,
                            section_path=getattr(unit, "section_path", None) or location_label,
                            page_or_section=location_label,
                            product_candidates=[],
                            evidence_spans=list(line_spans),
                            source_segments=list(line_segs),
                            source_cell_coords={
                                "page_or_section": location_label,
                                "block_index": first_block,
                                "line_index": line_index,
                            },
                            is_word_structured=True,
                            word_req_cell_mode=False,
                            is_companion_only=is_comp_line,
                            must_extract=False,
                            ordinal=getattr(unit, "ordinal", 0) + emitted_count,
                        ))
                        line = line[max_chunk_chars:]
                if not line.strip():
                    continue
                yield _next_piece(SimpleNamespace(
                    raw_text=line,
                    chapter_id=chapter_id,
                    chapter_path=chapter_path,
                    chapter_classification=chapter_classification,
                    requirement_domain=domain,
                    section_path=getattr(unit, "section_path", None) or location_label,
                    page_or_section=location_label,
                    product_candidates=[],
                    evidence_spans=line_spans,
                    source_segments=list(line_segs),
                    source_cell_coords={
                        "page_or_section": location_label,
                        "block_index": first_block,
                        "line_index": line_index,
                    },
                    is_word_structured=True,
                    word_req_cell_mode=False,
                    is_companion_only=is_comp_line,
                    must_extract=_is_strict_must_extract(line),
                    ordinal=getattr(unit, "ordinal", 0) + emitted_count,
                ))
            continue

        struct_rows = getattr(unit, "table_rows", None)
        if block_type == "table" and isinstance(struct_rows, list) and struct_rows:
            block_index = meta.get("block_index")
            heading_product = pending_outline_product if domain == "technical" else None
            pending_outline_product = None

            banner_product: str | None = None
            start_idx = 0
            first_row = struct_rows[0]
            first_cells = first_row.get("cells") or []
            max_width = max(
                (
                    max(
                        (int(c.get("col", 0)) + int(c.get("span", 1))
                         for c in (r.get("cells") or [])),
                        default=int(r.get("grid_before", 0)),
                    ) + int(r.get("grid_after", 0))
                    for r in struct_rows
                ),
                default=0,
            )
            is_full_width_banner = (
                len(first_cells) == 1
                and max_width >= 2
                and int(first_row.get("grid_before", 0)) == 0
                and int(first_row.get("grid_after", 0)) == 0
                and int(first_cells[0].get("col", 0)) == 0
                and int(first_cells[0].get("span", 1)) >= max_width
            )
            if len(first_cells) == 1 and len(struct_rows) >= 2:
                first_text = str(first_cells[0].get("text") or "").strip()
                has_clause_signal = (
                    "★" in first_text
                    or "▲" in first_text
                    or bool(_CLAUSE_CODE_RE.search(first_text))
                )
                banner_match = _WORD_BANNER_RE.match(first_text) if not has_clause_signal else None
                if banner_match:
                    if is_full_width_banner:
                        candidate = banner_match.group("prod").strip()
                        if domain == "technical" and _is_trusted_word_product_candidate(candidate):
                            banner_product = candidate
                        start_idx = 1
                    else:
                        next_cells = struct_rows[1].get("cells") or []
                        _, _, _, _, next_use_req_cell_mode = _analyze_word_table_columns(next_cells)
                        next_is_header = _is_table_header_row([str(c.get("text") or "") for c in next_cells])
                        if next_use_req_cell_mode or next_is_header:
                            start_idx = 1

            header_cells = (struct_rows[start_idx].get("cells") or []) if start_idx < len(struct_rows) else []
            req_col, verify_col, prod_col, prod_conflict, use_req_cell_mode = _analyze_word_table_columns(header_cells)
            if use_req_cell_mode and req_col is not None and hasattr(unit, "__dict__"):
                unit.word_req_cell_mode = True
            has_header = _is_table_header_row([str(c.get("text") or "") for c in header_cells])
            data_start = start_idx + 1 if has_header else start_idx
            active_vmerge_prod = ""
            is_scoring_table = (
                domain == "commercial"
                and any(tok in str(chapter_path or "") for tok in ("评分", "评审", "评标"))
            )

            for row_meta in struct_rows[data_start:]:
                row_cells = row_meta.get("cells") or []
                row_index = int(row_meta.get("row_index", 0))
                row_col_prod: str | None = None
                if prod_col is not None and not prod_conflict:
                    prod_cell = _cell_at_grid_col(row_cells, prod_col)
                    if prod_cell is not None:
                        vmerge_state = prod_cell.get("vmerge")
                        raw_prod = str(prod_cell.get("text") or "").strip()
                        if vmerge_state == "restart":
                            active_vmerge_prod = raw_prod
                        elif vmerge_state == "continue":
                            raw_prod = active_vmerge_prod
                        else:
                            active_vmerge_prod = ""
                        if _is_trusted_word_product_candidate(raw_prod):
                            row_col_prod = raw_prod

                row_candidates: list[str] = []
                if domain == "technical" and not prod_conflict:
                    distinct_sources: list[str] = []
                    for src in (heading_product, banner_product, row_col_prod):
                        if src and not any(compact(src) == compact(prev) for prev in distinct_sources):
                            distinct_sources.append(src)
                    if len(distinct_sources) == 1:
                        only = distinct_sources[0]
                        if (heading_product and banner_product) or row_col_prod or (banner_product and not heading_product):
                            row_candidates = [only]
                # Evidence conflicts across heading / banner / explicit column resolve to empty.

                if use_req_cell_mode and req_col is not None:
                    req_cell = _cell_at_grid_col(row_cells, req_col)
                    req_clean = str(req_cell.get("text") or "").strip() if req_cell is not None else ""
                    if req_cell is None or int(req_cell.get("span", 1)) > 1 and not req_clean:
                        continue
                    if not req_clean or _is_chapter_header_cell(req_clean) or _is_chapter_placeholder(req_clean):
                        continue
                    req_source = _word_cell_source_text(req_cell)
                    verify_cell = _cell_at_grid_col(row_cells, verify_col) if verify_col is not None else None
                    verify_clean = str(verify_cell.get("text") or "").strip() if verify_cell is not None else ""
                    verify_source = _word_cell_source_text(verify_cell) if verify_cell is not None else ""
                    spans: list[dict[str, Any]] = [{
                        "role": "requirement",
                        "page_or_section": location_label,
                        "parsed_ordinal": int(req_cell.get("parsed_ordinal", unit_parsed_ordinal) or unit_parsed_ordinal),
                        "page": req_cell.get("page", location_label),
                        "block_index": block_index,
                        "row_index": row_index,
                        "col": int(req_cell.get("col", 0)),
                        "span": int(req_cell.get("span", 1)),
                        "start": int(req_cell.get("start", 0)),
                        "end": int(req_cell.get("end", 0)),
                        "text": req_source,
                    }]
                    if verify_cell is not None and verify_clean:
                        spans.append({
                            "role": "verification_method",
                            "page_or_section": location_label,
                            "parsed_ordinal": int(verify_cell.get("parsed_ordinal", unit_parsed_ordinal) or unit_parsed_ordinal),
                            "page": verify_cell.get("page", location_label),
                            "block_index": block_index,
                            "row_index": row_index,
                            "col": int(verify_cell.get("col", 0)),
                            "span": int(verify_cell.get("span", 1)),
                            "start": int(verify_cell.get("start", 0)),
                            "end": int(verify_cell.get("end", 0)),
                            "text": verify_source,
                        })
                    yield _next_piece(SimpleNamespace(
                        raw_text=req_source,
                        verification_method=verify_clean,
                        table_product_header=row_candidates[0] if len(row_candidates) == 1 else None,
                        chapter_id=chapter_id,
                        chapter_path=chapter_path,
                        chapter_classification=chapter_classification,
                        requirement_domain=domain,
                        section_path=getattr(unit, "section_path", None) or location_label,
                        page_or_section=location_label,
                        product_candidates=row_candidates,
                        evidence_spans=spans,
                        source_segments=[{
                            "parsed_ordinal": int(req_cell.get("parsed_ordinal", unit_parsed_ordinal) or unit_parsed_ordinal),
                            "page": req_cell.get("page", location_label),
                            "start": int(req_cell.get("start", 0)),
                            "end": int(req_cell.get("end", 0)),
                            "block_index": block_index,
                            "row_index": row_index,
                            "col": int(req_cell.get("col", 0)),
                            "span": int(req_cell.get("span", 1)),
                            "source": "primary",
                            "synthetic": False,
                        }],
                        source_cell_coords={
                            "page_or_section": location_label,
                            "block_index": block_index,
                            "row_index": row_index,
                            "col": int(req_cell.get("col", 0)),
                            "span": int(req_cell.get("span", 1)),
                        },
                        is_word_structured=True,
                        word_req_cell_mode=True,
                        is_companion_only=False,
                        must_extract=_is_strict_must_extract(req_source),
                        ordinal=getattr(unit, "ordinal", 0) + emitted_count,
                    ))
                    continue

                line = " | ".join(
                    re.sub(r"\s*\n+\s*", " ", str(cell.get("text") or "").strip())
                    for cell in row_cells
                ).strip()
                if not line:
                    continue
                first_col = int(row_cells[0].get("col", 0)) if row_cells else 0
                first_span = int(row_cells[0].get("span", 1)) if row_cells else 1
                spans = [{
                    "role": "row_cell",
                    "page_or_section": location_label,
                    "parsed_ordinal": int(cell.get("parsed_ordinal", unit_parsed_ordinal) or unit_parsed_ordinal),
                    "page": cell.get("page", location_label),
                    "block_index": block_index,
                    "row_index": row_index,
                    "col": int(cell.get("col", 0)),
                    "span": int(cell.get("span", 1)),
                    "start": int(cell.get("start", 0)),
                    "end": int(cell.get("end", 0)),
                    "text": _word_cell_source_text(cell),
                } for cell in row_cells if str(cell.get("text") or "").strip()]
                non_empty_row_cells = [cell for cell in row_cells if str(cell.get("text") or "").strip()]
                row_segs: list[dict[str, Any]] = []
                for rc_idx, cell in enumerate(non_empty_row_cells):
                    if rc_idx > 0:
                        row_segs.append({
                            "synthetic": True,
                            "source": "synthetic",
                            "text": " | ",
                            "start": 0,
                            "end": 3,
                        })
                    row_segs.append({
                        "parsed_ordinal": int(cell.get("parsed_ordinal", unit_parsed_ordinal) or unit_parsed_ordinal),
                        "page": cell.get("page", location_label),
                        "start": int(cell.get("start", 0)),
                        "end": int(cell.get("end", 0)),
                        "block_index": block_index,
                        "row_index": row_index,
                        "col": int(cell.get("col", 0)),
                        "span": int(cell.get("span", 1)),
                        "source": "primary",
                        "synthetic": False,
                    })
                yield _next_piece(SimpleNamespace(
                    raw_text=line[:max_chunk_chars] if (max_chunk_chars is not None and max_chunk_chars > 0) else line,
                    table_product_header=row_candidates[0] if len(row_candidates) == 1 else None,
                    chapter_id=chapter_id,
                    chapter_path=chapter_path,
                    chapter_classification=chapter_classification,
                    requirement_domain=domain,
                    section_path=getattr(unit, "section_path", None) or location_label,
                    page_or_section=location_label,
                    product_candidates=row_candidates,
                    evidence_spans=spans,
                    source_segments=row_segs,
                    source_cell_coords={
                        "page_or_section": location_label,
                        "block_index": block_index,
                        "row_index": row_index,
                        "col": first_col,
                        "span": first_span,
                    },
                    is_word_structured=True,
                    word_req_cell_mode=False,
                    is_companion_only=False,
                    must_extract=_is_strict_must_extract(line, is_scoring_table=is_scoring_table),
                    ordinal=getattr(unit, "ordinal", 0) + emitted_count,
                ))
            continue

        raw = str(getattr(unit, "raw_text", "") or "")
        lines = raw.splitlines() or [raw]
        is_table_unit = location_label.startswith(("表格", "工作表"))
        header = [part.strip() for part in lines[0].split("|")] if (is_table_unit and lines) else []
        product_column = _table_product_column(header) if is_table_unit else None
        primary_segs = [s for s in unit_segments if not s.get("synthetic")]
        for line_index, line in enumerate(lines):
            cells = [part.strip() for part in line.split("|")]
            product = (cells[product_column] if line_index > 0 and product_column is not None
                       and product_column < len(cells) else "")
            product_candidates = [product] if _pkg_attr("_is_valid_product_name")(product) else []
            seg = primary_segs[line_index] if line_index < len(primary_segs) else {
                "parsed_ordinal": unit_parsed_ordinal,
                "page": location_label,
                "start": 0,
                "end": len(line),
                "source": "companion_docx" if line in companion_lines else "primary",
                "synthetic": False,
            }
            is_comp_line = (seg.get("source") == "companion_docx") or (line in companion_lines)
            if max_chunk_chars is not None and max_chunk_chars > 0:
                while len(line) > max_chunk_chars:
                    yield _next_piece(SimpleNamespace(
                        raw_text=line[:max_chunk_chars],
                        chapter_id=chapter_id,
                        chapter_path=chapter_path,
                        chapter_classification=chapter_classification,
                        requirement_domain=domain,
                        section_path=getattr(unit, "section_path", None) or location_label,
                        page_or_section=location_label,
                        product_candidates=product_candidates,
                        source_segments=[seg],
                        is_companion_only=is_comp_line,
                        ordinal=getattr(unit, "ordinal", 0) + emitted_count,
                    ))
                    line = line[max_chunk_chars:]
            if not line.strip():
                continue
            yield _next_piece(SimpleNamespace(
                raw_text=line,
                chapter_id=chapter_id,
                chapter_path=chapter_path,
                chapter_classification=chapter_classification,
                requirement_domain=domain,
                section_path=getattr(unit, "section_path", None) or location_label,
                page_or_section=location_label,
                product_candidates=product_candidates,
                source_segments=[seg],
                is_companion_only=is_comp_line,
                ordinal=getattr(unit, "ordinal", 0) + emitted_count,
            ))

def _physical_line_units(units: Iterable[Any], *, max_chunk_chars: int | None = 5000) -> list[Any]:
    """Split every source line or structured Word table cell into an independently anchored physical unit."""
    return list(_pkg_attr("_iter_physical_line_units")(units, max_chunk_chars=max_chunk_chars))

def _is_pdf_heading_only(line: str) -> bool:
    if "★" in line or "▲" in line or _CLAUSE_CODE_RE.search(line):
        return False
    parts = _chapter_heading_parts(line)
    if parts is None:
        return False
    label, rest = parts
    if "章" in label or "节" in label:
        return True
    return (not _ACTION_HINT_RE.search(rest)
            and not _SUBSTANTIVE_NUM_UNIT_RE.search(rest)
            and not re.search(r"[。！？；;]", line))

def _iter_pdf_physical_units(units: Iterable[Any]) -> Iterator[Any]:
    """Incrementally join PDF line wraps within a physical clause while enforcing O(n) memory and 48k cap."""
    from types import SimpleNamespace

    def substantive(line: str) -> bool:
        if _is_pure_blank_signature(line) or _is_empty_format_table_row(line):
            return False
        return bool(_ACTION_HINT_RE.search(line) or re.search(
            r"具备|兼容|不少于|不低于|不高于|不超过|[★▲≥≤]|\d|"
            r"[一二三四五六七八九十百]+(?:年|个月|天|小时|台|套)|"
            r"^(?:供货地点|交付地点|服务地点|项目地点|预算|数量)\s*[：:]", line))

    emitted_count = 0

    def _process_unit(unit: Any) -> Iterator[Any]:
        pending: list[str] = []
        pending_chars = 0
        pending_segments: list[dict[str, Any]] = []
        pending_pipe_count = 0
        pending_col_count = 0
        product_col_parts: list[str] = []
        product_col_len = 0
        product_col_dead = False
        sealed_product_candidates: list[str] | None = None
        numbered = False
        pending_is_table = False
        pending_source: str | None = None
        table_header_cols: int | None = None
        table_product_col: int | None = None
        hard_breaks = set(getattr(unit, "hard_breaks", ()) or ())
        unit_segments = [s for s in (getattr(unit, "source_segments", ()) or ()) if not s.get("synthetic")]
        companion_lines = set(getattr(unit, "companion_lines", ()) or ())
        unit_parsed_ordinal = int(getattr(unit, "ordinal", 0) or 0)
        unit_page_label = str(getattr(unit, "page_or_section", "") or "")

        def _add_product_frag(frag: str) -> None:
            nonlocal product_col_len, product_col_dead
            if product_col_dead or table_product_col is None or sealed_product_candidates is not None:
                return
            clean_frag = frag.strip()
            if not clean_frag:
                return
            next_len = product_col_len + (1 if product_col_parts else 0) + len(clean_frag)
            if next_len > 120:
                product_col_dead = True
                product_col_parts.clear()
                product_col_len = 0
                return
            product_col_parts.append(clean_frag)
            product_col_len = next_len

        def _seal_product_col(*, is_table: bool | None = None) -> list[str]:
            nonlocal product_col_len, sealed_product_candidates
            if sealed_product_candidates is not None:
                return list(sealed_product_candidates)
            table_flag = pending_is_table if is_table is None else is_table
            if table_flag and not product_col_dead and product_col_parts:
                candidate = " ".join(product_col_parts).strip()
                sealed_product_candidates = [candidate] if _pkg_attr("_is_valid_product_name")(candidate) else []
            else:
                sealed_product_candidates = []
            product_col_parts.clear()
            product_col_len = 0
            return list(sealed_product_candidates)

        def _append_pending(line_str: str, seg_meta: dict[str, Any], cells: Sequence[str]) -> None:
            nonlocal pending_chars, pending_pipe_count, pending_col_count, pending_source
            added = (1 if pending else 0) + len(line_str)
            if pending_chars + added > MAX_UNIT_CHARS:
                raise _tender_error(
                    "TENDER_UNIT_LIMIT",
                    "单个段落或单元格异常过长。拆开该内容后更换文件。",
                    details={"reason": "abnormal_unit", "max_unit_chars": pending_chars + added},
                )
            if not pending:
                cols = cells if cells else [line_str]
                pending_col_count = len(cols)
                if cells and table_product_col is not None and table_product_col < pending_col_count:
                    _add_product_frag(cols[table_product_col])
                    if pending_col_count - 1 > table_product_col:
                        _seal_product_col(is_table=True)
                pending_source = str(seg_meta.get("source") or "primary")
            else:
                if cells:
                    if pending_col_count == 0:
                        pending_col_count = 1
                    if table_product_col == pending_col_count - 1 and cells[0]:
                        _add_product_frag(cells[0])
                    for c in cells[1:]:
                        col_idx = pending_col_count
                        pending_col_count += 1
                        if table_product_col == col_idx - 1:
                            _seal_product_col(is_table=True)
                        if table_product_col == col_idx and c:
                            _add_product_frag(c)
                else:
                    if pending_col_count == 0:
                        pending_col_count = 1
                    if pending_is_table and table_product_col == pending_col_count - 1 and line_str:
                        _add_product_frag(line_str)
            pending.append(line_str)
            pending_chars += added
            pending_segments.append(seg_meta)
            pending_pipe_count += len(cells) if cells else 1

        def flush(current_unit: Any = unit) -> Any | None:
            nonlocal emitted_count, pending, pending_chars, pending_segments
            nonlocal pending_pipe_count, pending_col_count, product_col_len, product_col_dead
            nonlocal sealed_product_candidates, numbered, pending_is_table, pending_source
            if not pending:
                return None
            joined = "\n".join(pending)
            if len(joined) > MAX_UNIT_CHARS:
                raise _tender_error(
                    "TENDER_UNIT_LIMIT",
                    "单个段落或单元格异常过长。拆开该内容后更换文件。",
                    details={"reason": "abnormal_unit", "max_unit_chars": len(joined)},
                )
            is_comp_only = bool(pending_segments) and all(
                seg.get("source") == "companion_docx" for seg in pending_segments
            )
            resolved_products = _seal_product_col()
            phys_idx = emitted_count
            emitted_count += 1
            res = SimpleNamespace(
                raw_text=joined,
                chapter_id=getattr(current_unit, "chapter_id", None),
                chapter_path=getattr(current_unit, "chapter_path", ""),
                chapter_classification=getattr(current_unit, "chapter_classification", None),
                requirement_domain=getattr(current_unit, "requirement_domain", "technical"),
                section_path=(
                    getattr(current_unit, "chapter_path", None)
                    or getattr(current_unit, "section_path", None)
                    or getattr(current_unit, "page_or_section", "")
                ),
                page_or_section=getattr(current_unit, "page_or_section", ""),
                product_candidates=resolved_products,
                source_segments=list(pending_segments),
                is_companion_only=is_comp_only,
                physical_index=phys_idx,
                ordinal=phys_idx + 1,
            )
            pending = []
            pending_chars = 0
            pending_segments = []
            pending_pipe_count = 0
            pending_col_count = 0
            product_col_parts.clear()
            product_col_len = 0
            product_col_dead = False
            sealed_product_candidates = None
            numbered = False
            pending_is_table = False
            pending_source = None
            return res

        lines = str(getattr(unit, "raw_text", "") or "").splitlines()
        seg_cursor = 0
        for line_index, raw in enumerate(lines):
            if line_index in hard_breaks and (flushed := flush()) is not None:
                yield flushed
            line = raw.strip()
            if not line:
                if (flushed := flush()) is not None:
                    yield flushed
                continue
            seg_meta = (
                unit_segments[seg_cursor]
                if seg_cursor < len(unit_segments)
                else {
                    "parsed_ordinal": unit_parsed_ordinal,
                    "page": unit_page_label,
                    "start": 0,
                    "end": len(raw),
                    "source": "companion_docx" if line in companion_lines else "primary",
                    "synthetic": False,
                }
            )
            seg_cursor += 1
            line_source = str(seg_meta.get("source") or "primary")
            if pending and pending_source is not None and line_source != pending_source and (flushed := flush()) is not None:
                yield flushed
            if _is_pdf_heading_only(line):
                if (flushed := flush()) is not None:
                    yield flushed
                continue
            raw_cells = [part.strip() for part in line.split("|")] if "|" in line else []
            if raw_cells and _is_table_header_row(raw_cells):
                if (flushed := flush()) is not None:
                    yield flushed
                table_header_cols = len(raw_cells)
                table_product_col = _table_product_column(raw_cells)
                continue
            if _is_pure_blank_signature(line) or _is_empty_format_table_row(line):
                if (flushed := flush()) is not None:
                    yield flushed
                continue
            first_nonempty = next((cell for cell in raw_cells if cell), "") if line.startswith("|") else ""
            is_blank_col_new_row = bool(
                pending and pending_is_table and line.startswith("|") and (
                    (table_header_cols is not None and pending_pipe_count >= table_header_cols)
                    or (len(raw_cells) >= 3 and pending_pipe_count >= len(raw_cells)
                        and bool(first_nonempty)
                        and not re.match(r"^\d+(?:\.\d+)?\s*(?:台|套|个|条|项|年|个月|天|%|小时|Gbps|Mbps|TB|GB)\b", first_nonempty))
                )
            )
            starts_cont_col = bool(pending and pending_is_table and line.startswith("|") and not is_blank_col_new_row)
            starts_clause = bool(_CLAUSE_START_RE.match(line))
            starts_new_table_row = bool(
                is_blank_col_new_row or (
                    raw_cells and not line.startswith("|")
                    and (bool(re.match(r"^\s*[（(]?\d{1,4}[）).、]?\s*\|", line))
                         or (len([cell for cell in raw_cells if cell]) >= 2
                             and (not pending or not pending_is_table
                                  or table_header_cols is None
                                  or pending_pipe_count >= table_header_cols)))
                )
            )
            if starts_cont_col:
                _append_pending(line, seg_meta, raw_cells)
                continue
            if starts_new_table_row:
                if (flushed := flush()) is not None:
                    yield flushed
                _append_pending(line, seg_meta, raw_cells)
                numbered = True
                pending_is_table = True
                continue
            if starts_clause:
                if (flushed := flush()) is not None:
                    yield flushed
                _append_pending(line, seg_meta, raw_cells)
                numbered = True
                pending_is_table = bool(raw_cells)
                continue
            kv_spec_line = bool(not raw_cells and re.match(r"^[^|]{1,64}[:：]\s*\S+", line))
            prev_kv_spec = bool(pending and not pending_is_table and re.match(r"^[^|]{1,64}[:：]\s*\S+", pending[-1]))
            if pending:
                if (pending_is_table and raw_cells
                        and (table_header_cols is None or pending_col_count < table_header_cols)):
                    _append_pending(line, seg_meta, raw_cells)
                    continue
                if ((re.search(r"[。！？]\s*$", pending[-1])
                        or (not numbered and re.search(r"[；;]\s*$", pending[-1]))
                        or kv_spec_line
                        or (prev_kv_spec and not re.match(r"^(?:的|及|与|和|或|\d+%)", line)))
                        and (flushed := flush()) is not None):
                    yield flushed
                if pending:
                    _append_pending(line, seg_meta, raw_cells)
                elif not _TIMELINE_METADATA_RE.match(line) and substantive(line):
                    _append_pending(line, seg_meta, raw_cells)
                    pending_is_table = bool(raw_cells)
            elif (not _TIMELINE_METADATA_RE.match(line) and not _looks_like_noise(line, set())
                  and substantive(line)):
                _append_pending(line, seg_meta, raw_cells)
                pending_is_table = bool(raw_cells)
        if (flushed := flush()) is not None:
            yield flushed

    for unit in units:
        yield from _process_unit(unit)

def _pdf_physical_units(units: Iterable[Any]) -> list[Any]:
    """Join PDF line wraps within a physical clause while retaining its source page."""
    return list(_iter_pdf_physical_units(units))

