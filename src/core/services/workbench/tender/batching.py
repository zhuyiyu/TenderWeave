from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field as dataclass_field
from typing import Any
from core.grounding.anchor_verifier import compact
from core.services.workbench.common import _level, _score, LEVELS
from .chapter_map import _hidden_commercial, _page_number
from .cleaning import _is_empty_format_table_row, _is_pure_blank_signature
from .normalize import _verified_unit_product, _verified_vendor_scope
from .schemas import MAX_BATCH_CHARS, MAX_BATCH_PDF_PAGES, MAX_BATCH_UNITS, MAX_UNIT_CHARS, MAX_UNIT_SLICES, MAX_VERIFY_CONTEXT_CHARS, OWNER_ALLOWED, _AIRequirement, _LEVEL_PRIORITY, _PAGE_FOOTER_RE, _canonical_owner, _marker_level, _pkg_attr, _quote_covered, _slice_key_for, _tender_error, _unit_coord_signature

@dataclass
class BodySlice:
    raw_text: str
    chapter_id: str | None = None
    chapter_path: str = ""
    chapter_classification: str | None = None
    requirement_domain: str = "technical"
    section_path: str | None = None
    page_or_section: str = ""
    verification_method: str = ""
    table_product_header: str | None = None
    product_candidates: list[str] = dataclass_field(default_factory=list)
    evidence_spans: list[dict[str, Any]] = dataclass_field(default_factory=list)
    source_cell_coords: dict[str, Any] | None = None
    source_segments: list[dict[str, Any]] = dataclass_field(default_factory=list)
    is_word_structured: bool = False
    word_req_cell_mode: bool = False
    is_companion_only: bool = False
    must_extract: bool = False
    ordinal: int = 0
    physical_index: int = 0
    slice_start: int = 0
    slice_end: int = 0
    slice_index: int = 1
    slice_total: int = 1
    slice_spans: tuple[tuple[int, int, bool], ...] = ()
    parent_unit: Any = None

    @property
    def slice_key(self) -> tuple[int, int, int]:
        return (self.physical_index, self.slice_start, self.slice_end)

class BodyBatch(Sequence[Any]):
    """Ordered body batch carrying both original units/slices and rendered prompt."""

    def __init__(
        self,
        units: Sequence[Any],
        rendered_text: str,
        *,
        effective_pages: frozenset[int] = frozenset(),
    ) -> None:
        self.units: tuple[Any, ...] = tuple(units)
        self.rendered_text: str = rendered_text
        self.text: str = rendered_text
        self.effective_pages: frozenset[int] = effective_pages

    def __len__(self) -> int:
        return len(self.units)

    def __iter__(self) -> Iterator[Any]:
        return iter(self.units)

    def __getitem__(self, index):
        return self.units[index]

    def __eq__(self, other: object) -> bool:
        if isinstance(other, BodyBatch):
            return self.units == other.units and self.rendered_text == other.rendered_text
        if isinstance(other, list):
            return list(self.units) == other
        if isinstance(other, tuple):
            return self.units == other
        return NotImplemented

@dataclass(frozen=True)
class _UnitBatchMeta:
    unit: Any
    chapter_key: tuple[str, str, str]
    domain: str
    path: str
    location: str
    table_product: str
    raw_text: str
    verify_ctx: str
    slice_tag: str
    effective_page: int | None

def _effective_pdf_page(unit: Any, *, pdf: bool) -> int | None:
    if not pdf:
        return None
    page = _page_number(getattr(unit, "page_or_section", None))
    if page is None:
        return None
    text = str(getattr(unit, "raw_text", "") or "").strip()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines or all(
        _is_pure_blank_signature(line) or _is_empty_format_table_row(line) or _PAGE_FOOTER_RE.match(line)
        for line in lines
    ):
        return None
    return page

def _normalize_unit_for_batch(unit: Any, *, pdf: bool = False) -> _UnitBatchMeta:
    chapter = str(getattr(unit, "chapter_id", None) or "")
    path = str(getattr(unit, "chapter_path", None) or "正文")[:512]
    domain = str(getattr(unit, "requirement_domain", None) or "technical")
    location = str(getattr(unit, "page_or_section", None) or "页")[:128]
    table_product = str(getattr(unit, "table_product_header", None) or "").strip()
    raw_text = str(getattr(unit, "raw_text", "") or "")
    verify_ctx = str(getattr(unit, "verification_method", None) or "").strip()[:MAX_VERIFY_CONTEXT_CHARS]
    slice_total = int(getattr(unit, "slice_total", 1) or 1)
    slice_index = int(getattr(unit, "slice_index", 1) or 1)
    slice_tag = f" slice={slice_index}/{slice_total}" if slice_total > 1 else ""
    return _UnitBatchMeta(
        unit=unit,
        chapter_key=(chapter, path, domain),
        domain=domain,
        path=path,
        location=location,
        table_product=table_product,
        raw_text=raw_text,
        verify_ctx=verify_ctx,
        slice_tag=slice_tag,
        effective_page=_effective_pdf_page(unit, pdf=pdf),
    )

class _BatchBuilder:
    """Shared incremental state for rendering and planning body batches."""

    def __init__(self, *, pdf: bool = False, target_chars: int = MAX_BATCH_CHARS) -> None:
        self.pdf = pdf
        self.target_chars = min(max(2000, int(target_chars)), MAX_BATCH_CHARS)
        self.reset()

    def reset(self) -> None:
        self.chapter_keys: dict[tuple[str, str, str], str] = {}
        self.headers: list[str] = []
        self.headers_chars: int = 0
        self.body: list[str] = []
        self.body_chars: int = 0
        self.units: list[Any] = []
        self.pages: set[int] = set()
        self.previous_location: tuple[str, str] | None = None
        self.previous_table_product: tuple[str, str, str] | None = None

    @property
    def total_chars(self) -> int:
        return (5 + self.headers_chars + self.body_chars) if self.body else 0

    def prepare_append(self, meta: _UnitBatchMeta) -> tuple[str, str | None, str, tuple[str, str], tuple[str, str, str] | None, int, set[int]]:
        if meta.chapter_key in self.chapter_keys:
            ckey = self.chapter_keys[meta.chapter_key]
            new_header = None
            delta_hdr = 0
        else:
            ckey = f"C{len(self.chapter_keys) + 1}"
            new_header = f"{ckey}|{meta.domain}|{meta.path}"
            delta_hdr = 1 + len(new_header)
        idx = len(self.body) + 1
        marker = (ckey, meta.location)
        prefix = f"[U{idx:03d}] {ckey}"
        if marker != self.previous_location:
            prefix += f" location={meta.location}"
            prev_tp = None
        else:
            prev_tp = self.previous_table_product
        if meta.table_product and (ckey, meta.location, meta.table_product) != prev_tp:
            prefix += f" product={meta.table_product}"
            next_tp: tuple[str, str, str] | None = (ckey, meta.location, meta.table_product)
        else:
            next_tp = prev_tp
        if meta.slice_tag:
            prefix += meta.slice_tag
        block = f"{prefix}\n{meta.raw_text}"
        if meta.verify_ctx:
            block += f"\n[验证方法上下文] {meta.verify_ctx}"
        projected_chars = 5 + (self.headers_chars + delta_hdr) + (self.body_chars + 1 + len(block))
        next_pages = self.pages | ({meta.effective_page} if meta.effective_page is not None else set())
        return ckey, new_header, block, marker, next_tp, projected_chars, next_pages

    def commit_prepared(
        self,
        meta: _UnitBatchMeta,
        prepared: tuple[str, str | None, str, tuple[str, str], tuple[str, str, str] | None, int, set[int]],
    ) -> None:
        ckey, new_header, block, marker, next_tp, _projected_chars, next_pages = prepared
        if new_header is not None:
            self.chapter_keys[meta.chapter_key] = ckey
            self.headers.append(new_header)
            self.headers_chars += 1 + len(new_header)
        self.body.append(block)
        self.body_chars += 1 + len(block)
        self.units.append(meta.unit)
        self.pages = next_pages
        self.previous_location = marker
        self.previous_table_product = next_tp

    def can_fit(self, projected_chars: int, next_pages: set[int]) -> bool:
        if len(self.units) + 1 > MAX_BATCH_UNITS:
            return False
        if projected_chars > MAX_BATCH_CHARS:
            return False
        if self.units and projected_chars > self.target_chars:
            return False
        return not (self.pdf and len(next_pages) > MAX_BATCH_PDF_PAGES)

    def finish_text(self) -> str:
        return "\n".join(["章节索引：", *self.headers, *self.body]) if self.body else ""

    def seal(self) -> BodyBatch:
        rendered = self.finish_text()
        if len(rendered) > MAX_BATCH_CHARS:
            raise AssertionError(f"rendered batch exceeded {MAX_BATCH_CHARS}: {len(rendered)}")
        batch = BodyBatch(self.units, rendered, effective_pages=frozenset(self.pages))
        self.reset()
        return batch

def _empty_slice_overhead(meta: _UnitBatchMeta, *, slice_marker: str = " slice=16/16") -> int:
    header_line = f"C1|{meta.domain}|{meta.path}"
    prefix = f"[U001] C1 location={meta.location}"
    if meta.table_product:
        prefix += f" product={meta.table_product}"
    prefix += slice_marker
    verify_part = f"\n[验证方法上下文] {meta.verify_ctx}" if meta.verify_ctx else ""
    return len(f"章节索引：\n{header_line}\n{prefix}\n{verify_part}")

def _split_body_unit(unit: Any) -> tuple[BodySlice, ...]:
    """Split an oversized PhysicalUnit into at most 16 bounded O(n) slices."""
    raw_text = str(getattr(unit, "raw_text", "") or "")
    verify_raw = str(getattr(unit, "verification_method", None) or "")
    physical_index = getattr(unit, "physical_index", None)
    if physical_index is None:
        physical_index = int(getattr(unit, "ordinal", 0) or 0)
    physical_index = int(physical_index)
    meta = _pkg_attr("_normalize_unit_for_batch")(unit, pdf=False)
    single_overhead_unsplit = _empty_slice_overhead(meta, slice_marker="")
    if single_overhead_unsplit + len(raw_text) <= MAX_BATCH_CHARS:
        return (BodySlice(
            raw_text=raw_text,
            chapter_id=getattr(unit, "chapter_id", None),
            chapter_path=str(getattr(unit, "chapter_path", "") or ""),
            chapter_classification=getattr(unit, "chapter_classification", None),
            requirement_domain=str(getattr(unit, "requirement_domain", "technical") or "technical"),
            section_path=getattr(unit, "section_path", None),
            page_or_section=str(getattr(unit, "page_or_section", "") or ""),
            verification_method=verify_raw,
            table_product_header=getattr(unit, "table_product_header", None),
            product_candidates=list(getattr(unit, "product_candidates", ()) or ()),
            evidence_spans=[dict(s) for s in (getattr(unit, "evidence_spans", ()) or ()) if isinstance(s, dict)],
            source_cell_coords=dict(coords) if isinstance((coords := getattr(unit, "source_cell_coords", None)), dict) else None,
            source_segments=list(getattr(unit, "source_segments", ()) or ()),
            is_word_structured=bool(getattr(unit, "is_word_structured", False)),
            word_req_cell_mode=bool(getattr(unit, "word_req_cell_mode", False)),
            is_companion_only=bool(getattr(unit, "is_companion_only", False)),
            must_extract=bool(getattr(unit, "must_extract", False)),
            ordinal=int(getattr(unit, "ordinal", 0) or 0),
            physical_index=physical_index,
            slice_start=0,
            slice_end=len(raw_text),
            slice_index=1,
            slice_total=1,
            slice_spans=((0, len(raw_text), bool(raw_text.strip())),),
            parent_unit=unit,
        ),)

    overhead = _empty_slice_overhead(meta, slice_marker=" slice=16/16")
    available = MAX_BATCH_CHARS - overhead
    if available <= 0:
        raise _tender_error(
            "TENDER_UNIT_LIMIT",
            "单个段落或单元格异常过长。拆开该内容后更换文件。",
            details={"reason": "abnormal_unit", "max_unit_chars": max(len(raw_text), len(verify_raw))},
        )
    raw_spans: list[tuple[int, int, bool]] = []
    non_empty_indices: list[int] = []
    cursor = 0
    total_len = len(raw_text)
    quarter_offset = max(1, (available * 3) // 4)
    while cursor < total_len:
        if total_len - cursor <= available:
            end = total_len
        else:
            window_end = cursor + available
            q_start = min(window_end, cursor + quarter_offset)
            nl_pos = -1
            punct_pos = -1
            for pos in range(window_end - 1, q_start - 1, -1):
                ch = raw_text[pos]
                if ch == "\n":
                    nl_pos = pos
                    break
                if punct_pos < 0 and ch in "。！？；;!?":
                    punct_pos = pos
            if nl_pos >= 0:
                end = nl_pos + 1
            elif punct_pos >= 0:
                end = punct_pos + 1
            else:
                end = window_end
        seg_non_empty = bool(raw_text[cursor:end].strip())
        if seg_non_empty:
            if len(non_empty_indices) >= MAX_UNIT_SLICES:
                raise _tender_error(
                    "TENDER_UNIT_LIMIT",
                    "单个段落或单元格异常过长。拆开该内容后更换文件。",
                    details={"reason": "abnormal_unit", "max_unit_chars": max(total_len, len(verify_raw))},
                )
            non_empty_indices.append(len(raw_spans))
        raw_spans.append((cursor, end, seg_non_empty))
        cursor = end
    if not non_empty_indices:
        return ()
    total_non_empty = len(non_empty_indices)
    all_spans_tuple = tuple(raw_spans)
    parent_spans = [dict(s) for s in (getattr(unit, "evidence_spans", ()) or ()) if isinstance(s, dict)]
    parent_segs = list(getattr(unit, "source_segments", ()) or ())
    base_coords = dict(coords) if isinstance((coords := getattr(unit, "source_cell_coords", None)), dict) else None
    slices: list[BodySlice] = []
    for s_idx, span_pos in enumerate(non_empty_indices, start=1):
        seg_start, seg_end, _ = raw_spans[span_pos]
        slice_spans_meta = [
            {
                **sp,
                "slice_start": seg_start,
                "slice_end": seg_end,
            }
            for sp in parent_spans
        ]
        slices.append(BodySlice(
            raw_text=raw_text[seg_start:seg_end],
            chapter_id=getattr(unit, "chapter_id", None),
            chapter_path=str(getattr(unit, "chapter_path", "") or ""),
            chapter_classification=getattr(unit, "chapter_classification", None),
            requirement_domain=str(getattr(unit, "requirement_domain", "technical") or "technical"),
            section_path=getattr(unit, "section_path", None),
            page_or_section=str(getattr(unit, "page_or_section", "") or ""),
            verification_method=verify_raw,
            table_product_header=getattr(unit, "table_product_header", None),
            product_candidates=list(getattr(unit, "product_candidates", ()) or ()),
            evidence_spans=slice_spans_meta,
            source_cell_coords=dict(base_coords) if base_coords else None,
            source_segments=list(parent_segs),
            is_word_structured=bool(getattr(unit, "is_word_structured", False)),
            word_req_cell_mode=bool(getattr(unit, "word_req_cell_mode", False)),
            is_companion_only=bool(getattr(unit, "is_companion_only", False)),
            must_extract=bool(getattr(unit, "must_extract", False)),
            ordinal=int(getattr(unit, "ordinal", 0) or 0),
            physical_index=physical_index,
            slice_start=seg_start,
            slice_end=seg_end,
            slice_index=s_idx,
            slice_total=total_non_empty,
            slice_spans=all_spans_tuple,
            parent_unit=unit,
        ))
    return tuple(slices)

def _render_body_batch(units: Sequence[Any]) -> str:
    """Render short chapter keys, table-level product labels, and verification context."""
    if isinstance(units, BodyBatch):
        return units.rendered_text
    builder = _BatchBuilder(pdf=False)
    for unit in units:
        meta = _pkg_attr("_normalize_unit_for_batch")(unit, pdf=False)
        prepared = builder.prepare_append(meta)
        builder.commit_prepared(meta, prepared)
    return builder.finish_text()

def _plan_body_batches(units: Iterable[Any], *, pdf: bool, max_batches: int = 60,
                       target_batch_chars: int = MAX_BATCH_CHARS) -> list[BodyBatch]:
    batches: list[BodyBatch] = []
    builder = _BatchBuilder(pdf=pdf, target_chars=target_batch_chars)
    dispatched_count = 0
    seen_unit_count = 0
    seen_chars = 0
    max_unit_chars = 0
    dispatch_cap = MAX_BATCH_UNITS * max(1, int(max_batches))

    def _seal_and_check_limit() -> None:
        nonlocal dispatched_count
        if not builder.body:
            return
        sealed = builder.seal()
        dispatched_count += len(sealed)
        batches.append(sealed)
        if len(batches) >= max_batches:
            raise _tender_error(
                "TENDER_CONTEXT_LIMIT",
                "正文超过可处理批数，系统已自动分批处理；如仍失败请稍后重试。",
                details={
                    "reason": "too_many_batches",
                    "planned_batches": max_batches + 1,
                    "max_batches": max_batches,
                    "unit_count": seen_unit_count,
                    "total_chars": seen_chars,
                    "max_unit_chars": max_unit_chars,
                },
            )

    def _push_item(item: Any) -> None:
        nonlocal dispatched_count
        meta = _pkg_attr("_normalize_unit_for_batch")(item, pdf=pdf)
        prepared = builder.prepare_append(meta)
        _ckey, _new_hdr, _block, _marker, _next_tp, proj_chars, next_pages = prepared
        if builder.can_fit(proj_chars, next_pages):
            if dispatched_count + len(builder.units) + 1 > dispatch_cap:
                raise _tender_error(
                    "TENDER_CONTEXT_LIMIT",
                    "正文超过可处理批数，系统已自动分批处理；如仍失败请稍后重试。",
                    details={
                        "reason": "too_many_batches",
                        "planned_batches": max_batches + 1,
                        "max_batches": max_batches,
                        "unit_count": seen_unit_count,
                        "total_chars": seen_chars,
                        "max_unit_chars": max_unit_chars,
                    },
                )
            builder.commit_prepared(meta, prepared)
            return
        if builder.body:
            _seal_and_check_limit()
            fresh = builder.prepare_append(meta)
            if builder.can_fit(fresh[5], fresh[6]):
                if dispatched_count + 1 > dispatch_cap:
                    raise _tender_error(
                        "TENDER_CONTEXT_LIMIT",
                        "正文超过可处理批数，系统已自动分批处理；如仍失败请稍后重试。",
                        details={
                            "reason": "too_many_batches",
                            "planned_batches": max_batches + 1,
                            "max_batches": max_batches,
                            "unit_count": seen_unit_count,
                            "total_chars": seen_chars,
                            "max_unit_chars": max_unit_chars,
                        },
                    )
                builder.commit_prepared(meta, fresh)
                return
        if isinstance(item, BodySlice):
            raise _tender_error(
                "TENDER_UNIT_LIMIT",
                "单个段落或单元格异常过长。拆开该内容后更换文件。",
                details={"reason": "abnormal_unit", "max_unit_chars": max_unit_chars},
            )
        slices = _split_body_unit(item)
        for slice_item in slices:
            _push_item(slice_item)

    try:
        for unit in units:
            raw_text = str(getattr(unit, "raw_text", "") or "")
            verify_raw = str(getattr(unit, "verification_method", None) or "")
            unit_len = max(len(raw_text), len(verify_raw))
            seen_unit_count += 1
            seen_chars += len(raw_text)
            if unit_len > max_unit_chars:
                max_unit_chars = unit_len
            if unit_len > MAX_UNIT_CHARS:
                raise _tender_error(
                    "TENDER_UNIT_LIMIT",
                    "单个段落或单元格异常过长。拆开该内容后更换文件。",
                    details={
                        "reason": "abnormal_unit",
                        "unit_count": seen_unit_count,
                        "total_chars": seen_chars,
                        "max_unit_chars": unit_len,
                    },
                )
            _push_item(unit)
    finally:
        close = getattr(units, "close", None)
        if callable(close):
            close()

    if builder.body:
        sealed = builder.seal()
        if len(batches) + 1 > max_batches or dispatched_count + len(sealed) > dispatch_cap:
            raise _tender_error(
                "TENDER_CONTEXT_LIMIT",
                "正文超过可处理批数，系统已自动分批处理；如仍失败请稍后重试。",
                details={
                    "reason": "too_many_batches",
                    "planned_batches": max_batches + 1,
                    "max_batches": max_batches,
                    "unit_count": seen_unit_count,
                    "total_chars": seen_chars,
                    "max_unit_chars": max_unit_chars,
                },
            )
        batches.append(sealed)
    return batches

def _extract_word_covered(unit_or_slice: Any, items: Sequence[_AIRequirement]) -> bool:
    """Compare physical coords (including block/span) and exact slice keys."""
    sig = _unit_coord_signature(getattr(unit_or_slice, "source_cell_coords", None))
    target_key = _slice_key_for(unit_or_slice)
    raw_txt = str(getattr(unit_or_slice, "raw_text", "") or "")
    raw_cmp = compact(raw_txt.strip())
    is_split = int(getattr(unit_or_slice, "slice_total", 1) or 1) > 1
    if is_split and target_key is not None:
        for req in items:
            if (_slice_key_for(req) == target_key
                    and (sig is None or _unit_coord_signature(getattr(req, "source_cell_coords", None)) == sig)):
                return True
        return False
    if sig is not None:
        for req in items:
            req_sig = _unit_coord_signature(getattr(req, "source_cell_coords", None))
            if req_sig == sig and (
                (target_key is not None and _slice_key_for(req) == target_key)
                or compact(str(getattr(req, "source_quote", "") or "")) == raw_cmp
            ):
                return True
        return False
    if target_key is not None:
        for req in items:
            if _slice_key_for(req) == target_key:
                return True
    return _quote_covered(raw_txt.strip(), list(items))

def _locate_span_in_text(
    needle_text: str,
    haystack_text: str,
    *,
    base_offset: int = 0,
    min_offset: int = 0,
) -> tuple[int, int] | None:
    if not needle_text or not haystack_text:
        return None
    sub = haystack_text[min_offset:]
    idx = sub.find(needle_text)
    if idx >= 0 and sub.find(needle_text, idx + 1) < 0:
        return base_offset + min_offset + idx, base_offset + min_offset + idx + len(needle_text)
    if idx >= 0:
        return base_offset + min_offset + idx, base_offset + min_offset + idx + len(needle_text)
    needle_cmp = compact(needle_text)
    if not needle_cmp:
        return None
    norm: list[str] = []
    offsets: list[int] = []
    for pos in range(min_offset, len(haystack_text)):
        for ch in unicodedata.normalize("NFKC", haystack_text[pos]).casefold():
            if not ch.isspace():
                norm.append(ch)
                offsets.append(pos)
    hay_cmp = "".join(norm)
    found = hay_cmp.find(needle_cmp)
    if found < 0:
        return None
    end_idx = found + len(needle_cmp) - 1
    return base_offset + offsets[found], base_offset + offsets[end_idx] + 1

def _spans_overlap(a_start: int | None, a_end: int | None, b_start: int | None, b_end: int | None) -> bool:
    if a_start is None or a_end is None or b_start is None or b_end is None:
        return True
    return int(a_start) < int(b_end) and int(a_end) > int(b_start)

def _star_slice_covered(
    unit: Any,
    clean_line: str,
    items: Sequence[_AIRequirement],
    *,
    is_split_unit: bool,
    target_span: tuple[int, int] | None = None,
) -> bool:
    target_key = _slice_key_for(unit)
    target_phys = getattr(unit, "physical_index", None)
    sig = _unit_coord_signature(getattr(unit, "source_cell_coords", None))
    page = str(getattr(unit, "page_or_section", "") or "")
    unit_page_num = _page_number(page) if page else None
    line_cmp = compact(clean_line)
    for req in items:
        req_sig = _unit_coord_signature(getattr(req, "source_cell_coords", None))
        if sig is not None and req_sig is not None and sig != req_sig:
            continue
        if (unit_page_num is not None and getattr(req, "verified_source_page", None) is not None
                and req.verified_source_page != unit_page_num):
            continue
        req_phys = req.source_physical_index
        if target_phys is not None and req_phys is not None and int(target_phys) != int(req_phys):
            continue
        text = compact(getattr(req, "source_quote", "") or "")
        if is_split_unit and target_key is not None:
            if _slice_key_for(req) == target_key and (
                not line_cmp or line_cmp in text or (len(text) >= 12 and text in line_cmp)
            ):
                return True
            continue
        if not (line_cmp and (line_cmp in text or (len(text) >= 12 and text in line_cmp))):
            continue
        req_s_start = req.source_slice_start
        req_s_end = req.source_slice_end
        if (target_span is not None and req_s_start is not None and req_s_end is not None
                and not _spans_overlap(req_s_start, req_s_end, target_span[0], target_span[1])):
            continue
        return True
    return False

def _merge_and_reconstruct_requirements(
    root_items: Sequence[_AIRequirement],
    supp_items: Sequence[_AIRequirement],
    dispatched_items: Sequence[Any],
) -> list[_AIRequirement]:
    """Deterministically reconstruct split Word cells and merge root + supplement results."""
    tagged: list[tuple[int, int, _AIRequirement]] = []
    for idx, item in enumerate(root_items):
        tagged.append((0, idx, item))
    offset = len(root_items)
    for idx, item in enumerate(supp_items):
        tagged.append((1, offset + idx, item))

    parent_by_phys: dict[int, Any] = {}
    slice_totals_by_phys: dict[int, int] = {}
    for disp in dispatched_items:
        phys = getattr(disp, "physical_index", None)
        if phys is None:
            continue
        phys_int = int(phys)
        parent_by_phys[phys_int] = getattr(disp, "parent_unit", None) or disp
        slice_totals_by_phys[phys_int] = max(
            slice_totals_by_phys.get(phys_int, 1),
            int(getattr(disp, "slice_total", 1) or 1),
        )

    split_groups: dict[int, list[tuple[int, int, _AIRequirement]]] = {}
    unsplit_entries: list[tuple[int, int, _AIRequirement]] = []
    for origin_rank, order_idx, item in tagged:
        phys = item.source_physical_index
        if phys is not None and slice_totals_by_phys.get(int(phys), 1) > 1:
            split_groups.setdefault(int(phys), []).append((origin_rank, order_idx, item))
        else:
            unsplit_entries.append((origin_rank, order_idx, item))

    reconstructed: list[tuple[int, int, int, _AIRequirement]] = []
    for origin_rank, order_idx, item in unsplit_entries:
        phys_sort = int(item.source_physical_index) if item.source_physical_index is not None else (10**9 + order_idx)
        slice_sort = int(item.source_slice_start or 0)
        reconstructed.append((phys_sort, slice_sort, origin_rank * 10**6 + order_idx, item))

    def _highest_level(group: Sequence[_AIRequirement], whole_text: str) -> str:
        forced = _marker_level(whole_text)
        best = forced or "normal"
        best_rank = _LEVEL_PRIORITY.get(best, 9)
        for member in group:
            lvl = member.importance_level if member.importance_level in LEVELS else _level(
                whole_text, _score(whole_text),
            )
            rank = _LEVEL_PRIORITY.get(lvl, 9)
            if rank < best_rank:
                best = lvl
                best_rank = rank
        return best

    for phys_int, entries in split_groups.items():
        parent = parent_by_phys.get(phys_int)
        # Prioritize root verified fields first, then original slice order (start, end).
        entries_by_root_slice = sorted(
            entries,
            key=lambda e: (e[0], int(e[2].source_slice_start or 0), int(e[2].source_slice_end or 0), e[1]),
        )
        entries_by_slice = sorted(
            entries,
            key=lambda e: (int(e[2].source_slice_start or 0), int(e[2].source_slice_end or 0), e[0], e[1]),
        )
        items_root_slice = [e[2] for e in entries_by_root_slice]
        items_slice = [e[2] for e in entries_by_slice]
        is_word = bool(parent is not None and getattr(parent, "is_word_structured", False))
        is_req_cell = bool(parent is not None and getattr(parent, "word_req_cell_mode", False))
        has_row_cell = bool(
            parent is not None
            and any(isinstance(sp, dict) and sp.get("role") == "row_cell"
                    for sp in (getattr(parent, "evidence_spans", ()) or ()))
        )
        if parent is not None and is_word and (is_req_cell or has_row_cell):
            whole_text = str(getattr(parent, "raw_text", "") or "")
            full_spans = [
                dict(sp) for sp in (getattr(parent, "evidence_spans", ()) or ()) if isinstance(sp, dict)
            ]
            level = _highest_level(items_root_slice, whole_text)
            has_hidden = any(bool(m.hidden_commercial_item) for m in items_root_slice) or _hidden_commercial(whole_text)
            any_vendor = any(m.owner == "vendor" for m in items_root_slice) or has_hidden
            if any_vendor:
                owner = "vendor"
            else:
                owner = next((o for m in items_root_slice if (o := _canonical_owner(m.owner)) in OWNER_ALLOWED), "bidder")
            product_group = next(
                (pg for m in items_root_slice if (pg := _verified_unit_product(parent, m.product_group)) is not None),
                _verified_unit_product(parent, None),
            )
            vendor_scope = next(
                (vs for m in items_root_slice if (vs := _verified_vendor_scope(parent, m.vendor_scope, product_group)) is not None),
                None,
            )
            title = next((m.title for m in items_slice if m.title), "") or re.sub(r"^(?:★|▲)?\s*", "", whole_text)[:28]
            delivery_stage = next((m.delivery_stage for m in items_root_slice if m.delivery_stage), None)
            requires_vendor_seal = next(
                (m.requires_vendor_seal for m in items_root_slice if m.requires_vendor_seal is not None),
                None,
            )
            score_weight = next((m.score_weight for m in items_root_slice if m.score_weight is not None), None)
            material_kind = next((m.material_kind for m in items_root_slice if m.material_kind), None)
            base = items_root_slice[0]
            merged = base.model_copy(update={
                "source_quote": whole_text,
                "source_unit_text": whole_text,
                "title": title,
                "importance_level": level,
                "owner": owner,
                "hidden_commercial_item": has_hidden,
                "product_group": product_group,
                "vendor_scope": vendor_scope,
                "delivery_stage": delivery_stage,
                "requires_vendor_seal": requires_vendor_seal,
                "score_weight": score_weight,
                "material_kind": material_kind,
                "evidence_spans": full_spans,
                "source_segments": list(getattr(parent, "source_segments", ()) or ()),
                "source_physical_index": phys_int,
                "source_slice_start": 0,
                "source_slice_end": len(whole_text),
                "source_slice_index": 1,
                "source_slice_total": 1,
                "word_req_cell_mode": is_req_cell,
            })
            reconstructed.append((phys_int, 0, 0, merged))
        else:
            seen_slice_keys: set[tuple[Any, ...]] = set()
            for idx, entry in enumerate(entries_by_root_slice):
                item = entry[2]
                dedup_key = (
                    phys_int,
                    item.source_slice_start,
                    item.source_slice_end,
                    _unit_coord_signature(item.source_cell_coords),
                    compact(item.source_quote or ""),
                )
                if dedup_key in seen_slice_keys:
                    continue
                seen_slice_keys.add(dedup_key)
                reconstructed.append((
                    phys_int,
                    int(item.source_slice_start or 0),
                    idx,
                    item,
                ))

    reconstructed.sort(key=lambda entry: (entry[0], entry[1], entry[2]))
    return [entry[3] for entry in reconstructed]

