"""0-LLM prose norm phrase audit for authored bid body paragraphs.

Deterministic checks only: whitelist-masked Chinese quantity numerals, redundant
body parentheses, marketing fluff, and hand-typed fake headings. The auditor
never edits source text or DOCX files; it only reports exact paragraph offsets
and rewrite suggestions for human review.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

_WHITELIST_RAW = (
    "一体化 一致性 进一步 统一 唯一 一定 一般 第一 第三方 双活 双重 双向 全面 万无一失 二次开发 三方对照 "
    "三化六防 零侵入 零漏报 零信任 五元组 千兆 万兆 百兆 十兆 三权分立 第一责任人 万条 万元 万台 第一人称 "
    "一律 一方面 第一次 万一 第一年 二合一 三维 三层架构 三级等保 双机 双电源 双链路 双因子 两地三中心 "
    "四层 七层 第一时间 一次验收 一次性 同一 一旦"
)
_BUILTIN_WHITELIST: tuple[str, ...] = tuple(_WHITELIST_RAW.split())

_EXEMPT_ROLES = frozenset({"tender_quote", "verbatim_source", "external_reference"})

_CN_DIGITS = dict(zip("零〇一二两三四五六七八九", (0, 0, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9), strict=True))
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}

_QUANTITY_RAW = (
    "个工作日 工作日 个月 小时 分钟 公里 万元 Mbps Gbps 台 套 个 项 名 人 年 月 天 日 周 秒 倍 层 路 口 核 "
    "次 份 张 页 米 元 % ‰ GB TB MB"
)
_QUANTITY_UNITS: tuple[str, ...] = tuple(_QUANTITY_RAW.split())
_QUANTITY_RE = re.compile(
    r"(?P<num>[一二两三四五六七八九十百千万亿]+)(?P<gap>\s*)(?P<unit>"
    + "|".join(re.escape(unit) for unit in sorted(_QUANTITY_UNITS, key=len, reverse=True))
    + ")",
    re.IGNORECASE,
)

_PAREN_RE = re.compile(r"（([^（）\n]{1,120})）|\(([^()\n]{1,120})\)")
_STANDARD_CODE_RE = re.compile(
    r"(?:GB/T|GB/Z|GB|ISO/IEC|ISO|IEC|IEEE|YD/T|YD|DL/T|GA/T|HJ|CJJ|JGJ|SJ/T|RFC|T/[A-Z0-9]+)\s*\d",
    re.IGNORECASE,
)
_MODEL_SPEC_RE = re.compile(r"(?:model|型号|规格|type)\s*[:：]?\s*[A-Za-z0-9][A-Za-z0-9._+/-]*", re.IGNORECASE)
_MODEL_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+/-]*(?:\s+[A-Za-z0-9][A-Za-z0-9._+/-]*)*$")
_LAW_NAME_RE = re.compile(r"(?:中华人民共和国.+?(?:法|条例|办法|规定)|《[^》]+》|.{1,30}(?:法|条例|办法)$)")

_MARKETING_PHRASES: tuple[str, ...] = ("我们将", "郑重承诺", "绝对保证", "彻底清零", "100%无故障")
_MARKETING_RE = re.compile("|".join(re.escape(phrase) for phrase in sorted(_MARKETING_PHRASES, key=len, reverse=True)))

_FAKE_HEADING_RE = re.compile(
    r"^\s*(?P<num>"
    r"\d+(?:\.\d+)+\.?(?=\s)"
    r"|\d+[.、](?=\s)"
    r"|第[一二三四五六七八九十百\d]+[章节]"
    r"|[一二三四五六七八九十]+[、.]"
    r")"
)
_NATIVE_HEADING_STYLE_RE = re.compile(r"^(?:heading|标题)\s*[1-9]\d*$", re.IGNORECASE)


def _chinese_to_arabic(raw: str) -> int | None:
    if not raw:
        return None
    total = 0
    section = 0
    number = 0
    for char in raw:
        if char in _CN_DIGITS:
            number = _CN_DIGITS[char]
        elif char in _CN_UNITS:
            section += (number or 1) * _CN_UNITS[char]
            number = 0
        elif char == "万":
            total += (section + number or 1) * 10000
            section = 0
            number = 0
        elif char == "亿":
            total = (total + section + number or 1) * 100000000
            section = 0
            number = 0
        else:
            return None
    return total + section + number


def _mask_terms(text: str, terms: Sequence[str]) -> str:
    buf = list(text)
    for term in sorted({term for term in terms if term}, key=len, reverse=True):
        cursor = 0
        while True:
            at = text.find(term, cursor)
            if at < 0:
                break
            buf[at : at + len(term)] = ["\u3000"] * len(term)
            cursor = at + len(term)
    return "".join(buf)


def _is_exempt_parenthetical(inner: str) -> bool:
    stripped = inner.strip()
    if not stripped:
        return True
    if _STANDARD_CODE_RE.search(stripped) or _MODEL_SPEC_RE.search(stripped) or _LAW_NAME_RE.fullmatch(stripped):
        return True
    return bool(_MODEL_TOKEN_RE.fullmatch(stripped) and re.search(r"\d", stripped))


def _value(record: Any, key: str, default: Any = None) -> Any:
    if isinstance(record, Mapping):
        return record.get(key, default)
    return getattr(record, key, default)


def _extract_docx_paragraphs(path: str | Path) -> list[dict[str, Any]]:
    from core.services.parsing.hub import DocumentHub

    document = DocumentHub().parse_document(Path(path))
    records: list[dict[str, Any]] = []
    for block in getattr(document, "structured_blocks", ()) or ():
        kind = str(getattr(block, "kind", "") or "")
        text = str(getattr(block, "text", "") or "").strip()
        if not text:
            continue
        if kind == "heading":
            level = int(getattr(block, "heading_level", 0) or 1)
            records.append(
                {"paragraph_index": len(records), "text": text, "style": f"Heading {level}", "role": "authored"}
            )
        elif kind == "table":
            records.append({"paragraph_index": len(records), "text": text, "style": "Table Grid", "role": "table_cell"})
        elif kind == "paragraph":
            records.append({"paragraph_index": len(records), "text": text, "style": "Normal", "role": "authored"})
    return records


def _normalize_paragraphs(
    paragraphs: Iterable[Any] | None,
    *,
    docx_path: str | Path | None,
) -> list[dict[str, Any]]:
    if docx_path is None and isinstance(paragraphs, (str, Path)):
        docx_path = paragraphs
        paragraphs = None
    if paragraphs is None and docx_path is None:
        raise ValueError("paragraphs or docx_path is required")
    raw_records: list[Any] = list(paragraphs or ())
    if docx_path is not None:
        raw_records.extend(_extract_docx_paragraphs(docx_path))
    normalized: list[dict[str, Any]] = []
    for position, record in enumerate(raw_records):
        text = str(_value(record, "text", _value(record, "content", "")) or "")
        index_raw = _value(record, "paragraph_index", position)
        try:
            index = int(index_raw)
        except (TypeError, ValueError):
            index = position
        normalized.append(
            {
                "paragraph_index": index,
                "text": text,
                "style": str(_value(record, "style", "Normal") or "Normal").strip(),
                "role": str(_value(record, "role", "authored") or "authored").strip().casefold(),
            }
        )
    return normalized


def audit_bid_phrases(
    paragraphs: Iterable[Any] | None = None,
    *,
    docx_path: str | Path | None = None,
    whitelist: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Audit authored bid prose without guessing or rewriting source text."""
    whitelist_terms = (*_BUILTIN_WHITELIST, *(str(term) for term in (whitelist or ())))
    records = _normalize_paragraphs(paragraphs, docx_path=docx_path)
    findings: list[dict[str, Any]] = []

    def add(code: str, record: dict[str, Any], match_start: int, match_end: int, matched: str, suggestion: str) -> None:
        findings.append(
            {
                "code": code,
                "paragraph_index": record["paragraph_index"],
                "matched": matched,
                "start": match_start,
                "end": match_end,
                "suggestion": suggestion,
            }
        )

    for record in records:
        text = record["text"]
        role = record["role"]
        if not text.strip() or role in _EXEMPT_ROLES:
            continue

        masked = _mask_terms(text, whitelist_terms)
        for match in _QUANTITY_RE.finditer(masked):
            raw = match.group(0)
            arabic = _chinese_to_arabic(match.group("num"))
            replacement = f"{arabic}{match.group('gap')}{match.group('unit')}" if arabic is not None else raw
            add(
                "CHINESE_NUMERAL_IN_QUANTITY",
                record,
                match.start(),
                match.end(),
                raw,
                replacement,
            )

        if role == "authored":
            for match in _PAREN_RE.finditer(text):
                inner = match.group(1) if match.group(1) is not None else str(match.group(2) or "")
                if _is_exempt_parenthetical(inner):
                    continue
                add(
                    "BODY_PARENTHESES",
                    record,
                    match.start(),
                    match.end(),
                    match.group(0),
                    "改为逗号承接句或独立句，不自动改写",
                )

        for match in _MARKETING_RE.finditer(text):
            add(
                "MARKETING_FLUFF",
                record,
                match.start(),
                match.end(),
                match.group(0),
                "改为客观平实陈述，删除营销化或绝对化表述",
            )

        if role == "authored" and not _NATIVE_HEADING_STYLE_RE.fullmatch(record["style"]):
            heading = _FAKE_HEADING_RE.match(text)
            if heading is not None:
                prefix = heading.group("num")
                add(
                    "FAKE_HEADING_STYLE",
                    record,
                    heading.start("num"),
                    heading.end("num"),
                    prefix,
                    "改用 Word 原生 Heading 标题样式，禁止正文手敲序号冒充标题",
                )

    findings.sort(key=lambda item: (item["paragraph_index"], item["start"], item["code"]))
    counts: dict[str, int] = {}
    for item in findings:
        counts[item["code"]] = counts.get(item["code"], 0) + 1
    return {
        "findings": findings,
        "finding_count": len(findings),
        "paragraph_count": len(records),
        "counts": counts,
    }
