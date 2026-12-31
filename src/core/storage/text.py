"""Unicode normalization, page/section splitting and search text projection."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

_PAGE_MARKER = re.compile(r"^\s*\[\[page:(?P<label>.+?)\]\]\s*$", re.MULTILINE)
_WS = re.compile(r"\s+")


def strip_invisible_and_ws(text: str) -> str:
    """Remove whitespace and Unicode Cc/Cf characters (zero-width, BOM, ...)."""
    return "".join(
        ch
        for ch in text
        if not ch.isspace() and unicodedata.category(ch) not in {"Cc", "Cf"}
    )


def collapse_ws(text: str) -> str:
    return _WS.sub(" ", text).strip()


def normalize_for_match(text: str) -> str:
    """NFKC + casefold + collapsed whitespace with no invisible characters."""
    cleaned = strip_invisible_and_ws(text)
    return collapse_ws(unicodedata.normalize("NFKC", cleaned).casefold())


def search_projection(text: str) -> str:
    """The deterministic `source_units.search_text` projection."""
    return normalize_for_match(text)


@dataclass(frozen=True)
class ParsedUnit:
    page_or_section: str
    raw_text: str
    search_text: str


def split_units(text: str, default_label: str = "全文") -> list[ParsedUnit]:
    """Split a fixed UTF-8 teaching sample into anchored units.

    Phase 1 deliberately does not parse PDF/Word.  Sample authors mark anchors
    with `[[page:第3章/3.1.2]]` lines; unmarked files become one unit.
    """
    matches = list(_PAGE_MARKER.finditer(text))
    units: list[ParsedUnit] = []
    if not matches:
        body = text.strip()
        if body:
            units.append(ParsedUnit(default_label, body, search_projection(body)))
        return units
    if matches[0].start() > 0:
        prefix = text[: matches[0].start()].strip()
        if prefix:
            units.append(ParsedUnit(default_label, prefix, search_projection(prefix)))
    for idx, match in enumerate(matches):
        label = match.group("label").strip()
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        body = text[start:end].strip()
        if body:
            units.append(ParsedUnit(label, body, search_projection(body)))
    return units


def excerpt(text: str, needle: str, width: int = 120) -> str:
    """Return a bounded excerpt around the first normalized literal hit."""
    norm_text = normalize_for_match(text)
    norm_needle = normalize_for_match(needle)
    pos = norm_text.find(norm_needle)
    if pos < 0:
        return collapse_ws(text)[:width]
    # Positions refer to the normalized projection; use a coarse window on raw
    # text.  Exact offsets for evidence are re-established by the anchor verifier.
    head = max(0, pos - width // 3)
    return collapse_ws(text)[head : head + width]
