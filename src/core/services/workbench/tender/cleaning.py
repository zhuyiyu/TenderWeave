from __future__ import annotations

import io
import re
import unicodedata
from collections.abc import Sequence
from typing import Any
from .schemas import _ACTION_HINT_RE, _BLANK_PAGE_RE, _BLANK_SIGNATURE_FRAGMENT_RE, _BLANK_SIGNATURE_RE, _CHAPTER_HEADER_TOKENS, _CHAPTER_HEAD_RE, _CHAPTER_PREFIX_RE, _CLAUSE_CODE_RE, _CLEAN_BOILERPLATE, _COMMERCIAL_HINTS, _COMPOUND_SPLIT_RE, _NOISE_HINT_RE, _PAGE_FOOTER_RE, _PLACEHOLDER_CHARS_RE, _PLACEHOLDER_TAG_RE, _PROC_WORD_COMM_PREFIXES, _PROC_WORD_TECH_EXCLUSIONS, _SIGNATURE_RE, _SIGN_LINE_COLON_RE, _SIGN_TOKEN_ONLY_RE, _SUBSTANTIVE_NUM_UNIT_RE, _TECH_HINTS, _TEMPLATE_HINTS, _TOC_LINE_RE, _TOC_STYLE_ID_RE, _clean_word_cell_text, _is_toc_entry_line, _strip_page_noise

def _is_procurement_word_commercial_heading(
    local_path: str,
    *,
    full_path: str | None = None,
    parent: str | None = None,
) -> bool:
    """Classify unambiguous commercial compound headings for procurement Word docs."""
    check_full = unicodedata.normalize("NFKC", full_path or local_path or "").strip()
    check_local = unicodedata.normalize("NFKC", local_path or "").strip()
    if parent == "template_skip" or any(
        token in text for token in _TEMPLATE_HINTS for text in (check_full, check_local)
    ):
        return False
    body = _CHAPTER_PREFIX_RE.sub("", check_local, count=1).strip()
    if not body or any(token in body for token in _PROC_WORD_TECH_EXCLUSIONS):
        return False
    items = [item.strip() for item in _COMPOUND_SPLIT_RE.split(body) if item.strip()]
    return any(item == "商务" or item.startswith(_PROC_WORD_COMM_PREFIXES) for item in items)

def _chapter_classification(path: str, parent: str | None = None) -> str:
    text = (path or "").strip()
    if any(token in text for token in _TEMPLATE_HINTS):
        return "template_skip"
    if any(token in text for token in _TECH_HINTS):
        return "technical_core"
    if any(token in text for token in _COMMERCIAL_HINTS):
        return "commercial_core"
    if parent == "technical_core":
        return "technical_core"
    if parent == "template_skip":
        return "template_skip"
    return "commercial_core"

def _chapter_has_decided_hint(path: str, parent: str | None = None) -> bool:
    text = (path or "").strip()
    if any(token in text for token in _TEMPLATE_HINTS):
        return True
    has_tech = any(token in text for token in _TECH_HINTS)
    has_comm = any(token in text for token in _COMMERCIAL_HINTS)
    if has_tech != has_comm:
        return True
    return parent in {"technical_core", "commercial_core", "template_skip"}

def _chapter_heading_parts(line: str) -> tuple[str, str] | None:
    match = _CHAPTER_HEAD_RE.match(str(line or "").strip())
    if not match:
        return None
    if match.group(1):
        return match.group(1), (match.group(2) or "").strip()
    label = match.group(3) or ""
    rest = (match.group(4) or "").strip()
    if not label:
        return None
    return label, rest

def _strip_pdf_running_headers_footers(units: list[Any]) -> list[Any]:
    from copy import copy as _copy
    if not units:
        return []
    def _norm(line: str) -> str:
        text = re.sub(r"\s+", "", str(line or ""))
        return re.sub(r"\d+", "#", text)
    page_re = re.compile(r"^(?:第\s*\d+\s*页(?:\s*/\s*共\s*\d+\s*页)?|\-\s*\d+\s*\-|\d+\s*/\s*\d+)$")
    pages = []
    page_lines: dict[Any, list[str]] = {}
    for index, unit in enumerate(units):
        meta = getattr(unit, "meta", None) or {}
        page = str(meta.get("page_no") or getattr(unit, "page_or_section", "") or index)
        if page not in page_lines:
            pages.append(page)
            page_lines[page] = []
        lines = [line.strip() for line in str(getattr(unit, "raw_text", "") or "").splitlines()]
        page_lines[page].append("\n".join(lines))
    page_count = len(pages)
    threshold = max(3, int(page_count * 0.4))
    counts: dict[str, int] = {}
    for page in pages:
        text = page_lines[page][0] if page_lines[page] else ""
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        edge = lines[:2] + lines[-2:] if len(lines) > 4 else lines
        for key in {_norm(line) for line in edge if _norm(line)}:
            counts[key] = counts.get(key, 0) + 1
    repeated = {key for key, count in counts.items() if count >= threshold and key}
    result: list[Any] = []
    for unit in units:
        clone = _copy(unit)
        raw = str(getattr(unit, "raw_text", "") or "")
        lines = raw.splitlines()
        kept = []
        for index, line in enumerate(lines):
            stripped = line.strip()
            if not stripped:
                continue
            if page_re.match(stripped) or (index < 2 or index >= len(lines) - 2) and _norm(stripped) in repeated:
                continue
            kept.append(line)
        clone.raw_text = "\n".join(kept)
        result.append(clone)
    return result

def _fold_record(
    trace: list[dict[str, Any]] | None, unit: Any, code: str, reason: str = "", *, stage: str = "clean"
) -> None:
    if trace is None:
        return
    trace.append({
        "source_block_id": getattr(unit, "source_block_id", None),
        "ordinal": int(getattr(unit, "ordinal", 0) or 0),
        "stage": stage,
        "code": code,
        "reason": reason or code,
        "text_preview": str(getattr(unit, "raw_text", "") or "")[:160],
    })


# 宿主派发路径下，带有义务/标记语义的块不因“目录/格式/封面”等字样被清洗折叠。
_PRESERVE_OBLIGATION_RE = re.compile(
    r"[★▲#＃]|必须|应当|不得|须|应(?:当)?|提供|报价|担保|履约|合同|付款|盖章|签章|公章|承担|负责|质保|保证金|否决|废标|无效"
)


def _has_obligation_signal(text: str) -> bool:
    value = str(text or "")
    return bool(
        value.strip()
        and (
            _PRESERVE_OBLIGATION_RE.search(value)
            or _CLAUSE_CODE_RE.search(value)
            or _SUBSTANTIVE_NUM_UNIT_RE.search(value)
        )
    )


def _filter_toc_and_composition_clusters(
    units: list[Any], *, trace: list[dict[str, Any]] | None = None, stage: str = "prefilter"
) -> list[Any]:
    """Drop explicit TOC clusters and inline composition enumerations."""
    if not units:
        return []
    from copy import copy as _copy
    texts = [str(getattr(unit, "raw_text", "") or "") for unit in units]
    drop_reason: dict[int, tuple[str, str]] = {}
    # TOC cluster after 目录: consecutive short heading-like lines >= 3, gaps <= 2.
    for index, text in enumerate(texts):
        if re.fullmatch(r"\s*目\s*录\s*", text or ""):
            candidates: list[int] = []
            for later in range(index + 1, len(units)):
                line = (texts[later].splitlines() or [""])[0].strip()
                if not line:
                    continue
                if _CHAPTER_HEAD_RE.match(line) and len(line) < 120:
                    if not candidates or later - candidates[-1] <= 1:
                        candidates.append(later)
                    continue
                break
            if len(candidates) >= 3:
                for later in candidates:
                    drop_reason.setdefault(later, ("toc_cluster", "目录簇中的章节目录行，已折叠"))
    # Duplicate chapter number in leading 15% TOC-like prefix: drop early copy.
    labels: dict[str, list[int]] = {}
    for index, text in enumerate(texts):
        first = (text.splitlines() or [""])[0].strip()
        match = re.match(r"^\s*(第[一二三四五六七八九十百\d]+(?:章|部分|篇|节)|[一二三四五六七八九十]+、)", first)
        if match and len(first) < 120:
            labels.setdefault(match.group(1), []).append(index)
    for indices in labels.values():
        if len(indices) >= 2 and indices[0] < len(units) * 0.15:
            drop_reason[indices[0]] = ("toc_duplicate_prefix", "文首重复章节号，疑为目录副本，已折叠")
    # Inline composition enumeration: drop phrase unit and following enumeration lines.
    comp_phrase = re.compile(r"招标文件组成|采购文件由以下|包括以下(?:几)?部分|文件内容如下")
    enum_re = re.compile(
        r"^\s*(?:\d+[.、)）]|[（(]?[一二三四五六七八九十百]+[）)、]|第[一二三四五六七八九十百\d]+(?:部分|章|节|篇))")
    in_comp = False
    for index, text in enumerate(texts):
        first = (text.splitlines() or [""])[0].strip()
        if not first:
            continue
        if comp_phrase.search(first):
            if not _has_obligation_signal(first):
                drop_reason[index] = ("composition_phrase", "招标文件组成说明，已折叠")
            in_comp = True
            continue
        if in_comp:
            context = "\n".join(texts[max(0, index - 3):index])
            if re.search(r"[；;。、）)]$", first) and (enum_re.match(first) or comp_phrase.search(context)):
                if not _has_obligation_signal(first):
                    drop_reason[index] = ("composition_enum", "组成清单枚举行，已折叠")
                continue
            if len(first) < 120:
                in_comp = False
    for idx, unit in enumerate(units):
        if idx in drop_reason:
            code, reason = drop_reason[idx]
            _fold_record(trace, unit, code, reason, stage=stage)
    return [_copy(unit) for idx, unit in enumerate(units) if idx not in drop_reason]

# 明确报价义务、上限、预算/控制价与废标/无效后果：宁留勿删，优先于表头与金额特征判断。
_PRICE_HARD_KEEP_RE = re.compile(
    r"否决|投标无效|无效投标|无效标|废标|作废|取消投标资格|不予受理|不得负偏离|实质性要求"
    r"|超限(?:处理|废标|拒收)|超出.{0,10}(?:无效|作废|否决|废标|拒收|不予)"
    r"|超过.{0,10}(?:预算|最高限价|限价|控制价).{0,10}(?:无效|否决|废标|处理)"
    r"|最高(?:投标)?限价|最高上限|控制价|预算金额|预算价|拦标价|价格上限|报价上限|单价上限"
    r"|(?:报价|投标价|单价|总价|价格|限价)[^。；]{0,12}(?:不得高于|不得超过|不得超出|不超过|不高于)"
    r"|(?:不得高于|不得超过|不得超出|不超过|不高于)(?:人民币|预算|控制价|最高限价|最高投标限价|招标控制价|[¥￥]|\d)"
)
_PRICE_FORMAT_ONLY_RE = re.compile(
    r"(?:报价|投标报价|分项报价)(?:表|文件|清单)?.{0,12}(?:按.{0,10}格式填写|格式要求|填写格式|格式编制)"
    r"|金额(?:保留|精确到|四舍五入).{0,8}小数"
)


def _price_review_user_message(text: str) -> str | None:
    """已保留的限价条款若带表头样式或具体金额，给出软提醒（不阻断、不过滤）。"""
    raw = str(text or "").strip()
    if not _PRICE_HARD_KEEP_RE.search(raw):
        return None
    if ("|" in raw and re.search(r"序号|名称|单价", raw)) or re.search(r"\d+(?:\.\d+)?\s*(?:万元|元)", raw):
        return "该条含有报价上限或超限价处理要求，系统已保留没有删除；请核对它是否属于实质性废标条款，并在报价时确认满足该上限要求。"
    return None


def _price_noise_user_message(text: str, cells: Sequence[str] | None = None, section_path: str = "") -> str:
    """疑似纯格式/限价项的普通用户提示：已保留原文，仅提醒核对是否构成义务。"""
    if _is_noise_table_row(text, cells, section_path) or _PRICE_HARD_KEEP_RE.search(str(text or "")):
        if _PRICE_HARD_KEEP_RE.search(str(text or "")) or re.search(r"限价|预算|控制价|拦标价|万元|元", str(text or "")):
            return "该条提到报价上限、预算或金额，系统已保留原文没有删除；请核对它是否属于必须响应的实质性废标条款，并在报价时确认满足要求。"
        return "该条看起来像报价表或金额填写格式，系统已保留原文没有删除；格式要求也可能影响投标有效性，请核对它是否属于必须响应的义务。"
    return "该条可能涉及报价格式或限价要求，系统已保留原文没有删除；请核对它是否属于必须响应的义务。"


_MUST_OBLIGATION_KEEP_RE = re.compile(
    r"[★▲]|(?:^|[\s|｜])[*＊](?=\S)|必须|应当|签章|盖章|原件|否则|无效|废标|否决|不得|不少于|不低于|至少"
    r"|须(?:提供|提交|出具|满足|保证|具备|完成|确保|按照|签署)"
)


def _is_noise_table_row(text: str, cells: Sequence[str] | None, section_path: str = "") -> bool:
    raw = str(text or "").strip()
    if _PRICE_HARD_KEEP_RE.search(raw) or _MUST_OBLIGATION_KEEP_RE.search(raw):
        return False
    compact = re.sub(r"\s+", "", raw)
    if _PRICE_FORMAT_ONLY_RE.search(compact):
        return True
    values = [str(cell or "").strip() for cell in (cells or []) if str(cell or "").strip()]
    if len(values) < 3:
        values = [part.strip() for part in re.split(r"\s*\|\s*|\t+", raw) if part.strip()]
    if len(values) >= 3:
        cleaned = [re.sub(r"[★▲#＃\s:：]", "", cell) for cell in values]
        header_words = ("序号", "项目名称", "产品名称", "设备名称", "规格型号", "技术参数", "技术要求",
                        "需求描述", "数量", "单位", "质保期", "交货期", "单价", "合价", "最高限价",
                        "含税金额", "金额", "税率", "备注", "偏离情况", "投标响应", "条目号", "招标文件条目号", "招标规格", "投标规格")
        hits = sum(1 for cell in cleaned if cell and any(word in cell for word in header_words))
        ratio = hits / max(1, len(cleaned))
        has_value = bool(re.search(r"\d+(?:\.\d+)?\s*(?:TB|GB|MB|Gbps|Mbps|Tbps|ms|μs|核|路|口|端口|台|套|年|个月|天|小时|分钟|%|U|W)", raw))
        has_verb = bool(re.search(r"须|应|不得|支持|具备|提供|满足|实现|采用|负责|检测|通过", raw))
        if ratio >= 0.75 and not has_value and not has_verb:
            return True
    if re.search(r"超过预算|高于预算", raw):
        return False
    price_context = any(token in str(section_path or "") for token in ("预算", "限价", "报价", "分项报价", "价格"))
    return bool((price_context or re.search(r"分项报价|合价|单价", raw))
                and re.search(r"序号|品名|名称|数量|单位|单价|合价|万元|元", raw)
                and re.search(r"[¥￥]\s*\d|\d+(?:\.\d+)?\s*(?:万元|元)", raw)
                and not any(mark in raw for mark in ("★", "▲", "#", "＃"))
                and not re.search(r"Gbps|Mbps|Tbps|\bTB\b|\bGB\b|\d+\s*(?:核|端口|路)|并发|时延|检测报告|评分|扣分", raw))

def _needs_pdf_vision_ocr(parsed: Any, data: bytes, unreadable_pdf: bool) -> bool:
    if unreadable_pdf or not getattr(parsed, "units", None):
        return True
    units = list(parsed.units)
    if any(isinstance(getattr(u, "meta", None), dict) and u.meta.get("needs_ocr") for u in units):
        return True
    page_count = 0
    try:
        from core.services.parsing.pdf_utils import PdfReader
        page_count = len(PdfReader(io.BytesIO(data)).pages)
    except Exception:
        page_count = len({str(getattr(u, "page_or_section", "") or "") for u in units})
    page_count = max(1, page_count)
    total_chars = sum(len(re.sub(r"\s+", "", str(getattr(u, "raw_text", "") or ""))) for u in units)
    if total_chars / page_count < 30:
        return True
    scanned_pages = sum(
        1 for u in units if isinstance(getattr(u, "meta", None), dict) and u.meta.get("needs_ocr")
    )
    return scanned_pages / page_count >= 0.30

def _detect_separated_tech_spec(chapters: Sequence[dict[str, Any]], requirements: Sequence[Any],
                               units: Sequence[Any]) -> dict[str, Any] | None:
    tech_chapters = [c for c in chapters if str(c.get("classification") or "") == "technical_core"]
    tech_units = 0
    for chapter in tech_chapters:
        start = int(chapter.get("ordinal_start") or 0)
        end = int(chapter.get("ordinal_end") or start)
        tech_units += sum(1 for unit in units[start:end + 1] if str(getattr(unit, "raw_text", "") or "").strip())
    phrase_re = re.compile(
        r"(?:技术规范书|技术要求|采购需求|技术标准).{0,16}(?:详见附件|另册|另行发布|单独提供|见独立文件|见压缩包)"
        r"|(?:详见|见)附件.{0,12}《?(?:技术规范书|技术需求)")
    all_text = "\n".join(str(getattr(unit, "raw_text", "") or "") for unit in units)
    phrase = phrase_re.search(all_text)
    separated_hint = (bool(tech_chapters) and tech_units <= 2) or phrase is not None
    def _field(gap: Any, key: str) -> Any:
        if isinstance(gap, dict):
            return gap.get(key)
        return getattr(gap, key, None)
    technical_reqs = [
        req for req in requirements
        if str(_field(req, "requirement_domain") or "technical") == "technical"
        and len(str(_field(req, "source_quote") or _field(req, "source_quote_text") or "").strip()) >= 4
    ]
    numeric_hw = bool(re.search(
        r"\d+(?:\.\d+)?\s*(?:Gbps|Mbps|Tbps|核|vCPU|GB|TB|PB|IOPS|ms|μs|U|W|口|端口|台|套|并发|%|路|节点)",
        "\n".join(str(_field(req, "source_quote") or _field(req, "source_quote_text") or "") for req in technical_reqs)))
    empty_tech = len(technical_reqs) == 0 or (len(technical_reqs) <= 1 and not numeric_hw)
    if not (separated_hint and empty_tech):
        return None
    return {
        "anomaly_code": "EXTERNAL_TECH_SPEC_ATTACHMENT_REQUIRED",
        "severity": "blocking",
        "summary": "检测到分离式技术规范书/技术需求附件，当前招标文件技术条款空洞，请补充导入独立附件后重新生成偏离表",
        "evidence": {
            "matched_phrase": phrase.group(0) if phrase else "",
            "chapter_path": str(tech_chapters[0].get("path") or "") if tech_chapters else "",
            "unit_count": tech_units,
            "technical_requirement_count": len(technical_reqs),
        },
        "recommended_action": {
            "command": "tw tender ingest --kind procurement <技术规范书文件>",
            "hint": "检测到运营商/政企分离式技术规范书，请补充导入独立技术规范书附件后重新生成偏离表",
        },
    }

def _extract_bid_deadline_fallback(units: Sequence[Any]) -> tuple[str | None, str]:
    if not units:
        return None, ""
    cutoff = max(1, int(len(units) * 0.4))
    candidates = list(range(min(cutoff, len(units))))
    keyword_re = re.compile(r"投标人须知前附表|公告|开标时间|投标截止|递交截止|响应文件提交截止")
    for index, unit in enumerate(units):
        if keyword_re.search(str(getattr(unit, "raw_text", "") or "")) and index not in candidates:
            candidates.append(index)
    line_re = re.compile(r"(?:投标截止(?:时间)?|开标时间|递交截止(?:时间)?|响应文件提交截止(?:时间)?)[^\n]{0,20}?"
                         r"(\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日\s*\d{1,2}\s*[:：]\s*\d{2}"
                         r"|\d{4}[-/]\d{1,2}[-/]\d{1,2}[ T]\d{1,2}:\d{2})")
    for index in sorted(set(candidates)):
        text = str(getattr(units[index], "raw_text", "") or "")
        for line in text.splitlines():
            match = line_re.search(line)
            if match:
                iso = _ai_datetime(match.group(1))
                if iso:
                    return iso, line.strip()
    return None, ""

def _is_empty_format_cells(raw_cells: Sequence[str]) -> bool:
    """Shared value/index/marker/empty-tail judgment for structured cells and pipe rows."""
    cells = [str(cell or "").strip() for cell in raw_cells]
    if len(cells) < 2:
        return False
    joined = " | ".join(cells)
    if "★" in joined or "▲" in joined or _CLAUSE_CODE_RE.search(joined):
        return False
    non_empty_all = [cell for cell in cells if cell]
    if non_empty_all and len({re.sub(r"\s+", "", cell) for cell in non_empty_all}) == 1:
        sample = non_empty_all[0]
        return not (
            "★" in sample or "▲" in sample or _CLAUSE_CODE_RE.search(sample)
            or _SUBSTANTIVE_NUM_UNIT_RE.search(sample) or _ACTION_HINT_RE.search(sample)
        )
    tail = cells[1:] if re.fullmatch(r"[（(]?\d{1,4}[）).、]?", cells[0]) else cells
    non_empty = [cell for cell in tail if cell]
    if not non_empty:
        return True
    return all(
        _is_chapter_header_cell(cell) or _is_chapter_placeholder(cell) or _is_pure_blank_signature(cell)
        for cell in non_empty
    )

def _clean_units(
    units: list[Any], *, trace: list[dict[str, Any]] | None = None, preserve_obligations: bool = False
) -> tuple[list[Any], dict[str, int]]:
    """Clean parsed units using corpus-wide repeated headers/footers.

    The immutable source_units remain evidence.  This projection strips
    repeated edge lines (normalising digits/version numbers), generic TOC,
    table headers, page numbers, signature templates and cover boilerplate.
    ``preserve_obligations`` keeps blocks carrying requirement/obligation
    signals in the host-agent path and records fold reasons into ``trace``.
    """
    from types import SimpleNamespace

    removed = {"cover_or_toc": 0, "running_header_footer": 0, "boilerplate": 0,
               "blank_template": 0, "blank": 0, "merged_paragraphs": 0}
    edge_keys = _repeated_line_keys(units, total_pages=len(units))
    noise_keys = _all_repeated_noise(units, edge_keys)
    cleaned: list[SimpleNamespace] = []
    in_toc = False
    for index, unit in enumerate(units):
        meta = dict(getattr(unit, "meta", None) or {})
        block_type = meta.get("block_type")
        outline_level = meta.get("outline_level")
        heading_level = meta.get("heading_level")
        parsed_ordinal = int(getattr(unit, "ordinal", index + 1) or (index + 1))
        page = getattr(unit, "page_or_section", None) or f"段落{index + 1}"
        if block_type == "table" and isinstance(meta.get("rows"), list):
            in_toc = False
            raw_text = str(getattr(unit, "raw_text", "") or "")
            kept_rows: list[dict[str, Any]] = []
            table_segments: list[dict[str, Any]] = []
            for row_meta in meta["rows"]:
                cleaned_cells: list[dict[str, Any]] = []
                row_index = row_meta.get("row_index")
                for cell_meta in row_meta.get("cells") or []:
                    start = int(cell_meta.get("start", 0))
                    end = int(cell_meta.get("end", 0))
                    cell_src = raw_text[start:end]
                    cleaned_cells.append({
                        **cell_meta,
                        "parsed_ordinal": parsed_ordinal,
                        "page": page,
                        "block_index": meta.get("block_index"),
                        "row_index": row_index,
                        "text": _clean_word_cell_text(cell_src),
                        "source_text": cell_src,
                    })
                cell_texts = [item["text"] for item in cleaned_cells]
                is_header = _is_table_header_row(cell_texts)
                if not any(cell_texts) or (not is_header and _is_empty_format_cells(cell_texts)):
                    continue
                if kept_rows:
                    table_segments.append({"synthetic": True, "text": "\n", "source": "synthetic"})
                for c_idx, cell_item in enumerate(cleaned_cells):
                    if c_idx > 0:
                        table_segments.append({"synthetic": True, "text": " | ", "source": "synthetic"})
                    table_segments.append({
                        "parsed_ordinal": parsed_ordinal,
                        "page": page,
                        "start": int(cell_item.get("start", 0)),
                        "end": int(cell_item.get("end", 0)),
                        "block_index": meta.get("block_index"),
                        "row_index": row_index,
                        "col": cell_item.get("col"),
                        "span": cell_item.get("span", 1),
                        "source": "primary",
                        "synthetic": False,
                    })
                kept_rows.append({
                    **row_meta,
                    "cells": cleaned_cells,
                })
            if not kept_rows or all(
                _is_table_header_row([cell["text"] for cell in row["cells"]])
                for row in kept_rows
            ):
                removed["blank_template"] += 1
                _fold_record(trace, unit, "blank_table_template", "表格只有表头或空白格式，已折叠", stage="clean")
                if cleaned:
                    cleaned[-1].skipped_following_gap = True
                continue
            body = "\n".join(
                " | ".join(re.sub(r"\s*\n+\s*", " ", cell["text"]) for cell in row["cells"])
                for row in kept_rows
            ).strip()
            cleaned.append(SimpleNamespace(
                raw_text=body,
                source_raw_text=raw_text,
                page_or_section=page,
                source_page_or_section=page,
                ordinal=parsed_ordinal,
                meta=meta,
                block_type="table",
                outline_level=None,
                heading_level=None,
                table_rows=kept_rows,
                source_segments=table_segments,
                hard_breaks=set(),
                skipped_following_gap=False,
            ))
            continue

        raw_full = str(unit.raw_text or "")
        text = raw_full.strip()
        if not text:
            removed["blank"] += 1
            _fold_record(trace, unit, "blank", "空白源块，已折叠", stage="clean")
            continue
        style_id = str(meta.get("style_id") or "").strip()
        if style_id and _TOC_STYLE_ID_RE.fullmatch(style_id):
            if preserve_obligations and _has_obligation_signal(text):
                pass
            else:
                in_toc = True
                removed["cover_or_toc"] += 1
                _fold_record(trace, unit, "toc_style", "目录样式段落，已折叠", stage="clean")
                if cleaned:
                    cleaned[-1].skipped_following_gap = True
                continue
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        non_toc = [line for line in lines if not _is_toc_entry_line(line, in_toc=in_toc)]
        keep_signal = bool(preserve_obligations and _has_obligation_signal(text))
        if not non_toc or (
            len(non_toc) < max(1, len(lines) // 3) and any("目录" in line or "..." in line or "…" in line for line in lines)
        ):
            if not keep_signal:
                removed["cover_or_toc"] += 1
                _fold_record(trace, unit, "toc_or_cover", "目录/封面/点线清单段，已折叠", stage="clean")
                if cleaned:
                    cleaned[-1].skipped_following_gap = True
                continue
            non_toc = lines
        first_non_toc = _strip_page_noise(non_toc[0])
        if (first_non_toc == "目录" or (in_toc and ("目录" in first_non_toc or "页码" in first_non_toc))) and not keep_signal:
            in_toc = True
            removed["cover_or_toc"] += 1
            _fold_record(trace, unit, "toc_heading", "目录标题段，已折叠", stage="clean")
            if cleaned:
                cleaned[-1].skipped_following_gap = True
            continue
        if (
            in_toc
            and re.search(r"\t\s*\d+$", first_non_toc)
            and "★" not in first_non_toc
            and "▲" not in first_non_toc
            and not _CLAUSE_CODE_RE.search(first_non_toc)
            and not keep_signal
        ):
            removed["cover_or_toc"] += 1
            _fold_record(trace, unit, "toc_tab_page", "目录页码行，已折叠", stage="clean")
            if cleaned:
                cleaned[-1].skipped_following_gap = True
            continue
        if in_toc and _CHAPTER_HEAD_RE.match(first_non_toc):
            in_toc = False
        kept: list[str] = []
        kept_layouts: list[tuple[float, float] | None] = []
        kept_segments: list[dict[str, Any]] = []
        raw_search_cursor = 0
        hard_breaks: set[int] = set()
        raw_layouts = (meta.get("line_layouts") or [])
        layout_cursor = 0
        is_table_source = str(page).startswith(("表格", "工作表"))
        for raw_line in non_toc:
            line = _strip_page_noise(raw_line)
            found_at = raw_full.find(raw_line, raw_search_cursor)
            if found_at >= 0:
                raw_search_cursor = found_at + len(raw_line)
            matched_layout: tuple[float, float] | None = None
            line_compact = re.sub(r"\s+", "", raw_line)
            if raw_layouts and line_compact:
                for pos in range(layout_cursor, min(len(raw_layouts), layout_cursor + 6)):
                    entry = raw_layouts[pos]
                    if (entry.get("c") == line_compact[:64]
                            or (line_compact[:16] and line_compact[:16] in str(entry.get("c") or ""))):
                        if entry.get("y") is not None:
                            matched_layout = (float(entry["y"]), float(entry.get("fs") or 11.0))
                        layout_cursor = pos + 1
                        break
            if not line:
                removed["running_header_footer"] += 1
                continue
            preserve_table_header = (
                (is_table_source or "|" in line)
                and "|" in line
                and _is_table_header_row([cell.strip() for cell in line.split("|")])
            )
            if (
                not preserve_table_header
                and _looks_like_noise(line, noise_keys)
                and not (preserve_obligations and _has_obligation_signal(line))
            ):
                if kept and (_is_pure_blank_signature(line) or _is_empty_format_table_row(line)):
                    hard_breaks.add(len(kept))
                removed["running_header_footer" if _line_key(line) in noise_keys else "boilerplate"] += 1
                continue
            if line in _CLEAN_BOILERPLATE:
                removed["boilerplate"] += 1
                continue
            seg_start = 0
            seg_end = len(line)
            if found_at >= 0:
                inner = raw_line.find(line)
                if inner >= 0:
                    seg_start = found_at + inner
                    seg_end = seg_start + len(line)
                else:
                    seg_start = found_at
                    seg_end = found_at + len(raw_line)
            kept_segments.append({
                "parsed_ordinal": parsed_ordinal,
                "page": page,
                "start": seg_start,
                "end": seg_end,
                "block_index": meta.get("block_index"),
                "line_index": len(kept),
                "merged_line_index": len(kept),
                "source": "primary",
                "synthetic": False,
            })
            kept.append(line)
            kept_layouts.append(matched_layout)
        if kept and all("|" in item and _is_table_header_row([c.strip() for c in item.split("|")]) for item in kept):
            kept = []
            kept_layouts = []
        if len(kept_layouts) >= 2:
            steps: list[float] = []
            for prev_m, curr_m in zip(kept_layouts, kept_layouts[1:], strict=False):
                if prev_m is None or curr_m is None:
                    continue
                dy = abs(prev_m[0] - curr_m[0])
                if 0.75 * curr_m[1] <= dy <= 1.85 * curr_m[1]:
                    steps.append(dy)
            base_step = min(steps) if steps else None
            for idx in range(1, len(kept_layouts)):
                prev_m, curr_m = kept_layouts[idx - 1], kept_layouts[idx]
                if prev_m is None or curr_m is None:
                    continue
                dy = abs(prev_m[0] - curr_m[0])
                fs = max(curr_m[1], prev_m[1], 8.0)
                threshold = max(base_step * 1.32, fs * 1.55) if base_step else (fs * 1.85)
                if dy > threshold:
                    hard_breaks.add(idx)
        body = "\n".join(kept).strip()
        if not body:
            removed["blank_template"] += 1
            _fold_record(trace, unit, "noise_or_blank_template", "重复页眉页脚/格式空行/模板段，已折叠", stage="clean")
            if cleaned:
                cleaned[-1].skipped_following_gap = True
            continue
        body_has_signal = bool(preserve_obligations and _has_obligation_signal(body))
        if (("目录" in body and len(body) <= 300) or (
            body.startswith("第一章 招标公告") and len(body) <= 260
        ) or (body.startswith("格式文件") and len(body) <= 180 and "★" not in body and "▲" not in body)) and not body_has_signal:
            removed["cover_or_toc"] += 1
            _fold_record(trace, unit, "cover_or_toc", "目录/公告/格式封面短段，已折叠", stage="clean")
            if body.strip() == "目录":
                in_toc = True
            if cleaned:
                cleaned[-1].skipped_following_gap = True
            continue
        if index == 0 and len(body) <= 180 and (
            "招标文件" in body or "采购文件" in body or "项目名称" in body
        ) and not any(mark in body for mark in ("★", "▲", "参数", "要求")) and not body_has_signal:
            removed["cover_or_toc"] += 1
            _fold_record(trace, unit, "cover_block", "文首封面信息段，已折叠", stage="clean")
            if cleaned:
                cleaned[-1].skipped_following_gap = True
            continue
        can_merge_paragraph = (
            cleaned
            and not getattr(cleaned[-1], "skipped_following_gap", False)
            and getattr(cleaned[-1], "block_type", None) != "table"
            and not str(getattr(cleaned[-1], "page_or_section", "") or "").startswith(("表格", "工作表"))
            and getattr(cleaned[-1], "outline_level", None) is None
            and block_type != "table"
            and outline_level is None
            and not is_table_source
        )
        if (can_merge_paragraph
                and re.search(r"[,，、:：;；]\s*$", cleaned[-1].raw_text) and (
            not (re.match(r"^第\s*\d+\s*页", str(cleaned[-1].page_or_section))
                 and re.match(r"^第\s*\d+\s*页", str(page))
                 and cleaned[-1].page_or_section != page)
            and
            not re.match(r"^(?:第[一二三四五六七八九十\d]+[章节]|\d+(?:\.\d+)*\s|[（(]?[一二三四五六七八九十]+[）)、]|★|▲)", body)
            and len(cleaned[-1].raw_text) < 800
        )):
            prev_raw = str(cleaned[-1].raw_text or "")
            trimmed_prev = prev_raw.rstrip()
            trim_delta = len(prev_raw) - len(trimmed_prev)
            last_prev_line_idx = max(0, len(trimmed_prev.splitlines()) - 1) if trimmed_prev else 0
            cleaned[-1].raw_text = trimmed_prev + body
            cleaned[-1].page_or_section = f"{cleaned[-1].page_or_section}~{page}"
            prev_segs: list[dict[str, Any]] = [
                dict(s) for s in (getattr(cleaned[-1], "source_segments", ()) or ()) if isinstance(s, dict)
            ]
            if trim_delta > 0 and prev_segs and not prev_segs[-1].get("synthetic"):
                prev_segs[-1]["end"] = max(int(prev_segs[-1].get("start", 0)), int(prev_segs[-1].get("end", 0)) - trim_delta)
            if prev_segs and kept_segments:
                prev_segs.append({
                    "synthetic": True,
                    "source": "synthetic",
                    "text": "",
                    "start": 0,
                    "end": 0,
                    "merged_line_index": last_prev_line_idx,
                })
            for seg in kept_segments:
                shifted = dict(seg)
                shifted["merged_line_index"] = int(seg.get("merged_line_index", 0)) + last_prev_line_idx
                prev_segs.append(shifted)
            cleaned[-1].source_segments = prev_segs
            removed["merged_paragraphs"] += 1
            continue
        cleaned.append(SimpleNamespace(
            raw_text=body,
            source_raw_text=raw_full,
            page_or_section=page,
            source_page_or_section=page,
            ordinal=parsed_ordinal,
            meta=meta,
            block_type=block_type,
            outline_level=outline_level,
            heading_level=heading_level,
            table_rows=None,
            source_segments=kept_segments,
            hard_breaks=hard_breaks,
            skipped_following_gap=False,
        ))
    if not cleaned:
        cleaned = [SimpleNamespace(
            raw_text=(unit.raw_text or "").strip(),
            source_raw_text=str(getattr(unit, "raw_text", "") or ""),
            page_or_section=getattr(unit, "page_or_section", "正文"),
            source_page_or_section=getattr(unit, "page_or_section", "正文"),
            ordinal=getattr(unit, "ordinal", 1),
            meta=dict(getattr(unit, "meta", None) or {}),
            block_type=(getattr(unit, "meta", None) or {}).get("block_type"),
            outline_level=(getattr(unit, "meta", None) or {}).get("outline_level"),
            heading_level=(getattr(unit, "meta", None) or {}).get("heading_level"),
            table_rows=None,
            source_segments=[{
                "parsed_ordinal": int(getattr(unit, "ordinal", 1) or 1),
                "page": getattr(unit, "page_or_section", "正文"),
                "start": 0,
                "end": len(str(getattr(unit, "raw_text", "") or "")),
                "block_index": (getattr(unit, "meta", None) or {}).get("block_index"),
                "merged_line_index": 0,
                "source": "primary",
                "synthetic": False,
            }],
        ) for unit in units]
    return cleaned, removed

def _leading_clause_code(quote: str) -> str:
    """Return only a clause/project code that starts the quoted clause.

    Mid-sentence project or standard codes (XJ-2026-001, ISO-27001, RFC-2544)
    are evidence inside the sentence, never identity keys.
    """
    match = re.match(r"^(?:★|▲|\s)*([A-Za-z]{2,12}[-_]\d{2,5})(?!\d)", quote or "")
    return match.group(1) if match else ""

def _strip_chapter_placeholders(text: str) -> str:
    cleaned = _PLACEHOLDER_TAG_RE.sub("", text or "")
    return _PLACEHOLDER_CHARS_RE.sub("", cleaned)

def _is_chapter_placeholder(cell: str) -> bool:
    raw = (cell or "").strip()
    if "★" in raw or "▲" in raw or _CLAUSE_CODE_RE.search(raw):
        return False
    stripped = _strip_chapter_placeholders(raw)
    if not stripped:
        return True
    if "|" not in raw and _SIGN_LINE_COLON_RE.match(raw):
        return True
    return bool(_SIGN_TOKEN_ONLY_RE.fullmatch(stripped))

def _is_chapter_header_cell(cell: str) -> bool:
    raw = (cell or "").strip()
    if not raw or "★" in raw or "▲" in raw or _CLAUSE_CODE_RE.search(raw):
        return False
    compact_cell = re.sub(r"[（(][^）)]{1,8}[）)]$", "", re.sub(r"\s+", "", raw))
    return compact_cell in _CHAPTER_HEADER_TOKENS

def _is_pure_blank_signature(line: str) -> bool:
    text = (line or "").strip()
    if not text or _SIGNATURE_RE.match(text) or _BLANK_SIGNATURE_RE.match(text):
        return True
    if "★" in text or "▲" in text or _CLAUSE_CODE_RE.search(text):
        return False
    if "|" not in text and _SIGN_LINE_COLON_RE.match(text):
        return True
    without_sign = _BLANK_SIGNATURE_FRAGMENT_RE.sub("", text).replace("|", " ").strip()
    if not without_sign:
        return True
    stripped = _strip_chapter_placeholders(without_sign)
    if not stripped:
        return True
    return bool(_SIGN_TOKEN_ONLY_RE.fullmatch(stripped))

def _is_empty_format_table_row(line: str) -> bool:
    if "|" not in (line or ""):
        return False
    raw_cells = [cell.strip() for cell in line.split("|")]
    if len(raw_cells) < 2:
        return False
    return _is_empty_format_cells(raw_cells)

def _line_key(line: str) -> str:
    value = re.sub(r"[Vv]?\d+", "#", line.strip())
    return re.sub(r"\s+", "", value)

def _looks_like_noise(line: str, repeated: set[str]) -> bool:
    clean = _strip_page_noise(line)
    if not clean or _PAGE_FOOTER_RE.match(clean) or _BLANK_PAGE_RE.match(clean):
        return True
    if _TOC_LINE_RE.search(clean) or _is_pure_blank_signature(clean):
        return True
    if "|" in clean and _is_empty_format_table_row(clean):
        return True
    if re.match(r"^第[一二三四五六七八九十百\d]+[章节]|^\d+(?:\.\d+){0,3}\s", clean):
        return False
    if _line_key(clean) in repeated:
        return True
    if "★" in clean or "▲" in clean or _leading_clause_code(clean):
        return False
    if _NOISE_HINT_RE.match(clean):
        return not (
            re.search(r"^(?:签字|盖章|签章|日期|说明|注)", clean)
            and (
                _SUBSTANTIVE_NUM_UNIT_RE.search(clean)
                or (_ACTION_HINT_RE.search(clean) and re.search(r"必须|须|应|不得|应当|完成|由原厂", clean))
            )
        )
    if "|" in clean and any(
        _ACTION_HINT_RE.search(cell) or _SUBSTANTIVE_NUM_UNIT_RE.search(cell)
        for cell in clean.split("|")
    ):
        return False
    if "|" in clean and len([cell for cell in clean.split("|") if cell.strip()]) >= 2 and re.search(
        r"[A-Za-z0-9\u4e00-\u9fff]", clean
    ):
        return False
    return bool(_ACTION_HINT_RE.search(clean) is None
                and not re.search(r"[，。；：、,;:]", clean)
                and len(re.findall(r"\s+", clean)) >= 2)

def _repeated_line_keys(units: list[Any], *, total_pages: int) -> set[str]:
    from collections import Counter
    if total_pages < 5:
        return set()
    counts: Counter[str] = Counter()
    seen_per_unit: set[str] = set()
    for unit in units:
        lines = [line.strip() for line in (getattr(unit, "raw_text", "") or "").splitlines() if line.strip()]
        seen_per_unit.clear()
        for line in lines[:2] + lines[-2:]:
            key = _line_key(line)
            if key and len(line) <= 220 and key not in seen_per_unit:
                counts[key] += 1
                seen_per_unit.add(key)
    return {key for key, count in counts.items() if count >= 3}

def _all_repeated_noise(units: list[Any], edge_keys: set[str]) -> set[str]:
    from collections import Counter
    counts: Counter[str] = Counter()
    samples: dict[str, str] = {}
    for unit in units:
        seen: set[str] = set()
        for line in (getattr(unit, "raw_text", "") or "").splitlines():
            line = line.strip()
            key = _line_key(line)
            if line and key not in seen:
                counts[key] += 1
                samples.setdefault(key, line)
                seen.add(key)
    result = {key for key in edge_keys if _looks_like_noise(samples.get(key, ""), set())}
    for key, count in counts.items():
        if count < 3:
            continue
        line = samples.get(key, "")
        if line and _looks_like_noise(line, set()) and not _ACTION_HINT_RE.search(line):
            result.add(key)
    return result

def _ai_datetime(value: Any) -> str | None:
    if value is None or value == "":
        return None
    text = str(value).strip().replace("年", "-").replace("月", "-").replace("日", " ")
    text = text.replace("北京时间", "").replace("（", "").replace("）", "").strip()
    text = re.sub(r"(?<=\d)\s+(?=[-/])", "", text)
    text = re.sub(r"(?<=[-/])\s+(?=\d)", "", text)
    match = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:(?:\s+|T)\s*(\d{1,2}):(\d{2})(?::(\d{2}))?)?", text)
    if not match:
        return None
    year, month, day, hour, minute, second = match.groups()
    suffix = "+08:00"
    tz = re.search(r"(Z|[+-]\d{2}:?\d{2})\s*$", text)
    if tz:
        suffix = tz.group(1)
        if ":" not in suffix and suffix != "Z":
            suffix = suffix[:3] + ":" + suffix[3:]
    return f"{int(year):04d}-{int(month):02d}-{int(day):02d}T{int(hour or 0):02d}:{int(minute or 0):02d}:{int(second or 0):02d}{suffix}"

def _is_table_header_row(cells: Sequence[str]) -> bool:
    non_empty = [cell.strip() for cell in cells if cell.strip()]
    if len(cells) < 2 or len(non_empty) < 2:
        return False
    if any("★" in cell or "▲" in cell or _CLAUSE_CODE_RE.search(cell) for cell in non_empty):
        return False
    if re.fullmatch(r"[（(]?\d{1,4}[）).、]?", cells[0].strip()):
        return False
    return all(_is_chapter_header_cell(cell) for cell in non_empty)

