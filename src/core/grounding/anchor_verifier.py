"""Grounding guards: anchor triple verification and recursive extraction."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Iterator

from core.storage.text import normalize_for_match, strip_invisible_and_ws

_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_ASCII_TOKEN = re.compile(r"[a-z0-9][a-z0-9_.%/-]*")
_TOKEN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]|[a-z0-9][a-z0-9_.%/-]*")


def compact(text: str) -> str:
    return "".join(
        ch for ch in unicodedata.normalize("NFKC", text).casefold() if not ch.isspace()
    )


def tokenize(text: str) -> list[str]:
    return _TOKEN.findall(unicodedata.normalize("NFKC", text).casefold())


def lcs_match(quote_tokens: list[str], source_tokens: list[str]) -> tuple[int, int, int]:
    """Return (lcs_len, start_idx, end_idx) with minimal cover span."""
    n, m = len(quote_tokens), len(source_tokens)
    if n == 0 or m == 0:
        return 0, 0, -1
    # DP table of LCS lengths for prefixes.
    dp = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        qi = quote_tokens[i - 1]
        row, prev = dp[i], dp[i - 1]
        for j in range(1, m + 1):
            if qi == source_tokens[j - 1]:
                row[j] = prev[j - 1] + 1
            else:
                row[j] = row[j - 1] if row[j - 1] >= prev[j] else prev[j]
    lcs_len = dp[n][m]
    # Traceback to identify which source positions were matched.
    i, j = n, m
    positions: list[int] = []
    while i > 0 and j > 0:
        if quote_tokens[i - 1] == source_tokens[j - 1]:
            positions.append(j - 1)
            i -= 1
            j -= 1
        elif dp[i - 1][j] >= dp[i][j - 1]:
            i -= 1
        else:
            j -= 1
    if not positions:
        return 0, 0, -1
    positions.reverse()
    return lcs_len, positions[0], positions[-1]


@dataclass(frozen=True)
class AnchorCheck:
    passed: bool
    method: str
    coverage: float
    span_density: float
    char_start: int | None = None
    char_end: int | None = None
    reason: str = ""


def check_quote(quote: str, source_text: str) -> AnchorCheck:
    cleaned = strip_invisible_and_ws(quote)
    if len(cleaned) < 6:
        return AnchorCheck(False, "none", 0.0, 0.0, reason="source_quote 有效字符不足 6 个")
    cq = compact(quote)
    cs = compact(source_text)
    if len(cq) >= 6 and cq in cs:
        start = cs.find(cq)
        return AnchorCheck(True, "exact", 1.0, 1.0, start, start + len(cq))
    qt = tokenize(quote)
    st = tokenize(source_text)
    lcs_len, start, end = lcs_match(qt, st)
    coverage = lcs_len / len(qt) if qt else 0.0
    span = (end - start + 1) if end >= start else 0
    density = lcs_len / span if span else 0.0
    passed = coverage >= 0.85 and density >= (1 / 3)
    reason = "" if passed else f"LCS coverage={coverage:.3f}, span_density={density:.3f}"
    return AnchorCheck(passed, "lcs", coverage, density, None, None, reason)


def verify_quote_against_units(
    quote: str, page_or_section: str, units: list[tuple[str, str]]
) -> AnchorCheck:
    if not units:
        return AnchorCheck(False, "none", 0.0, 0.0, reason="来源文档没有可检索单元")
    candidates = [text for page, text in units if page == page_or_section]
    if not candidates:
        whole = [text for page, text in units if page in {"全文", "附件/配置清单"}]
        if len(units) == 1:
            whole = [units[0][1]]
        candidates = whole
    if not candidates:
        pages = ", ".join(page for page, _ in units[:5])
        return AnchorCheck(False, "page", 0.0, 0.0, reason=f"页码/章节不存在: {page_or_section}; 可用: {pages}")
    best = AnchorCheck(False, "none", 0.0, 0.0)
    for text in candidates:
        result = check_quote(quote, text)
        if result.passed:
            return result
        if result.coverage > best.coverage:
            best = result
    return best


def iter_anchors(value: Any) -> Iterator[Any]:
    """Yield duck-typed SourceAnchor instances from a Pydantic output tree."""
    if value is None:
        return
    if isinstance(value, (str, int, float, bool)):
        return
    if isinstance(value, dict):
        if {"source_doc_id", "page_or_section", "source_quote"} <= set(value):
            yield value
            return
        for item in value.values():
            yield from iter_anchors(item)
        return
    if isinstance(value, (list, tuple, set)):
        for item in value:
            yield from iter_anchors(item)
        return
    if hasattr(value, "model_dump"):
        yield from iter_anchors(value.model_dump())
        return
    if hasattr(value, "__dict__"):
        yield from iter_anchors(vars(value))


def anchor_fields(anchor: Any) -> tuple[str, str, str]:
    if isinstance(anchor, dict):
        return (
            str(anchor.get("source_doc_id", "")),
            str(anchor.get("page_or_section", "")),
            str(anchor.get("source_quote", "")),
        )
    return (anchor.source_doc_id, anchor.page_or_section, anchor.source_quote)


def normalize_key(text: str) -> str:
    return normalize_for_match(text)
