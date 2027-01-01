from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any
from core.errors import InvalidInputError
from core.grounding.anchor_verifier import compact
from core.services.workbench.repository import json_dump
from .chapter_map import _page_number
from .cleaning import _ai_datetime, _all_repeated_noise, _is_chapter_header_cell, _is_chapter_placeholder, _is_pure_blank_signature, _is_table_header_row, _leading_clause_code, _looks_like_noise, _repeated_line_keys
from .schemas import _ACTION_HINT_RE, _ADDENDUM_NON_REQ_PLACEHOLDERS, _AIRequirement, _AITimeline, _CHAPTER_HEAD_RE, _CLAUSE_CODE_RE, _CROSS_PRODUCT_SCOPE_RE, _NUMBERING_RE, _PRODUCT_HEADER_NAMES, _PSEUDO_PRODUCT_RE, _SHA_RE, _TIMELINE_FIELDS, _TIMELINE_METADATA_RE, _TenderBase, _VENDOR_DUTY_RE, _VENDOR_ENTITY_RE, _VENDOR_EXCLUSION_RE, _clean_quote_text, _deterministic_requirement_level, _marker_level, _pkg_attr, _requirement_key, _slice_key_for, _split_quote, _strip_page_noise, _unit_coord_signature, _valid_workbench_id

def _repair_ai_quotes(requirements: list[_AIRequirement], units: list[Any]) -> list[_AIRequirement]:
    """Keep LLM fields, but anchor each quote to real source when it drifted."""
    unit_by_slice: dict[tuple[int, int, int], str] = {}
    for unit in units:
        key = _slice_key_for(unit)
        if key is not None:
            unit_by_slice[key] = str(getattr(unit, "raw_text", "") or "")
    sources = [(unit, str(getattr(unit, "raw_text", "") or "")) for unit in units]
    by_code: dict[str, str] = {}
    code_counts: dict[str, int] = {}
    for unit in units:
        for line in str(getattr(unit, "raw_text", "") or "").splitlines():
            code = _leading_clause_code(line)
            if not code:
                continue
            key = code.upper()
            code_counts[key] = code_counts.get(key, 0) + 1
            by_code.setdefault(key, line.strip())
    unique_by_code = {key: value for key, value in by_code.items() if code_counts[key] == 1}
    repaired: list[_AIRequirement] = []
    for item in requirements:
        quote = str(item.source_quote or "").strip()
        slice_key = _slice_key_for(item)
        unit_src_override = unit_by_slice.get(slice_key) if slice_key is not None else None
        effective_unit_src = item.source_unit_text or unit_src_override
        if effective_unit_src or item.source_physical_index is not None:
            unit_src = (
                str(effective_unit_src or quote)
                if item.is_word_structured
                else str(effective_unit_src or quote).strip()
            )
            if item.is_word_structured and compact(quote) == compact(unit_src):
                repaired.append(item.model_copy(update={"source_quote": unit_src}))
                continue
            if quote and quote in unit_src:
                repaired.append(item)
                continue
            needle = compact(quote)
            if needle:
                normalized: list[str] = []
                offsets: list[int] = []
                for index, char in enumerate(unit_src):
                    for normalized_char in unicodedata.normalize("NFKC", char).casefold():
                        if not normalized_char.isspace():
                            normalized.append(normalized_char)
                            offsets.append(index)
                haystack = "".join(normalized)
                start = haystack.find(needle)
                if start >= 0:
                    end = start + len(needle) - 1
                    span = unit_src[offsets[start]:offsets[end] + 1]
                    if compact(span) == needle:
                        repaired.append(item.model_copy(update={"source_quote": span}))
                        continue
            repaired.append(item.model_copy(update={"source_quote": unit_src}) if item.is_word_structured else item)
            continue
        # A verbatim source quote is authoritative.  Never replace it from a
        # mid-sentence code index or cut it at the first full stop.
        if quote and any(quote in source for _unit, source in sources):
            repaired.append(item)
            continue
        needle = compact(quote)
        spans: list[tuple[str, str]] = []
        if needle:
            for unit, source in sources:
                normalized = []
                offsets = []
                for index, char in enumerate(source):
                    for normalized_char in unicodedata.normalize("NFKC", char).casefold():
                        if not normalized_char.isspace():
                            normalized.append(normalized_char)
                            offsets.append(index)
                haystack = "".join(normalized)
                start = haystack.find(needle)
                while start >= 0:
                    end = start + len(needle) - 1
                    span = source[offsets[start]:offsets[end] + 1]
                    if compact(span) == needle:
                        context = str(getattr(unit, "chapter_path", None) or getattr(unit, "section_path", None)
                                      or getattr(unit, "chapter_id", None) or "")
                        spans.append((context, span))
                    start = haystack.find(needle, start + 1)
        context = str(item.source_chapter_path or item.section_path or "")
        in_context = [span for path, span in spans if context and path == context]
        candidates = in_context or [span for _path, span in spans]
        if candidates and len(set(candidates)) == 1:
            repaired.append(item.model_copy(update={"source_quote": candidates[0]}))
            continue
        code = _leading_clause_code(quote)
        replacement = unique_by_code.get(code.upper()) if code else None
        if replacement:
            repaired.append(item.model_copy(update={"source_quote": replacement}))
            continue
        repaired.append(item)
    return repaired

def _normalize_ai_requirements(
    requirements: list[_AIRequirement], units: list[Any], *, host_agent: bool = False
) -> list[_AIRequirement]:
    noise = _all_repeated_noise(units, _repeated_line_keys(units, total_pages=len(units)))
    result: list[_AIRequirement] = []
    seen: set[tuple[Any, ...]] = set()
    raw_lines: dict[str, list[tuple[str, str, str]]] = {}
    for unit in units:
        ch_id = str(getattr(unit, "chapter_id", None) or "")
        ch_path = str(getattr(unit, "chapter_path", None) or getattr(unit, "section_path", None) or "")
        for line in str(getattr(unit, "raw_text", "") or "").splitlines():
            if line.strip():
                raw_lines.setdefault(compact(line), []).append((ch_id, ch_path, line.strip()))
    unit_lookup: dict[str, Any] = {}
    for index, unit in enumerate(units, start=1):
        unit_lookup[f"U{index:03d}"] = unit
        unit_lookup[str(index)] = unit
    expanded: list[_AIRequirement] = []
    for item in requirements:
        if str(item.source_quote or "").strip():
            expanded.append(item)
            continue
        for unit_id in dict.fromkeys(str(value) for value in item.unit_ids if value):
            unit = unit_lookup.get(unit_id)
            if unit is None:
                continue
            is_word_unit = bool(getattr(unit, "is_word_structured", False))
            raw = str(getattr(unit, "raw_text", "") or "")
            if not is_word_unit:
                raw = raw.strip()
            if not raw.strip():
                continue
            product_group = item.product_group
            if getattr(unit, "is_word_structured", False) or product_group is None:
                product_group = _verified_unit_product(unit, product_group)
            expanded.append(item.model_copy(update={
                "source_quote": raw,
                "title": item.title or re.sub(r"^(?:★|▲)?\s*", "", raw)[:28],
                "unit_ids": [unit_id],
                "source_unit_id": item.source_unit_id or unit_id,
                "source_unit_ordinal": item.source_unit_ordinal or getattr(unit, "ordinal", None),
                "section_path": item.section_path or getattr(unit, "chapter_path", None) or getattr(unit, "section_path", None),
                "source_chapter_id": item.source_chapter_id or getattr(unit, "chapter_id", None),
                "source_chapter_path": item.source_chapter_path or getattr(unit, "chapter_path", None),
                "requirement_domain": item.requirement_domain or getattr(unit, "requirement_domain", None),
                "source_unit_text": item.source_unit_text or raw,
                "product_group": product_group,
                "vendor_scope": _verified_vendor_scope(unit, item.vendor_scope, product_group),
                "evidence_spans": list(item.evidence_spans or getattr(unit, "evidence_spans", ()) or ()),
                "source_cell_coords": (
                    dict(item.source_cell_coords)
                    if item.source_cell_coords
                    else (dict(coords) if isinstance((coords := getattr(unit, "source_cell_coords", None)), dict) else None)
                ),
                "is_word_structured": bool(item.is_word_structured or getattr(unit, "is_word_structured", False)),
                "source_physical_index": (
                    item.source_physical_index if item.source_physical_index is not None
                    else getattr(unit, "physical_index", None)
                ),
                "source_slice_start": (
                    item.source_slice_start if item.source_slice_start is not None
                    else getattr(unit, "slice_start", 0)
                ),
                "source_slice_end": (
                    item.source_slice_end if item.source_slice_end is not None
                    else getattr(unit, "slice_end", len(raw))
                ),
                "source_slice_index": (
                    item.source_slice_index if item.source_slice_index is not None
                    else getattr(unit, "slice_index", 1)
                ),
                "source_slice_total": (
                    item.source_slice_total if item.source_slice_total is not None
                    else getattr(unit, "slice_total", 1)
                ),
                "source_segments": list(item.source_segments or getattr(unit, "source_segments", ()) or ()),
                "word_req_cell_mode": bool(item.word_req_cell_mode or getattr(unit, "word_req_cell_mode", False)),
                "is_companion_only": bool(item.is_companion_only or getattr(unit, "is_companion_only", False)),
            }))
    if host_agent:
        # 默认宿主派发路径：已提交的有效引文逐条保留，不用“无数字/竖线/编号/噪声/标题”语义规则静默淘汰；
        # 每条可为同一源块拆出的多个条款，也可用 unit_ids 同时引用多个源块。
        for item in expanded:
            quote = str(item.source_quote or "")
            if not quote.strip():
                continue
            result.append(item.model_copy(update={
                "source_quote": quote,
                "title": item.title or re.sub(r"^(?:★|▲)?\s*", "", quote.strip())[:28],
            }))
        repaired = _repair_ai_quotes(result, units)
        guarded: list[_AIRequirement] = []
        for item in repaired:
            level = _deterministic_requirement_level(
                item.importance_level, str(item.source_quote or ""),
                str(getattr(item, "original_marker", None) or ""),
            )
            guarded.append(item.model_copy(update={"importance_level": level}) if level != item.importance_level else item)
        return guarded
    for item in expanded:
        is_verified_split = bool(
            int(item.source_slice_total or 1) > 1
            and item.source_physical_index is not None
            and (item.source_unit_id or item.source_unit_text)
        )
        if (item.is_word_structured or is_verified_split) and (item.source_unit_text or item.source_physical_index is not None):
            whole = str(item.source_unit_text or item.source_quote or "")
            whole_compact = compact(whole)
            is_cont_slice = is_verified_split and int(item.source_slice_index or 1) > 1
            if not whole_compact or (not is_cont_slice and (_looks_like_noise(whole, noise) or _TIMELINE_METADATA_RE.match(whole))):
                continue
            if (item.is_word_structured
                    and not is_cont_slice
                    and _CHAPTER_HEAD_RE.match(whole.splitlines()[0].strip())
                    and not _marker_level(whole)
                    and not _CLAUSE_CODE_RE.search(whole)
                    and not _ACTION_HINT_RE.search(whole)):
                continue
            coords = item.source_cell_coords or {}
            coord_key = (
                coords.get("page_or_section"),
                coords.get("block_index"),
                coords.get("row_index"),
                coords.get("col"),
                coords.get("span"),
                coords.get("line_index"),
                item.source_unit_ordinal if not coords else None,
            )
            slice_id = (
                (item.source_physical_index, item.source_slice_start, item.source_slice_end)
                if item.source_physical_index is not None else ()
            )
            context = str(item.source_chapter_id or item.source_chapter_path or item.section_path or "")
            kind_tag = "word" if item.is_word_structured else "slice"
            key = (kind_tag, context, item.verified_source_page, coord_key, slice_id, whole_compact)
            if key in seen:
                continue
            seen.add(key)
            result.append(item.model_copy(update={
                "source_quote": whole,
                "title": item.title or re.sub(r"^(?:★|▲)?\s*", "", whole)[:28],
            }))
            continue
        clean = _clean_quote_text(item.source_quote or "", noise)
        if not clean:
            continue
        parts = _split_quote(clean, noise)
        unit_lines = {compact(line): line.strip()
                      for line in str(item.source_unit_text or "").splitlines() if line.strip()}
        for part in parts:
            marker = _marker_level(part)
            part_compact = compact(part)
            context = str(item.source_chapter_id or item.source_chapter_path or item.section_path or "")
            if item.source_unit_text or item.source_physical_index is not None:
                if part_compact in unit_lines:
                    part = unit_lines[part_compact]
                elif len(parts) == 1:
                    orig_unit = str(item.source_unit_text or "").strip()
                    if compact(orig_unit) == part_compact:
                        part = orig_unit
            else:
                original_matches = raw_lines.get(part_compact, [])
                if original_matches:
                    match = next(
                        (entry for entry in original_matches
                         if (item.source_chapter_id and entry[0] == item.source_chapter_id)
                         or (context and (entry[1] == context or entry[0] == context))),
                        original_matches[0],
                    )
                    context = context or match[0] or match[1]
                    part = match[2]
            identifier = _requirement_key(part)
            provenance_key = (
                item.verified_source_page,
                item.source_physical_index,
                item.source_slice_start,
                item.source_slice_end,
                _unit_coord_signature(item.source_cell_coords),
                item.source_unit_ordinal,
                tuple(dict.fromkeys(str(uid) for uid in (item.unit_ids or []) if uid))
                if item.source_unit_ordinal is None and item.source_physical_index is None else (),
            )
            key = (identifier, context, compact(part), provenance_key)
            if not key[2] or key in seen:
                continue
            if (not marker and not identifier.startswith(("code:", "number:"))
                    and not (re.search(r"\d", part) or "|" in part)):
                continue
            seen.add(key)
            result.append(item.model_copy(update={
                "source_quote": part,
                "title": item.title or re.sub(r"^(?:★|▲)?\s*", "", part)[:28],
            }))
    repaired = _repair_ai_quotes(result, units)
    guarded: list[_AIRequirement] = []
    for item in repaired:
        level = _deterministic_requirement_level(
            item.importance_level, str(item.source_quote or ""),
            str(getattr(item, "original_marker", None) or ""),
        )
        guarded.append(item.model_copy(update={"importance_level": level}) if level != item.importance_level else item)
    return guarded

def _page_for_quote(quote: str, units: list[Any], words: list[Any]) -> int | None:
    if words and quote:
        try:
            from core.grounding.pdf_bbox import locate_in_layout
            hits = locate_in_layout(words, quote, require_unique=True)
            if hits:
                return int(hits[0]["page"])
        except Exception:
            pass
    target = compact(quote)
    matched_pages: list[int] = []
    for unit in units:
        raw = compact(getattr(unit, "raw_text", "") or "")
        if target and target in raw:
            label = str(getattr(unit, "page_or_section", None) or "")
            page = _page_number(label) if re.fullmatch(r"第\s*\d+\s*页", label) else None
            if page and page not in matched_pages:
                matched_pages.append(page)
    return matched_pages[0] if len(matched_pages) == 1 else None

def _timeline_field_for(quote: str) -> str:
    if "澄清" in quote:
        return "clarification_deadline"
    if "递交" in quote or "提交方式" in quote:
        return "submission_mode"
    if "讲标" in quote or "现场" in quote:
        return "presentation_required"
    if "有效期" in quote:
        return "bid_validity_days"
    return "bid_deadline"

def _valid_source_ref(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    doc_id = value.get("source_doc_id")
    version = value.get("version")
    sha = value.get("sha256")
    if not isinstance(doc_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", doc_id):
        return None
    if type(version) is not int or version < 1:
        return None
    if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
        return None
    return {"source_doc_id": doc_id, "version": version, "sha256": sha}

def _clean_timeline_quote(item: Any, fallback: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    quote = item.get("quote")
    if not isinstance(quote, str) or not quote.strip():
        return None
    field = item.get("field")
    if field not in _TIMELINE_FIELDS:
        field = _timeline_field_for(quote)
    source = _valid_source_ref(item.get("source_ref")) or _valid_source_ref(fallback)
    if source is None:
        return None
    result = {"field": field, "source_ref": source, "quote": quote.strip()}
    if isinstance(item.get("anchor_locator"), dict):
        result["anchor_locator"] = item["anchor_locator"]
    else:
        result["anchor_locator"] = None
    return result

def _clean_timeline_data(data: Any, fallback_source_ref: Any = None) -> dict[str, Any]:
    raw = data if isinstance(data, dict) else {}
    fallback = _valid_source_ref(fallback_source_ref)
    result: dict[str, Any] = {}
    for field in ("clarification_deadline", "bid_deadline"):
        value = raw.get(field)
        if isinstance(value, datetime):
            result[field] = value
        elif isinstance(value, str):
            result[field] = _ai_datetime(value)
        else:
            result[field] = None
    mode = raw.get("submission_mode")
    result["submission_mode"] = mode.strip()[:500] if isinstance(mode, str) and mode.strip() else None
    presentation = raw.get("presentation_required")
    result["presentation_required"] = (presentation if isinstance(presentation, bool)
                                       else bool(presentation) if type(presentation) is int and presentation in {0, 1}
                                       else None)
    validity = raw.get("bid_validity_days")
    result["bid_validity_days"] = validity if type(validity) is int and validity >= 1 else None
    quotes = []
    for item in raw.get("source_quotes") or []:
        cleaned = _clean_timeline_quote(item, fallback)
        if cleaned is not None:
            quotes.append(cleaned)
    conflicts = []
    for item in raw.get("conflicts") or []:
        if not isinstance(item, dict) or item.get("field") not in _TIMELINE_FIELDS:
            continue
        cleaned_quotes = [cleaned for quote in (item.get("quotes") or [])
                          if (cleaned := _clean_timeline_quote(quote, fallback)) is not None]
        if len(cleaned_quotes) < 2:
            continue
        status = item.get("status")
        conflicts.append({"field": item["field"], "quotes": cleaned_quotes,
                          "status": status if status in {"open", "acknowledged"} else "open"})
    result["source_quotes"] = quotes
    result["conflicts"] = conflicts
    manual = raw.get("manual_fields")
    result["manual_fields"] = [field for field in (manual if isinstance(manual, list) else [])
                               if field in _TIMELINE_FIELDS]
    return result

def _merge_ai_timelines(timelines: list[_AITimeline]) -> _AITimeline:
    fields = ("clarification_deadline", "bid_deadline", "submission_mode",
              "presentation_required", "bid_validity_days")
    values: dict[str, Any] = {}
    for field in fields:
        values[field] = next((getattr(item, field) for item in timelines
                              if getattr(item, field, None) is not None), None)
    quotes: list[Any] = []
    conflicts: list[Any] = []
    for item in timelines:
        quotes.extend(item.source_quotes)
        conflicts.extend(item.conflicts)
    return _AITimeline(**values, source_quotes=quotes, conflicts=conflicts)

def _rule_timeline(text: str, source_ref: dict[str, Any]) -> dict[str, Any]:
    """Deterministic timeline extraction used as a cross-run stabilizer."""
    raw: dict[str, Any] = {}
    quotes: list[dict[str, Any]] = []

    def add(field: str, quote: str, value: Any) -> None:
        if value is not None and raw.get(field) is None:
            raw[field] = value
            quotes.append({"field": field, "source_ref": source_ref, "quote": quote.strip()})

    for original in (text or "").splitlines():
        line = _strip_page_noise(original)
        if not line:
            continue
        submitted = re.search(r"(?:投标|递交|响应文件)(?:截止时间|递交截止时间|提交截止时间)[:：]?\s*(.*)", line)
        clarification = re.search(r"澄清(?:截止时间|截止)[:：]?\s*(.*)", line)
        if clarification:
            add("clarification_deadline", line, _ai_datetime(clarification.group(1)))
        if submitted:
            add("bid_deadline", line, _ai_datetime(submitted.group(1)))
        mode = re.search(r"(?:开标方式|递交方式|提交方式)[:：]?\s*(.*)", line)
        if mode:
            value = mode.group(1).strip("。 ")
            add("submission_mode", line, value[:500] or None)
        presentation = re.search(r"(?:是否讲标|是否需要讲标|讲标)[:：]?\s*(是|否|需要|不需要|true|false)", line, re.I)
        if presentation:
            add("presentation_required", line, presentation.group(1).lower() in {"是", "需要", "true"})
        validity = re.search(r"投标有效期[:：]?\s*(?:不少于|不低于)?\s*(\d+)\s*(天|日|个月|年)", line)
        if validity:
            amount = int(validity.group(1))
            unit = validity.group(2)
            add("bid_validity_days", line, amount * (365 if unit == "年" else 30 if unit == "个月" else 1))
    raw["source_quotes"] = quotes
    raw["manual_fields"] = []
    return _clean_timeline_data(raw, source_ref)

def _addendum_context(rows: list[Any], addendum_text: str, current_timeline: dict[str, Any]) -> str:
    """Send a full ID index plus only the most relevant current clauses."""
    def code_of(row: Any) -> str:
        match = _NUMBERING_RE.search(str(row["source_quote"] or "") + " " + str(row["title"] or ""))
        return match.group(1) if match else ""

    codes = set(_NUMBERING_RE.findall(addendum_text))
    ranked: list[tuple[int, Any]] = []
    for row in rows:
        code = code_of(row)
        score = 1000 if code and code in codes else 0
        score += len(set(addendum_text) & set(str(row["title"] or "") + str(row["source_quote"] or "")))
        if score:
            ranked.append((score, row))
    ranked.sort(key=lambda item: (-item[0], str(item[1]["req_id"])))
    selected = [row for _, row in ranked[:24]]
    index = "\n".join(
        f"{row['req_id']}|{code_of(row)}|{str(row['title'] or '')[:40]}" for row in rows
    )
    candidates = "\n".join(
        f"REQ:{row['req_id']}|{code_of(row)}|{str(row['title'] or '')}|{str(row['source_quote'] or '')[:500]}"
        for row in selected
    )
    return ("\n全量条款编号索引（仅用于新增/撤销/目标校验，不代表未变更条款需要重吐）：\n" + index +
            "\n补遗最相关候选现行条款（仅用于修改/冲突定位）：\n" + candidates +
            "\n当前有效时间线：" + json_dump(current_timeline))

def _timeline_payload(t: _AITimeline, source_ref: dict[str, Any]) -> dict[str, Any]:
    raw = {"clarification_deadline": t.clarification_deadline,
           "bid_deadline": t.bid_deadline, "submission_mode": t.submission_mode,
           "presentation_required": t.presentation_required,
           "bid_validity_days": t.bid_validity_days,
           "source_quotes": t.source_quotes, "conflicts": t.conflicts,
           "manual_fields": []}
    return _clean_timeline_data(raw, source_ref)

def _ai_envelope(text: str) -> str:
    return ("你是严谨的 ICT 招标文件结构化助手。仅依据给定 [Uxxx] 单元抽取，不编造。"
            "强制规则：原文出现★必须 star_disqualify，出现▲必须 triangle_key，不得降为 normal；"
            "商务前附表/分项报价中维保比例、续订、备件扩容单价、原厂授权、驻场、检测报告等"
            "必须 hidden_commercial_item=true 且 owner=vendor。"
            "紧凑输出：requirements 每项必须给 unit_ids（只填本次实际包含该事实的 [Uxxx] 编号，"
            "通常 1 个），title 可省略；source_quote 必须留空，禁止回显原文、页眉或页码，"
            "服务器会按 unit_ids 回填逐字原文与锚点。timeline 可留默认；addendum_diffs 仅补遗任务填写。"
            "出现#/＃重要标记时 importance_level=triangle_key。"
            "返回严格 JSON：{timeline, requirements:[{unit_ids,title?,importance_level,owner,"
            "hidden_commercial_item,product_group,vendor_scope,material_kind}], addendum_diffs}。"
            "product_group 仅填当前单元标题或原表明确出现的品目；跨产品公共原厂义务才填 common_vendor，"
            "无法确认时相应字段为 null。原文：\n" + text[:30000])

def _date_key(text: str) -> str | None:
    match = re.search(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})", text or "")
    if match:
        return f"{int(match.group(2)):02d}-{int(match.group(3)):02d}"
    match = re.search(r"(\d{1,2})[-/月](\d{1,2})", text or "")
    return f"{int(match.group(1)):02d}-{int(match.group(2)):02d}" if match else None

def _detect_bid_conflict(text: str, current_bid: Any, source_ref: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    lines = [line.strip() for line in (text or "").splitlines()
             if ("投标截止" in line or "开标" in line or "递交截止" in line)]
    keys: list[str] = []
    for line in lines:
        for match in re.finditer(r"(?:\d{4}[-/年])?(\d{1,2})[-/月](\d{1,2})", line):
            key = f"{int(match.group(1)):02d}-{int(match.group(2)):02d}"
            if key not in keys:
                keys.append(key)
    if len(keys) < 2:
        return None, None
    quoted_lines = lines[:4] or [""]
    quotes = [{"field": "bid_deadline", "source_ref": source_ref, "quote": line}
              for line in quoted_lines]
    if len(quotes) < 2:
        quotes.append(dict(quotes[0]))
    conflict = {"field": "bid_deadline", "quotes": quotes, "status": "open"}
    diff = {"change_type": "conflict", "target_section_path": "投标截止时间",
            "original_quote": quoted_lines[0],
            "addendum_quote": quoted_lines[1] if len(quoted_lines) > 1 else quoted_lines[0],
            "impact_summary": "补遗正文/附件投标截止时间不一致，需人工核对",
            "affected_surfaces": ["deviation", "draft"]}
    return conflict, diff

def _valid_scaled_rect(value: dict[str, Any]) -> bool:
    try:
        raw_page = value.get("page")
        if raw_page is None or isinstance(raw_page, bool):
            return False
        page = int(raw_page)
        x1, y1, x2, y2 = (float(value[key]) for key in ("x1", "y1", "x2", "y2"))
        width, height = float(value.get("width", 1.0)), float(value.get("height", 1.0))
    except (TypeError, ValueError, KeyError):
        return False
    return (page >= 1 and 0 <= x1 < x2 <= width + 1e-3 and 0 <= y1 < y2 <= height + 1e-3
            and width > 0 and height > 0)

def _norm_table_header(text: str) -> str:
    compact_text = re.sub(r"\s+", "", str(text or ""))
    return re.sub(r"[（(][^）)]{1,12}[）)]$", "", compact_text)

def _is_valid_product_name(value: str) -> bool:
    text = str(value or "").strip()
    if not text or len(text) > 120:
        return False
    if _is_chapter_placeholder(text) or _is_chapter_header_cell(text) or _is_pure_blank_signature(text):
        return False
    return not re.fullmatch(r"[\d.\-_/\\|]+", text)

def _is_trusted_word_product_candidate(value: str) -> bool:
    text = str(value or "").strip()
    if not text or len(text) > 60 or not _pkg_attr("_is_valid_product_name")(text):
        return False
    if ("★" in text or "▲" in text or _CLAUSE_CODE_RE.search(text)
            or re.search(r"[。！？；;]", text) or _ACTION_HINT_RE.search(text)):
        return False
    if _PSEUDO_PRODUCT_RE.match(text):
        return False
    return bool(re.search(r"[\u4e00-\u9fffA-Za-z]", text))

def _extract_word_outline_product(line: str) -> str | None:
    clean = str(line or "").strip()
    if not clean or len(clean) > 80:
        return None
    if ("★" in clean or "▲" in clean or _CLAUSE_CODE_RE.search(clean)
            or _ACTION_HINT_RE.search(clean) or re.search(r"[。！？；;]", clean)):
        return None
    if _CHAPTER_HEAD_RE.match(clean):
        return None
    stripped = re.sub(r"^\s*(?:\d+(?:\.\d+){1,4}|[（(]?[一二三四五六七八九十]+[）)、])\s*", "", clean).strip()
    if not stripped or not _is_trusted_word_product_candidate(stripped):
        return None
    return stripped

def _table_product_column(cells: Sequence[str]) -> int | None:
    if not _is_table_header_row(cells):
        return None
    columns = [
        index for index, value in enumerate(cells)
        if _norm_table_header(value) in _PRODUCT_HEADER_NAMES
    ]
    return columns[0] if len(columns) == 1 else None

def _verified_unit_product(unit: Any, proposed: str | None) -> str | None:
    """Only accept a product supported by this unit's heading or table field."""
    if getattr(unit, "is_word_structured", False):
        if getattr(unit, "requirement_domain", None) != "technical":
            return None
        candidates = [
            str(value or "").strip()
            for value in (getattr(unit, "product_candidates", ()) or ())
            if _is_trusted_word_product_candidate(str(value or "").strip())
        ]
        unique = list(dict.fromkeys(candidates))
        return unique[0] if len(unique) == 1 else None
    parts = [part.strip() for part in str(getattr(unit, "chapter_path", "") or "").split("/")]
    candidates: list[str] = []
    heading_parts = parts[1:] if getattr(unit, "requirement_domain", None) == "technical" else []
    for part in heading_parts:
        if (not part or len(part) > 120
                or re.match(r"^(?:第[一二三四五六七八九十百\d]+[章节]|参数组|技术参数|技术要求|"
                            r"商务要求|产品清单|设备清单|技术规格|采购需求|项目需求)", part)
                or not _pkg_attr("_is_valid_product_name")(part)):
            continue
        if part not in candidates:
            candidates.append(part)
    for value in getattr(unit, "product_candidates", ()) or ():
        value = str(value or "").strip()
        if _pkg_attr("_is_valid_product_name")(value) and value not in candidates:
            candidates.append(value)
    if proposed:
        if not _pkg_attr("_is_valid_product_name")(proposed):
            return None
        model_name = compact(proposed)
        matches = [candidate for candidate in candidates
                   if model_name and (model_name == compact(candidate)
                                      or model_name in compact(candidate)
                                      or compact(candidate) in model_name)]
        if len(matches) == 1:
            return matches[0]
    return candidates[0] if len(candidates) == 1 else None

def _verified_vendor_scope(unit: Any, proposed: str | None, product: str | None) -> str | None:
    if product:
        return "product"
    if proposed != "common_vendor":
        return None
    text = str(getattr(unit, "raw_text", "") or "")
    for sentence in re.split(r"[。！？；;\n]+", text):
        clauses = [part.strip() for part in re.split(r"[，,]+", sentence) if part.strip()]
        if _VENDOR_EXCLUSION_RE.search(sentence) and not re.search(r"但(?:是)?|仍须|仍应|除了.*外还", sentence):
            continue
        for segment in (sentence, *clauses):
            if _VENDOR_EXCLUSION_RE.search(segment):
                continue
            if not (re.search(_VENDOR_ENTITY_RE, segment) and re.search(_CROSS_PRODUCT_SCOPE_RE, segment)):
                continue
            if re.search(rf"{_VENDOR_ENTITY_RE}[^。；;，,]*?{_VENDOR_DUTY_RE}[^。；;，,]*?{_CROSS_PRODUCT_SCOPE_RE}", segment):
                return "common_vendor"
            if re.search(rf"{_CROSS_PRODUCT_SCOPE_RE}[^。；;，,]*?{_VENDOR_ENTITY_RE}[^。；;，,]*?{_VENDOR_DUTY_RE}", segment):
                return "common_vendor"
            if re.search(rf"{_CROSS_PRODUCT_SCOPE_RE}[^。；;，,]*(?:授权|质保|维保|售后|原厂服务|原厂承诺)", segment):
                return "common_vendor"
    return None

class _TenderNormalizeMixin(_TenderBase):
    @staticmethod
    def _addendum_quote_matches_unit(quote_cmp: str, unit_raw_text: str) -> bool:
        if not quote_cmp:
            return False
        raw = str(unit_raw_text or "")
        body_cmp = compact(raw)
        if body_cmp and quote_cmp in body_cmp:
            return True
        stripped_cmp = compact(_strip_page_noise(raw))
        return bool(stripped_cmp and quote_cmp in stripped_cmp)
    @staticmethod
    def _first_addendum_str(diff: Mapping[str, Any], *keys: str) -> str | None:
        for key in keys:
            val = diff.get(key)
            if isinstance(val, str) and val.strip():
                return val
        return None
    @staticmethod
    def _canonicalize_addendum_diff(
        diff: Any,
    ) -> tuple[dict[str, Any], list[tuple[str, str]], list[str]]:
        if not isinstance(diff, Mapping):
            raise InvalidInputError("补遗变更项格式无效", field="addendum_diffs")
        source_quotes: list[tuple[str, str]] = []
        for key, raw_val in diff.items():
            key_str = str(key)
            key_lower = key_str.lower()
            is_quote_key = (
                "quote" in key_lower
                or key_lower in _TenderNormalizeMixin._ADDENDUM_NON_SOURCE_QUOTE_KEYS
                or key_lower in _TenderNormalizeMixin._ADDENDUM_SOURCE_QUOTE_ALIAS_KEYS
            )
            if is_quote_key:
                if raw_val is None:
                    continue
                if not isinstance(raw_val, str):
                    raise InvalidInputError("补遗引文必须为字符串", field="addendum_diffs")
                if key_lower not in _TenderNormalizeMixin._ADDENDUM_NON_SOURCE_QUOTE_KEYS:
                    source_quotes.append((key_str, raw_val))
            elif key_lower in _TenderNormalizeMixin._ADDENDUM_SCALAR_STR_KEYS and (
                raw_val is not None and not isinstance(raw_val, str)
            ):
                raise InvalidInputError("补遗字段格式无效，必须为字符串", field="addendum_diffs")

        unit_ids_raw = diff.get("unit_ids")
        raw_unit_ids: list[str] = []
        if unit_ids_raw is not None:
            if not isinstance(unit_ids_raw, (list, tuple)) or any(
                not isinstance(v, str) for v in unit_ids_raw
            ):
                raise InvalidInputError("补遗单元标识格式无效", field="addendum_diffs")
            raw_unit_ids = [v for v in unit_ids_raw if v]
        elif isinstance((src_uid := diff.get("source_unit_id")), str) and src_uid:
            raw_unit_ids = [src_uid]

        surfaces_raw = diff.get("affected_surfaces")
        sanitized_surfaces: list[str | dict[str, str]] = []
        if surfaces_raw is not None:
            if not isinstance(surfaces_raw, (list, tuple)):
                raise InvalidInputError("补遗影响面格式无效", field="addendum_diffs")
            for entry in surfaces_raw:
                if isinstance(entry, str):
                    norm_surface = entry.strip().lower()
                    if norm_surface not in _TenderNormalizeMixin._ADDENDUM_ALLOWED_SURFACES:
                        raise InvalidInputError("补遗影响面条目格式无效", field="addendum_diffs")
                    sanitized_surfaces.append(norm_surface)
                elif isinstance(entry, Mapping):
                    for sk in entry:
                        if not isinstance(sk, str) or sk not in _TenderNormalizeMixin._ADDENDUM_SURFACE_MAPPING_KEYS:
                            raise InvalidInputError(
                                "补遗影响面条目包含不允许的字段", field="addendum_diffs",
                            )
                    surf_raw = entry.get("surface")
                    if not isinstance(surf_raw, str):
                        raise InvalidInputError("补遗影响面条目格式无效", field="addendum_diffs")
                    norm_surface = surf_raw.strip().lower()
                    if norm_surface not in _TenderNormalizeMixin._ADDENDUM_ALLOWED_SURFACES:
                        raise InvalidInputError("补遗影响面条目格式无效", field="addendum_diffs")
                    surface_item: dict[str, str] = {"surface": norm_surface}
                    if "section_path" in entry:
                        sec_raw = entry["section_path"]
                        if sec_raw is not None:
                            if not isinstance(sec_raw, str):
                                raise InvalidInputError("补遗影响面条目格式无效", field="addendum_diffs")
                            sec_norm = sec_raw.strip()
                            if len(sec_norm) > 200:
                                raise InvalidInputError("补遗章节路径超过 200 字符上限",
                                                        field="addendum_diffs")
                            if sec_norm:
                                surface_item["section_path"] = sec_norm
                    sanitized_surfaces.append(surface_item)
                else:
                    raise InvalidInputError("补遗影响面条目格式无效", field="addendum_diffs")
            if len(sanitized_surfaces) > 20:
                raise InvalidInputError("补遗影响面超过 20 条上限", field="addendum_diffs")

        raw_ct = (
            _TenderNormalizeMixin._first_addendum_str(diff, "action", "op", "change_type", "change", "diff_type")
            or "clarify"
        ).strip().lower()
        change_type = _TenderNormalizeMixin._ADDENDUM_CHANGE_TYPE_MAP.get(raw_ct, raw_ct)
        if change_type not in {"add", "modify", "revoke", "clarify", "conflict"}:
            change_type = "clarify"

        canonical: dict[str, Any] = {
            "change_type": change_type,
            "target_section_path": _TenderNormalizeMixin._first_addendum_str(
                diff,
                "target_section_path", "section_path", "target_clause_id",
                "target_clause_no", "new_clause_no", "clause_no", "addendum_no",
            ),
            "original_quote": _TenderNormalizeMixin._first_addendum_str(
                diff, "original_quote", "old_quote", "old_text",
            ),
            "addendum_quote": _TenderNormalizeMixin._first_addendum_str(
                diff,
                "addendum_quote", "new_quote", "new_text",
                "source_quote", "source_text", "excerpt", "addendum_text",
            ),
            "impact_summary": _TenderNormalizeMixin._first_addendum_str(diff, "impact_summary", "note"),
            "affected_surfaces": sanitized_surfaces,
        }
        if (change_id := _valid_workbench_id(
                _TenderNormalizeMixin._first_addendum_str(diff, "change_id"))) is not None:
            canonical["change_id"] = change_id
        if (diff_type := _TenderNormalizeMixin._first_addendum_str(diff, "diff_type")) is not None:
            canonical["diff_type"] = diff_type
        if (clause_no := _TenderNormalizeMixin._first_addendum_str(diff, "target_clause_no", "clause_no")) is not None:
            canonical["target_clause_no"] = clause_no
        raw_target = _TenderNormalizeMixin._first_addendum_str(
            diff, "target_req_id", "req_id", "matched_requirement_id",
        )
        if raw_target is not None:
            upper_target = raw_target.strip().upper()
            if upper_target in _ADDENDUM_NON_REQ_PLACEHOLDERS:
                if upper_target.replace("_", "") in {"TIMELINE", "SCHEDULE"}:
                    canonical["target_kind"] = "timeline"
            elif (valid_target := _valid_workbench_id(raw_target)) is not None:
                canonical["target_req_id"] = valid_target
        if diff.get("target_kind") == "timeline":
            canonical["target_kind"] = "timeline"
        return canonical, source_quotes, raw_unit_ids
    @staticmethod
    def _addendum_diff_quote_values(diff: Mapping[str, Any]) -> list[tuple[str, str]]:
        _, source_quotes, _ = _TenderNormalizeMixin._canonicalize_addendum_diff(diff)
        return source_quotes
    @staticmethod
    def _validate_addendum_diffs(
        diffs: Sequence[Any],
        dispatched_items: Sequence[Any],
        *,
        sent_units: Mapping[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        dispatched_raws = [str(getattr(u, "raw_text", "") or "") for u in dispatched_items]
        canonical_diffs: list[dict[str, Any]] = []
        for diff in diffs:
            canonical, source_quotes, raw_unit_ids = _TenderNormalizeMixin._canonicalize_addendum_diff(diff)
            if sent_units is not None and raw_unit_ids and any(uid not in sent_units for uid in raw_unit_ids):
                raise InvalidInputError("补遗引用了本批未发送的原文单元", field="addendum_diffs")
            for _field_name, raw_quote in source_quotes:
                if not raw_quote.strip():
                    continue
                quote_cmp = compact(raw_quote)
                if not quote_cmp:
                    raise InvalidInputError("补遗引文为空，无法验证派发来源", field="addendum_diffs")
                if sent_units is not None and raw_unit_ids:
                    matched = any(
                        _TenderNormalizeMixin._addendum_quote_matches_unit(
                            quote_cmp, str(getattr(sent_units[uid], "raw_text", "") or ""),
                        )
                        for uid in raw_unit_ids
                    )
                else:
                    matched = any(
                        _TenderNormalizeMixin._addendum_quote_matches_unit(quote_cmp, body_raw)
                        for body_raw in dispatched_raws if body_raw.strip()
                    )
                if not matched:
                    raise InvalidInputError("补遗引文未在派发正文中找到", field="addendum_diffs")
            canonical_diffs.append(canonical)
        return canonical_diffs

