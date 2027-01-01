from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any
from core.grounding.anchor_verifier import compact
from .cleaning import _all_repeated_noise, _chapter_classification, _chapter_has_decided_hint, _chapter_heading_parts, _is_chapter_header_cell, _is_chapter_placeholder, _is_empty_format_cells, _is_empty_format_table_row, _is_procurement_word_commercial_heading, _is_pure_blank_signature, _leading_clause_code, _repeated_line_keys, _strip_chapter_placeholders, _strip_pdf_running_headers_footers
from .schemas import _ACTION_HINT_RE, _BLANK_SIGNATURE_FRAGMENT_RE, _CHAPTER_HEAD_RE, _CLAUSE_CODE_RE, _CLAUSE_START_RE, _CORE_CHAPTER_WORDS, _FORMAT_TITLE_RE, _HASH_MARK_RE, _HIDDEN_COMMERCIAL, _MULTI_TOC_SEG_RE, _SUBSTANTIVE_NUM_UNIT_RE, _TECH_HINTS, _TOC_LINE_RE, _clean_segment, _extract_banner_table_heading, _strip_page_noise

def _build_chapter_map(units: list[Any], *, procurement_word: bool = False) -> list[dict[str, Any]]:
    """Build a deterministic source-ordered chapter tree and classify it."""
    original_units = units
    if any(re.match(r"^第\s*\d+\s*页", str(getattr(u, "page_or_section", "") or "")) for u in units):
        units = _strip_pdf_running_headers_footers(list(units))
    entries: list[dict[str, Any]] = []
    root: dict[str, Any] | None = None
    current: dict[str, Any] | None = None

    def _new_entry(path: str, index: int, *, parent_id: str | None = None,
                   parent_class: str | None = None, parent_path: str = "",
                   local_path: str | None = None) -> dict[str, Any]:
        entry = {
            "chapter_id": f"CH-{len(entries) + 1:03d}", "parent_id": parent_id,
            "path": path[:160] if not parent_id else f"{parent_path} / {path}"[:200],
            "ordinal_start": index, "ordinal_end": index,
        }
        check_path = local_path or path
        initial_class = _chapter_classification(check_path, parent_class)
        if initial_class == "template_skip":
            entry["classification"] = "template_skip"
            entry["classification_locked"] = True
            entry["classification_source"] = "rule"
        elif procurement_word and _is_procurement_word_commercial_heading(
            check_path, full_path=check_path, parent=parent_class,
        ):
            entry["classification"] = "commercial_core"
            entry["classification_locked"] = True
            entry["classification_source"] = "rule"
        else:
            entry["classification"] = initial_class
            entry["classification_locked"] = _chapter_has_decided_hint(check_path, parent_class)
            if entry["classification"] == "template_skip":
                entry["classification_locked"] = True
        return entry

    for index, unit in enumerate(units):
        is_table = (getattr(unit, "block_type", None) == "table"
                    or (getattr(unit, "meta", None) or {}).get("block_type") == "table")
        if is_table:
            heading = _extract_banner_table_heading(unit)
            if not heading:
                continue
            match_parts = _chapter_heading_parts(heading)
            if not match_parts:
                continue
        else:
            text = str(getattr(unit, "raw_text", "") or "").strip()
            if not text:
                continue
            match_parts = None
            scanned_valid = 0
            for raw_line in text.splitlines():
                line = raw_line.strip()
                if not line or re.fullmatch(r"[\d.、．()（）一二三四五六七八九十第章节条款项\s]+", line):
                    continue
                if _is_chapter_toc_or_blank(line):
                    continue
                scanned_valid += 1
                match_parts = _chapter_heading_parts(line)
                if match_parts:
                    break
                if scanned_valid >= 3:
                    break
            if not match_parts:
                continue
        label, rest = match_parts
        path = f"{label} {rest}".strip()[:160]
        parent_id = None
        parent_class = None
        if "章" in label or "部分" in label or "篇" in label:
            root = _new_entry(path, index)
            entries.append(root)
            current = root
        elif "节" in label:
            if root is not None:
                parent_id = root["chapter_id"]
                parent_class = root.get("classification")
                current = _new_entry(path, index, parent_id=parent_id,
                                     parent_class=parent_class, parent_path=root["path"],
                                     local_path=path)
                entries.append(current)
            else:
                root = _new_entry(path, index)
                entries.append(root)
                current = root
        elif label.endswith("、"):
            is_core = any(token in rest for token in _CORE_CHAPTER_WORDS) or not rest
            if root is not None:
                parent_id = root["chapter_id"]
                parent_class = root.get("classification")
                current = _new_entry(path, index, parent_id=parent_id,
                                     parent_class=parent_class, parent_path=root["path"],
                                     local_path=path)
                entries.append(current)
            elif is_core:
                root = _new_entry(path, index)
                entries.append(root)
                current = root
            else:
                current = _new_entry(path, index)
                entries.append(current)
        else:
            # Unnumbered top-level keyword heading (e.g. 技术规格及要求).
            root = _new_entry(path, index)
            entries.append(root)
            current = root
    if not entries:
        entries = [{"chapter_id": "CH-001", "parent_id": None, "path": "正文",
                    "ordinal_start": 0, "ordinal_end": max(0, len(units) - 1),
                    "classification": "commercial_core"}]
    elif entries[0]["ordinal_start"] > 0:
        entries.insert(0, {"chapter_id": "CH-000", "parent_id": None, "path": "招标公告与须知",
                           "ordinal_start": 0, "ordinal_end": entries[0]["ordinal_start"] - 1,
                           "classification": "commercial_core"})
    for position, entry in enumerate(entries):
        end = len(units) - 1
        for later in entries[position + 1:]:
            if later["ordinal_start"] > entry["ordinal_start"]:
                end = later["ordinal_start"] - 1
                break
        entry["ordinal_end"] = max(entry["ordinal_start"], end)
        entry["source_ranges_json"] = [[entry["ordinal_start"], entry["ordinal_end"] + 1]]
        anchors = []
        for unit in units[entry["ordinal_start"]:entry["ordinal_end"] + 1]:
            for line in str(getattr(unit, "raw_text", "") or "").splitlines():
                if ("★" in line or "▲" in line or _HASH_MARK_RE.search(line)) and line.strip():
                    anchors.append({"source_quote": line.strip()[:500],
                                    "ordinal": getattr(unit, "ordinal", None)})
        entry["template_anchors_json"] = anchors[:32]
        entry.setdefault("classification_source", "rule")
    _apply_chapter_substantive_guards(entries, units)
    if units is not original_units:
        for src_unit, dst_unit in zip(units, original_units, strict=False):
            for attr in ("chapter_id", "chapter_path", "chapter_classification", "requirement_domain"):
                if hasattr(src_unit, attr):
                    setattr(dst_unit, attr, getattr(src_unit, attr))
    return entries

_TECH_ATTACHMENT_HINT_RE = re.compile(r"技术附件|技术规格附件|技术参数附件|技术指标附件|技术需求附件")


def _domain_for_requirement(ai: Any, unit: Any = None) -> str:
    """章节/附件名只作弱提示：明确商务义务与已确认域不被附件名或 7×24 强行改写，明确技术规格仍归技术域。"""
    section = str(getattr(ai, "section_path", "") or "")
    unit_path = str(getattr(unit, "chapter_path", "") or "") if unit is not None else ""
    text = " ".join(str(getattr(ai, name, "") or "") for name in ("section_path", "title", "source_quote"))
    if unit is not None:
        text += " " + str(getattr(unit, "raw_text", "") or "")
    section_text = f"{section} {unit_path}"
    commercial_obligation = re.search(
        r"质保|保修|售后|热线|交付周期|交货期|交货周期|工期|付款|支付比例|预付款|保证金|发票|税率|"
        r"报价|价格|履约|违约责任|培训服务",
        text,
    )
    tech_object = re.search(
        r"服务器|存储|交换机|路由器|防火墙|网关|算力|GPU|NPU|虚拟化|云平台|平台|集群|双活|容灾|国产化|信创|"
        r"操作系统|数据库|中间件|加密|国密|接口|协议|带宽|吞吐|并发|时延|延迟|架构|安全设备|软件平台|终端|"
        r"端口|电源|风扇|模块|板卡|槽位|转发率|包转发|管理口|热插拔|光模块|线缆|链路|"
        r"传输|图像|PACS|HIS|DICOM|HL7|安防|"
        r"Gbps|Mbps|Tbps|Mpps|vCPU|IOPS|GB|TB|PB|\d+\s*核",
        text)
    quantified = re.search(
        r"\d+(?:\.\d+)?\s*(?:Gbps|Mbps|Tbps|Mpps|GE|核|vCPU|GB|TB|PB|IOPS|ms|μs|U|W|口|端口|台|套|路|节点|%)",
        text)
    tech_action = re.search(r"支持|具备|兼容|符合.{0,12}标准|通过.{0,12}检测|扩展|热插拔|对接|纳管|同步|采用|实现", text)
    # 7×24 既可是售后热线也可是技术支持，不单独作为技术强信号。
    strong_token = re.search(r"Console|MGMT|SNMPv?\d*|VXLAN|M-LAG|SFP\+?|QSFP\+?|Tbps|Gbps|Mbps|Mpps", text, re.I)
    business_only = re.search(r"保证金|付款|营业执照|财务审计|营业范围|财务要求|信用|联合体|质保|交付|售后", text)
    if commercial_obligation:
        return "commercial"
    if (strong_token or quantified or (tech_object and tech_action)) and not business_only:
        return "technical"
    value = str(getattr(ai, "requirement_domain", "") or "").strip().lower()
    if value in {"technical", "commercial"}:
        return value
    unit_value = str(getattr(unit, "requirement_domain", "") or "").strip().lower() if unit is not None else ""
    if unit_value in {"technical", "commercial"}:
        return unit_value
    if business_only or any(token in text for token in ("报价", "合同", "资格", "投标人须知", "评审", "评标", "履约")):
        return "commercial"
    if _TECH_ATTACHMENT_HINT_RE.search(section_text) or any(token in text for token in _TECH_HINTS):
        return "technical"
    return "technical"


def _domain_review_user_message(ai: Any, unit: Any = None, domain: str | None = None) -> str | None:
    resolved = domain or _domain_for_requirement(ai, unit)
    unit_path = str(getattr(unit, "chapter_path", "") or "") if unit is not None else ""
    sec = f"{getattr(ai, 'section_path', '') or ''} {unit_path}"
    if resolved == "commercial" and _TECH_ATTACHMENT_HINT_RE.search(sec):
        return "该条款位于技术相关附件或章节，但内容属于质保、交付、付款或售后等商务义务，已保留商务归属没有改成技术；请核对招标文件的表种要求。"
    return None

def _is_format_table_title(text: str) -> bool:
    value = re.sub(r"\s+", "", str(text or ""))
    return bool(value and _FORMAT_TITLE_RE.match(value))

def _is_chapter_own_heading(line: str, chapter: dict[str, Any]) -> bool:
    if "★" in line or "▲" in line or _CLAUSE_CODE_RE.search(line):
        return False
    compact_line = re.sub(r"\s+", "", line)
    if not compact_line:
        return True
    chapter_path = str(chapter.get("path") or "").strip()
    compact_path = re.sub(r"\s+", "", chapter_path)
    if compact_line == compact_path:
        return True
    parts = [re.sub(r"\s+", "", part) for part in chapter_path.split("/") if part.strip()]
    if compact_line in parts:
        return True
    return bool(_CHAPTER_HEAD_RE.match(line) and compact_path.endswith(compact_line))

def _is_chapter_toc_or_blank(line: str) -> bool:
    if _TOC_LINE_RE.search(line) or _is_pure_blank_signature(line):
        return True
    if ("…" in line or "..." in line) and not re.sub(r"[\s。；;，,]+", "", _MULTI_TOC_SEG_RE.sub("", line)):
        return True
    return False if "|" in line else _is_chapter_placeholder(line)

def _chapter_stats(chapter: dict[str, Any], chapter_units: Sequence[Any]) -> dict[str, Any]:
    marks = 0
    codes = 0
    table_rows = 0
    prose_hits = 0
    table_units = 0
    clause_lines = 0
    for unit in chapter_units:
        raw_text = str(getattr(unit, "raw_text", "") or "")
        struct_rows = getattr(unit, "table_rows", None)
        is_table_unit = (
            bool(struct_rows)
            or getattr(unit, "block_type", None) == "table"
            or str(getattr(unit, "page_or_section", "") or "").startswith("表格")
        )
        if isinstance(struct_rows, list):
            table_units += 1
            for row_meta in struct_rows:
                raw_cells = [str(cell.get("text") or "").strip() for cell in (row_meta.get("cells") or [])]
                if not any(raw_cells) or _is_empty_format_cells(raw_cells):
                    continue
                if len(raw_cells) == 1:
                    single = raw_cells[0]
                    if (_is_chapter_own_heading(single, chapter) or _is_chapter_toc_or_blank(single)
                            or _is_format_table_title(single)):
                        continue
                row_joined = " | ".join(raw_cells)
                marks += row_joined.count("★") + row_joined.count("▲")
                code_hit = any(_CLAUSE_CODE_RE.search(cell) for cell in raw_cells if cell)
                start_hit = code_hit or any(_CLAUSE_START_RE.match(cell) for cell in raw_cells if cell) or (
                    bool(raw_cells) and bool(re.match(r"^\d{1,4}$", raw_cells[0]))
                )
                value_cells = [
                    cell for cell in (raw_cells[1:] if len(raw_cells) >= 2 and re.fullmatch(r"[（(]?\d{1,4}[）).、]?", raw_cells[0]) else raw_cells)
                    if cell and not _is_chapter_header_cell(cell)
                    and not _is_chapter_placeholder(cell)
                    and not _is_pure_blank_signature(cell)
                ]
                if start_hit and value_cells and any(len(_strip_chapter_placeholders(cell)) >= 4 for cell in value_cells):
                    clause_lines += 1
                    codes += 1
                if value_cells:
                    has_cell_signal = any(
                        "★" in cell or "▲" in cell or _CLAUSE_CODE_RE.search(cell)
                        or _SUBSTANTIVE_NUM_UNIT_RE.search(cell) or _ACTION_HINT_RE.search(cell)
                        for cell in value_cells
                    )
                    longest = max(len(_strip_chapter_placeholders(cell)) for cell in value_cells)
                    if has_cell_signal or (len(value_cells) >= 2 and longest >= 4):
                        table_rows += 1
            continue
        lines = raw_text.splitlines()
        if is_table_unit or any(len(line.split("|")) >= 2 for line in lines):
            table_units += 1
        for raw_line in lines:
            clean_line = _strip_page_noise(raw_line).strip()
            if not clean_line:
                continue
            if _is_chapter_own_heading(clean_line, chapter):
                continue
            if _is_chapter_toc_or_blank(clean_line):
                continue
            raw_cells = [cell.strip() for cell in clean_line.split("|")] if "|" in clean_line else []
            is_table_row = len(raw_cells) >= 2
            if is_table_row and _is_empty_format_table_row(clean_line):
                continue
            line_marks = clean_line.count("★") + clean_line.count("▲")
            marks += line_marks
            code_match = _CLAUSE_CODE_RE.search(clean_line)
            start_match = _CLAUSE_START_RE.match(clean_line) or (
                re.match(r"^\s*\d{1,4}\s*\|", clean_line) if is_table_row else None
            )
            if code_match or start_match:
                suffix_raw = clean_line[start_match.end():] if start_match else clean_line
                if code_match and code_match.end() > (start_match.end() if start_match else 0):
                    suffix_raw = clean_line[code_match.end():]
                suffix_check = suffix_raw
                if is_table_row:
                    sub_cells = [
                        cell for cell in raw_cells[1:]
                        if cell and not _is_chapter_header_cell(cell)
                        and not _is_chapter_placeholder(cell)
                        and not _is_pure_blank_signature(cell)
                    ]
                    suffix_check = " ".join(sub_cells)
                else:
                    suffix_check = _BLANK_SIGNATURE_FRAGMENT_RE.sub("", suffix_raw)
                stripped_suffix = _strip_chapter_placeholders(suffix_check.replace("|", " "))
                if (len(stripped_suffix) >= 4
                        and not _is_chapter_header_cell(suffix_check)
                        and not _is_pure_blank_signature(suffix_check)):
                    clause_lines += 1
                    codes += 1
            if is_table_row:
                cells = (raw_cells[1:] if re.fullmatch(r"[（(]?\d{1,4}[）).、]?", raw_cells[0])
                         else raw_cells)
                value_cells = [cell for cell in cells
                               if cell and not _is_chapter_header_cell(cell)
                               and not _is_chapter_placeholder(cell)
                               and not _is_pure_blank_signature(cell)]
                if value_cells:
                    has_cell_signal = any(
                        "★" in cell or "▲" in cell or _CLAUSE_CODE_RE.search(cell)
                        or _SUBSTANTIVE_NUM_UNIT_RE.search(cell) or _ACTION_HINT_RE.search(cell)
                        for cell in value_cells
                    )
                    longest = max(len(_strip_chapter_placeholders(cell)) for cell in value_cells)
                    if has_cell_signal or (len(value_cells) >= 2 and longest >= 4):
                        table_rows += 1
                continue
            if is_table_unit:
                stripped_single = _strip_chapter_placeholders(clean_line)
                if (not _is_chapter_header_cell(clean_line) and stripped_single
                        and ("★" in clean_line or "▲" in clean_line or _CLAUSE_CODE_RE.search(clean_line)
                             or _SUBSTANTIVE_NUM_UNIT_RE.search(clean_line) or _ACTION_HINT_RE.search(clean_line))):
                    table_rows += 1
            prose_candidate = _strip_chapter_placeholders(_BLANK_SIGNATURE_FRAGMENT_RE.sub("", clean_line))
            if _ACTION_HINT_RE.search(clean_line) and (
                len(prose_candidate) >= 8
                or (len(prose_candidate) >= 5 and re.search(r"必须|须|应|不得|应当|完成|由原厂", clean_line))
            ):
                prose_hits += 1
    return {
        "u": len(chapter_units),
        "tbl": table_units,
        "code": clause_lines,
        "mark": marks,
        "counts": (marks, codes, table_rows, prose_hits),
        "substantive": (marks + codes + table_rows + prose_hits) >= 1,
    }

def _chapter_has_substantive_content(chapter: dict[str, Any], chapter_units: Sequence[Any]) -> bool:
    return bool(_chapter_stats(chapter, chapter_units)["substantive"])

def _is_chapter_template_only(chapter: dict[str, Any], chapter_units: Sequence[Any]) -> bool:
    for unit in chapter_units:
        struct_rows = getattr(unit, "table_rows", None)
        if isinstance(struct_rows, list):
            for row_meta in struct_rows:
                raw_cells = [str(cell.get("text") or "").strip() for cell in (row_meta.get("cells") or [])]
                if not any(raw_cells) or _is_empty_format_cells(raw_cells):
                    continue
                if len(raw_cells) == 1:
                    single = raw_cells[0]
                    if (
                        _is_chapter_own_heading(single, chapter)
                        or _is_chapter_toc_or_blank(single)
                        or _is_pure_blank_signature(single)
                        or _is_chapter_placeholder(single)
                    ):
                        continue
                return False
            continue
        for raw_line in str(getattr(unit, "raw_text", "") or "").splitlines():
            clean_line = _strip_page_noise(raw_line).strip()
            if not clean_line:
                continue
            if (
                _is_chapter_own_heading(clean_line, chapter)
                or _is_chapter_toc_or_blank(clean_line)
                or _is_pure_blank_signature(clean_line)
                or _is_chapter_placeholder(clean_line)
            ):
                continue
            if "|" in clean_line and _is_empty_format_table_row(clean_line):
                continue
            return False
    return True

def _apply_chapter_substantive_guards(entries: list[dict[str, Any]], units: list[Any]) -> None:
    is_word_units = any(
        (getattr(unit, "meta", None) or {}).get("block_type") in {"paragraph", "table"}
        or getattr(unit, "block_type", None) in {"paragraph", "table"}
        or str(getattr(unit, "page_or_section", "") or "").startswith(("段落", "表格"))
        for unit in units
    )
    for entry in entries:
        slice_units = units[entry["ordinal_start"]:entry["ordinal_end"] + 1]
        stats = _chapter_stats(entry, slice_units)
        entry["_stats"] = stats
        if entry.get("classification") == "template_skip" and stats["substantive"]:
            entry["classification"] = "commercial_core"
            entry["classification_source"] = "rule"
            entry["classification_locked"] = True
        elif is_word_units and not stats["substantive"] and _is_chapter_template_only(entry, slice_units):
            entry["classification"] = "template_skip"
            entry["classification_source"] = "rule"
            entry["classification_locked"] = True
        else:
            entry.setdefault("classification_source", "rule")
            entry.setdefault("classification_locked", _chapter_has_decided_hint(entry.get("path", "")))
    for unit_index, unit in enumerate(units):
        for entry in entries:
            if entry["ordinal_start"] <= unit_index <= entry["ordinal_end"]:
                unit.chapter_id = entry["chapter_id"]
                unit.chapter_path = entry["path"]
                unit.chapter_classification = entry["classification"]
                unit.requirement_domain = (
                    "technical" if entry["classification"] == "technical_core" else "commercial"
                )
                break

def _chapter_units_for_extract(rows: Sequence[Any], chapter: Any) -> list[Any]:
    """Rebuild the chapter's real source units from persisted ``source_units``.

    ``tender_chapter_map.ordinal_start/end`` index the cleaned analysis list,
    while ``source_units.ordinal`` is the parser ordinal; mapping them one to
    one silently extracts the neighbouring chapter.  Re-running the same
    deterministic chapter map over the persisted units and matching the path
    keeps the补拆 range exact even after units were dropped during cleaning.
    """
    from types import SimpleNamespace

    base_units = [
        SimpleNamespace(
            raw_text=str(row["raw_text"] or ""),
            page_or_section=str(row["page_or_section"] or ""),
            ordinal=int(row["ordinal"] or 0),
            block_type=None,
            meta=None,
        )
        for row in rows
    ]
    target_path = str(chapter["path"] or "").strip()
    selected: list[Any] | None = None
    if target_path:
        for entry in _build_chapter_map(base_units):
            if str(entry["path"] or "").strip() == target_path:
                selected = base_units[entry["ordinal_start"]:entry["ordinal_end"] + 1]
                break
    if selected is None:
        start = max(0, int(chapter["ordinal_start"] or 0))
        end = min(len(base_units) - 1, int(chapter["ordinal_end"] or 0))
        selected = base_units[start:end + 1] if end >= start else []
    chapter_key = str(chapter["chapter_id"] or "")
    classification = str(chapter["classification"] or "")
    domain = "technical" if classification == "technical_core" else "commercial"
    units: list[Any] = []
    for unit in selected:
        text = str(unit.raw_text or "")
        if not text.strip():
            continue
        units.append(SimpleNamespace(
            raw_text=text,
            chapter_id=chapter_key,
            chapter_path=target_path,
            chapter_classification=classification,
            requirement_domain=domain,
            section_path=target_path,
            page_or_section=str(unit.page_or_section or ""),
            product_candidates=[],
            evidence_spans=[],
            source_segments=[],
            is_companion_only=False,
            word_req_cell_mode=False,
            is_word_structured=False,
            must_extract=False,
            ordinal=int(unit.ordinal or 0),
            physical_index=int(unit.ordinal or 0),
            slice_start=0,
            slice_end=len(text),
            slice_index=1,
            slice_total=1,
        ))
    return units

def _render_chapter_map_prompt(chapters: Sequence[dict[str, Any]], limit: int = 6000) -> str:
    for path_limit in (80, 48, 28, 16, 8, 0):
        lines: list[str] = []
        total = 0
        fit = True
        for item in chapters:
            stats = item.get("_stats") or {"u": 0, "tbl": 0, "code": 0, "mark": 0}
            path = str(item.get("path") or "")[:path_limit] if path_limit else ""
            line = (
                f"{item['chapter_id']}|{path}|{item['classification']}"
                f"|u={stats['u']},tbl={stats['tbl']},code={stats['code']},mark={stats['mark']}"
            )
            add = len(line) + (1 if lines else 0)
            if total + add > limit:
                fit = False
                break
            lines.append(line)
            total += add
        if fit:
            return "\n".join(lines)
    lines = []
    total = 0
    for item in chapters:
        stats = item.get("_stats") or {"u": 0, "tbl": 0, "code": 0, "mark": 0}
        line = (
            f"{item['chapter_id']}||{item['classification']}"
            f"|u={stats['u']},tbl={stats['tbl']},code={stats['code']},mark={stats['mark']}"
        )
        add = len(line) + (1 if lines else 0)
        if total + add > limit:
            break
        lines.append(line)
        total += add
    return "\n".join(lines)

def _page_number(value: Any) -> int | None:
    match = re.search(r"(\d+)", str(value or ""))
    return int(match.group(1)) if match else None

def _generic_units(units: list[Any], *, sentence: bool = True) -> list[Any]:
    """Split cleaned text into generic numbered clauses without sample tokens."""
    from types import SimpleNamespace
    noise = _all_repeated_noise(units, _repeated_line_keys(units, total_pages=len(units)))
    result: list[Any] = []
    seen: set[tuple[str, str, str]] = set()
    for unit in units:
        raw = getattr(unit, "raw_text", "") or ""
        lines = [line.strip() for line in raw.splitlines() if line.strip()]
        starts: list[tuple[int, int]] = []
        for index, line in enumerate(lines):
            match = _CLAUSE_START_RE.match(line)
            if match and not re.match(r"^\s*第[一二三四五六七八九十百\d]+[章节]", line):
                starts.append((index, match.start()))
            else:
                code = _CLAUSE_CODE_RE.search(line)
                if code and re.search(r"(?:修改|撤销|新增|调整|修订)\s*$", line[:code.start()]):
                    starts.append((index, 0))
        if not starts:
            quote = _clean_segment(lines, noise)
            if quote:
                code = _leading_clause_code(quote)
                result.append(SimpleNamespace(
                    raw_text=quote, page_or_section=getattr(unit, "page_or_section", None) or "正文",
                    ordinal=getattr(unit, "ordinal", len(result) + 1),
                    clause_code=code,
                    section_path=getattr(unit, "page_or_section", "") or "",
                    title=quote[:28],
                ))
            continue
        section = next((line[:120] for line in lines[:4]
                        if re.match(r"^第[一二三四五六七八九十百\d]+[章节]|^[0-9]+(?:\.[0-9]+){0,3}\s", line)), "")
        for index, (line_index, start) in enumerate(starts):
            next_line = starts[index + 1][0] if index + 1 < len(starts) else len(lines)
            segment = [lines[line_index][start:]] + lines[line_index + 1:next_line]
            quote = _clean_segment(segment, noise)
            if not quote:
                continue
            code = _leading_clause_code(quote)
            context = str(getattr(unit, "chapter_id", None) or getattr(unit, "chapter_path", None)
                          or getattr(unit, "section_path", None) or "")
            key = (code.upper(), context, compact(quote))
            if key in seen:
                continue
            seen.add(key)
            result.append(SimpleNamespace(
                raw_text=quote, page_or_section=getattr(unit, "page_or_section", None) or "正文",
                ordinal=getattr(unit, "ordinal", len(result) + 1),
                clause_code=code,
                section_path=section or (getattr(unit, "page_or_section", "") or ""),
                title=re.sub(r"^(?:★|▲)?\s*", "", quote)[:28],
            ))
    return result

def _hidden_commercial(text: str) -> bool:
    value = text or ""
    if re.search(r"满分|计\s*0\s*分|评分|得分", value):
        return False
    for word in _HIDDEN_COMMERCIAL:
        if word in value:
            if word == "备件" and not any(token in value for token in ("质保期后", "续", "原厂")):
                continue
            return True
    return False

