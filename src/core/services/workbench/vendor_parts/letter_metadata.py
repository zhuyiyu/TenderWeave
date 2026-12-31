"""Tender letter metadata dataclasses and source metadata extraction."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, cast

from core.contracts.workbench import SourceRef
from core.errors import (
    InvalidInputError,
    InvalidStateError,
    NotFoundError,
    ScopeDeniedError,
    SourceChangedError,
)
from core.models import Scope
from core.services.workbench.repository import StaleRevisionError, json_load


@dataclass(frozen=True)
class LetterField[T]:
    value: T
    source_ref: SourceRef
    locator: dict[str, Any]
    quote: str

@dataclass(frozen=True)
class TenderLetterMeta:
    purchaser: LetterField[str] | None = None
    project_name: LetterField[str] | None = None
    project_code: LetterField[str] | None = None
    validity: LetterField[int] | None = None
    delivery: LetterField[int] | None = None
    sample_table: Any = None
    conflicted_fields: frozenset[str] = frozenset()


class VendorLetterMetadataMixin:
    @staticmethod
    def _checklist_metadata(conn, paths, scope: Scope, *, baseline_revision: int) -> TenderLetterMeta:
        import copy
        import io
        from docx import Document
        from docx.oxml.ns import qn as _qn

        source = conn.execute(
            "SELECT source_doc_id,version,sha256 FROM sources WHERE project_id=? AND lot_id=? "
            "AND source_kind='procurement' AND ingest_state='indexed' ORDER BY created_at DESC LIMIT 1",
            (scope.project_id, scope.lot_id),
        ).fetchone()
        state = conn.execute(
            "SELECT baseline_revision FROM lot_workbench_state WHERE project_id=? AND lot_id=?",
            (scope.project_id, scope.lot_id),
        ).fetchone()
        if state is None or int(state["baseline_revision"]) != baseline_revision:
            raise StaleRevisionError("招标基线已更新，请刷新后重试")
        if source is None:
            return TenderLetterMeta()
        source_ref = SourceRef(
            source_doc_id=source["source_doc_id"], version=int(source["version"]), sha256=source["sha256"]
        )
        try:
            from core.services.document.outline_state import read_registered_source_bytes

            main_data = read_registered_source_bytes(conn, paths, scope, source_ref.source_doc_id)
            if hashlib.sha256(main_data).hexdigest() != source_ref.sha256:
                return TenderLetterMeta()
        except (
            InvalidStateError,
            InvalidInputError,
            NotFoundError,
            ScopeDeniedError,
            SourceChangedError,
            OSError,
            ValueError,
        ):
            return TenderLetterMeta()
        units = conn.execute(
            "SELECT page_or_section,ordinal,raw_text FROM source_units WHERE project_id=? AND lot_id=? "
            "AND source_doc_id=? ORDER BY ordinal",
            (scope.project_id, scope.lot_id, source_ref.source_doc_id),
        )
        fields: dict[str, list[LetterField[Any]]] = {
            key: [] for key in ("purchaser", "project_name", "project_code", "validity", "delivery")
        }

        def add(
            field: str,
            value: Any,
            ref: SourceRef,
            unit: Any,
            quote: str,
            *,
            row: int | None = None,
            col: int | None = None,
        ) -> None:
            cleaned = str(value or "").strip()
            if (
                value is not None
                and cleaned
                and quote
                and not re.fullmatch(r"[_—\-\s（）()]+", cleaned)
                and not re.search(r"待填|待补充|未填写", cleaned)
            ):
                locator: dict[str, Any] = {
                    "page_or_section": unit["page_or_section"],
                    "ordinal": int(unit["ordinal"]),
                }
                if row is not None and col is not None:
                    locator["row"] = int(row)
                    locator["col"] = int(col)
                fields[field].append(LetterField(value=value, source_ref=ref, locator=locator, quote=quote))

        docx_table_rows: dict[str, list[tuple[int, list[tuple[int, str]]]]] = {}
        import importlib
        import zipfile
        import xml.etree.ElementTree as ET
        from docx.opc.exceptions import PackageNotFoundError

        lxml_xml_error = cast(
            type[Exception], getattr(importlib.import_module("lxml.etree"), "XMLSyntaxError", ValueError)
        )
        ooxml_bad_errors: tuple[type[BaseException], ...] = (
            KeyError,
            zipfile.BadZipFile,
            PackageNotFoundError,
            ET.ParseError,
            lxml_xml_error,
            InvalidInputError,
            NotFoundError,
            ScopeDeniedError,
            OSError,
            ValueError,
        )
        MAX_DOCX_GRID_COLS = 64
        MAX_DOCX_ROW_CELLS = 64
        MAX_DOCX_TABLE_CELLS = 20_000
        if main_data.startswith(b"PK"):
            try:
                import io
                from docx import Document
                from core.services.parser import SourceParser

                clean_main, _ = SourceParser().sanitize_word_ooxml(main_data)
                main_doc = Document(io.BytesIO(clean_main))

                def _xml_grid_int(elem: Any, default: int) -> int:
                    if elem is None:
                        return default
                    raw_attr = elem.get(_qn("w:val"))
                    if raw_attr is None or raw_attr == "":
                        return default
                    try:
                        val = int(raw_attr)
                    except (TypeError, ValueError, OverflowError) as exc:
                        raise ValueError("invalid grid attr") from exc
                    if val < 0 or val > MAX_DOCX_GRID_COLS:
                        raise ValueError("grid attr exceeds cap")
                    return val

                non_empty_tbl_idx = 0
                for tbl in main_doc.tables:
                    tbl_grid = tbl._tbl.find(_qn("w:tblGrid"))
                    if tbl_grid is not None and len(tbl_grid.findall(_qn("w:gridCol"))) > MAX_DOCX_GRID_COLS:
                        raise ValueError("grid cols exceed cap")
                    mapped_rows: list[tuple[int, list[tuple[int, str]]]] = []
                    total_cells = 0
                    for r_idx, tr in enumerate(tbl._tbl.findall(_qn("w:tr")), start=1):
                        trPr = tr.find(_qn("w:trPr"))
                        grid_before = _xml_grid_int(trPr.find(_qn("w:gridBefore")) if trPr is not None else None, 0)
                        grid_after = _xml_grid_int(trPr.find(_qn("w:gridAfter")) if trPr is not None else None, 0)
                        tcs = tr.findall(_qn("w:tc"))
                        if len(tcs) > MAX_DOCX_ROW_CELLS:
                            raise ValueError("row cells exceed cap")
                        col_cursor = 1 + grid_before
                        entries: list[tuple[int, str]] = []
                        for tc in tcs:
                            tcPr = tc.find(_qn("w:tcPr"))
                            grid_span = _xml_grid_int(tcPr.find(_qn("w:gridSpan")) if tcPr is not None else None, 1)
                            grid_span = max(1, grid_span)
                            if col_cursor + grid_span - 1 + grid_after > MAX_DOCX_ROW_CELLS:
                                raise ValueError("row width exceeds cap")
                            cell_text = "\n".join(
                                "".join(t.text or "" for t in p.iterfind(f".//{_qn('w:t')}"))
                                for p in tc.findall(_qn("w:p"))
                            )
                            entries.append((col_cursor, cell_text))
                            col_cursor += grid_span
                        total_cells += max(0, col_cursor - 1 + grid_after)
                        if total_cells > MAX_DOCX_TABLE_CELLS:
                            raise ValueError("table cells exceed cap")
                        if any(text.strip() for _col, text in entries):
                            mapped_rows.append((r_idx, entries))
                    if mapped_rows:
                        non_empty_tbl_idx += 1
                        docx_table_rows[f"表格{non_empty_tbl_idx}"] = mapped_rows
            except ooxml_bad_errors:
                docx_table_rows = {}

        patterns = {
            "purchaser": r"(?:采购人|招标人|买方)(?:名称)?\s*[:：]\s*([^\n，,。；;|]{2,80})",
            "project_name": r"(?:项目名称|采购项目名称)\s*[:：]\s*([^\n，,。；;|]{2,120})",
            "project_code": r"(?:项目编号|招标编号|采购编号)\s*[:：]?\s*([A-Za-z0-9_\-—/]{2,64})",
            "validity": r"投标有效期(?:为)?\s*[:：]?\s*([0-9]{1,4})\s*(?:个)?(?:日历)?(?:天|日)",
            "delivery": r"(?:交货期|交付期|工期)(?:为)?\s*[:：]?\s*([0-9]{1,4})\s*(?:个)?(?:日历)?(?:天|日)",
        }
        table_key_patterns = {
            "purchaser": re.compile(r"^(?:\d+[、.．\s]*)?(?:采购人|招标人|买方)(?:名称)?$"),
            "project_name": re.compile(r"^(?:\d+[、.．\s]*)?(?:项目名称|采购项目名称)$"),
            "project_code": re.compile(r"^(?:\d+[、.．\s]*)?(?:项目编号|招标编号|采购编号)$"),
            "validity": re.compile(r"^(?:\d+[、.．\s]*)?(?:投标|响应)有效期$"),
            "delivery": re.compile(r"^(?:\d+[、.．\s]*)?(?:交货期|交付期|工期)$"),
        }

        def _extract_table_kv(label_raw: str, val_raw: str) -> tuple[str, Any] | None:
            raw_label = re.sub(r"\s+", "", label_raw.rstrip(":："))
            norm_label = re.sub(r"[（(][^）)]{1,12}[）)]$", "", raw_label)
            val_cell = val_raw.strip()
            if not norm_label or not val_cell:
                return None
            for field, key_re in table_key_patterns.items():
                if not key_re.fullmatch(norm_label):
                    continue
                cell_val: Any = None
                if field in {"validity", "delivery"}:
                    if re.search(r"续订|续保|报价有效期|规则库|备件", label_raw + val_cell):
                        return None
                    m_days = re.search(r"([0-9]{1,4})\s*(?:个)?(?:日历)?(?:天|日)", val_cell)
                    if m_days:
                        cell_val = int(m_days.group(1))
                elif field == "project_code":
                    m_code = re.search(r"([A-Za-z0-9_\-—/]{2,64})", val_cell)
                    if m_code:
                        cell_val = m_code.group(1)
                else:
                    cell_val = val_cell.strip(" \t:：，,。；;")
                if cell_val is not None:
                    return field, cell_val
                return None
            return None

        remaining_chars = 300_000
        for unit in units:
            if remaining_chars <= 0:
                break
            raw = str(unit["raw_text"] or "")[:remaining_chars]
            remaining_chars -= len(raw)
            section_label = str(unit["page_or_section"] or "")
            xml_rows = docx_table_rows.get(section_label)
            is_word_table = section_label.startswith("表格")
            if xml_rows is not None:
                for physical_row, entries in xml_rows:
                    row_quote = " | ".join(text.strip() for _c, text in entries)
                    matched_row = False
                    for col_idx in range(len(entries) - 1):
                        _lbl_col, lbl_text = entries[col_idx]
                        val_col, val_text = entries[col_idx + 1]
                        extracted = _extract_table_kv(lbl_text, val_text)
                        if extracted is not None:
                            field, cell_val = extracted
                            add(field, cell_val, source_ref, unit, row_quote, row=physical_row, col=val_col)
                            matched_row = True
                            break
                    if matched_row:
                        continue
                    for cell_col, cell_text in entries:
                        for subline in cell_text.splitlines():
                            for field, pattern in patterns.items():
                                if field == "validity" and re.search(r"(?:续订|续保|报价)有效期", subline):
                                    continue
                                match = re.search(pattern, subline, re.I)
                                if match:
                                    value = match.group(1).strip(" \t:：，,。；;")
                                    add(
                                        field,
                                        int(value) if field in {"validity", "delivery"} else value,
                                        source_ref,
                                        unit,
                                        subline,
                                        row=physical_row,
                                        col=cell_col,
                                    )
                continue
            for line_index, line in enumerate(raw.splitlines()):
                physical_row = line_index + 1 if is_word_table else None
                matched_kv = False
                if is_word_table and "|" in line:
                    cells = [cell.strip() for cell in line.split("|")]
                    for col_index in range(len(cells) - 1):
                        extracted = _extract_table_kv(cells[col_index], cells[col_index + 1])
                        if extracted is not None:
                            field, cell_val = extracted
                            add(field, cell_val, source_ref, unit, line, row=physical_row, col=col_index + 2)
                            matched_kv = True
                            break
                if matched_kv:
                    continue
                for field, pattern in patterns.items():
                    if field == "validity" and re.search(r"(?:续订|续保|报价)有效期", line):
                        continue
                    match = re.search(pattern, line, re.I)
                    if match:
                        value = match.group(1).strip(" \t:：，,。；;")
                        inline_col = None
                        if is_word_table and "|" in line and physical_row is not None:
                            for idx, cell in enumerate(line.split("|"), start=1):
                                if match.group(0) in cell:
                                    inline_col = idx
                                    break
                        add(
                            field,
                            int(value) if field in {"validity", "delivery"} else value,
                            source_ref,
                            unit,
                            line,
                            row=physical_row,
                            col=inline_col,
                        )
            if int(unit["ordinal"]) <= 4 and not is_word_table:
                lines = [line for line in raw.splitlines() if line.strip()]
                for index, original_line in enumerate(lines):
                    line = original_line.strip()
                    if "|" not in line and line.endswith("采购项目") and not re.search(r"[/:：]", line):
                        previous = lines[index - 1] if index else ""
                        prefix = (
                            previous.strip() if previous and not re.search(r"[/:：]|V\d|项目编号", previous) else ""
                        )
                        quote = f"{previous}\n{original_line}" if prefix else original_line
                        add("project_name", prefix + line, source_ref, unit, quote)

        # Only explicitly applied addendum details can override a source fact.
        changes = conn.execute(
            "SELECT d.addendum_quote,a.source_ref_json,a.created_at FROM tender_addendum_change_details d "
            "JOIN tender_addenda_v12 a ON a.project_id=d.project_id AND a.lot_id=d.lot_id "
            "AND a.addendum_id=d.addendum_id AND a.revision=d.revision "
            "WHERE d.project_id=? AND d.lot_id=? AND d.state='effective' AND a.baseline_revision<=? "
            "ORDER BY a.created_at,d.change_id",
            (scope.project_id, scope.lot_id, baseline_revision),
        ).fetchall()
        last_override: dict[str, tuple[str, int]] = {}
        for change in changes:
            quote = str(change["addendum_quote"] or "")
            if not re.search(r"修改|变更|调整|更正|修订", quote) or re.search(
                r"(?:无需|不|未|不得)\s*(?:修改|变更|调整|更正|修订)", quote
            ):
                continue
            try:
                add_ref = SourceRef.model_validate(json_load(change["source_ref_json"], {}))
            except Exception:
                continue
            add_source = conn.execute(
                "SELECT sha256,source_kind,ingest_state FROM sources WHERE project_id=? AND lot_id=? "
                "AND source_doc_id=? AND version=?",
                (scope.project_id, scope.lot_id, add_ref.source_doc_id, add_ref.version),
            ).fetchone()
            if (
                add_source is None
                or add_source["sha256"] != add_ref.sha256
                or add_source["source_kind"] != "addendum"
                or add_source["ingest_state"] != "indexed"
            ):
                continue
            try:
                read_registered_source_bytes(conn, paths, scope, add_ref.source_doc_id)
            except (NotFoundError, ScopeDeniedError, SourceChangedError, OSError, ValueError):
                continue
            add_units = conn.execute(
                "SELECT page_or_section,ordinal,raw_text FROM source_units WHERE project_id=? AND lot_id=? "
                "AND source_doc_id=? ORDER BY ordinal",
                (scope.project_id, scope.lot_id, add_ref.source_doc_id),
            ).fetchall()
            source_unit = next((item for item in add_units if quote in str(item["raw_text"] or "")), None)
            if source_unit is None:
                continue
            for clause in (part.strip() for part in re.split(r"[，,。；;\n]+", quote) if part.strip()):
                if not re.search(r"修改|变更|调整|更正|修订", clause) or re.search(
                    r"(?:无需|不|未|不得)\s*(?:修改|变更|调整|更正|修订)", clause
                ):
                    continue
                for field, label in (
                    ("project_code", r"项目编号|招标编号|采购编号"),
                    ("project_name", r"项目名称|采购项目名称"),
                    ("purchaser", r"采购人|招标人|买方"),
                    ("validity", r"投标有效期"),
                    ("delivery", r"交货期|交付期|工期"),
                ):
                    if field == "validity" and re.search(r"(?:续订|续保|报价)有效期", clause):
                        continue
                    match = re.search(
                        rf"(?:{label})[^，,。；;\n]{{0,20}}?(?:修改|变更|调整|更正|修订)(?:为|至|成)\s*[:：]?\s*([^\n，,。；;]+)",
                        clause,
                    )
                    if not match:
                        continue
                    value: Any = match.group(1).strip()
                    if field in {"validity", "delivery"}:
                        days = re.match(r"(\d{1,4})\s*(?:个)?(?:日历)?(?:天|日)", value)
                        value = int(days.group(1)) if days else None
                    if value is not None:
                        identity = (add_ref.source_doc_id, add_ref.version)
                        if last_override.get(field) != identity:
                            fields[field] = []
                        last_override[field] = identity
                        add(field, value, add_ref, source_unit, quote)

        resolved: dict[str, LetterField[Any] | None] = {}
        conflicts: set[str] = set()
        for field, candidates in fields.items():
            distinct = {str(item.value) for item in candidates}
            if len(distinct) > 1:
                conflicts.add(field)
                resolved[field] = None
            else:
                resolved[field] = candidates[0] if candidates else None

        sample = None
        candidate_data = [main_data]
        try:
            pair = conn.execute(
                "SELECT companion_source_doc_id,companion_version,companion_sha256 FROM tender_source_pairs "
                "WHERE project_id=? AND lot_id=? "
                "AND source_doc_id=? AND source_version=?",
                (scope.project_id, scope.lot_id, source_ref.source_doc_id, source_ref.version),
            ).fetchone()
            if pair is not None:
                companion_id = f"COMP-{source_ref.source_doc_id}"
                companion_row = conn.execute(
                    "SELECT source_doc_id,version,sha256,source_kind,ingest_state,relative_path,ext_json "
                    "FROM sources WHERE project_id=? AND lot_id=? AND source_doc_id=? AND version=?",
                    (scope.project_id, scope.lot_id, companion_id, 1),
                ).fetchone()
                if companion_row is not None:
                    ext = json_load(companion_row["ext_json"], {}) or {}
                    relative = str(companion_row["relative_path"] or "")
                    if (
                        pair["companion_source_doc_id"] == companion_id
                        and int(pair["companion_version"]) == 1
                        and companion_row["sha256"] == pair["companion_sha256"]
                        and companion_row["source_kind"] == "reference"
                        and companion_row["ingest_state"] == "registered"
                        and isinstance(ext, dict)
                        and ext.get("origin") == "tender_companion"
                        and ext.get("role") == "tender"
                        and re.fullmatch(r"02_work/tender-companion-BLOB-[a-f0-9]{20}\.docx", relative)
                    ):
                        try:
                            companion_data = read_registered_source_bytes(conn, paths, scope, companion_id)
                            if hashlib.sha256(companion_data).hexdigest() == pair["companion_sha256"]:
                                candidate_data.append(companion_data)
                        except (NotFoundError, ScopeDeniedError, SourceChangedError, OSError, ValueError):
                            pass
        except (InvalidInputError, NotFoundError, ScopeDeniedError, OSError, ValueError):
            pass

        import io
        from docx import Document
        from core.services.parser import SourceParser

        for data in candidate_data:
            if not data.startswith(b"PK"):
                continue
            try:
                cleaned, _removed = SourceParser().sanitize_word_ooxml(data)
                sample_doc = Document(io.BytesIO(cleaned))
                candidate_sample = next(
                    (
                        copy.deepcopy(table._tbl)
                        for table in sample_doc.tables
                        if any(
                            cell._tc.tcPr is not None
                            and (
                                cell._tc.tcPr.find(_qn("w:gridSpan")) is not None
                                or cell._tc.tcPr.find(_qn("w:vMerge")) is not None
                            )
                            for row in table.rows
                            for cell in row.cells
                        )
                    ),
                    None,
                )
                if candidate_sample is not None:
                    sample = candidate_sample
                    break
            except ooxml_bad_errors:
                continue
        return TenderLetterMeta(
            purchaser=resolved["purchaser"],
            project_name=resolved["project_name"],
            project_code=resolved["project_code"],
            validity=resolved["validity"],
            delivery=resolved["delivery"],
            sample_table=sample,
            conflicted_fields=frozenset(conflicts),
        )
