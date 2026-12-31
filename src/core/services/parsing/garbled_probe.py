"""Deterministic garbled-font probe for PDF page text (0 LLM)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class GarbledProbeResult:
    garbled: bool
    garbled_ratio: float
    readable_ratio: float
    char_count: int
    reasons: tuple[str, ...] = field(default_factory=tuple)


def _classify(text: str) -> tuple[int, int, int, int, int]:
    total = len(text)
    bad = 0
    cid = 0
    readable = 0
    cjk_ascii = 0
    for ch in text:
        code = ord(ch)
        if ch == "\ufffd" or (code < 0x20 and ch not in "\n\r\t"):
            bad += 1
        elif 0xE000 <= code <= 0xF8FF:
            cid += 1
        elif ch.isprintable():
            if ch.isalnum() or 0x4E00 <= code <= 0x9FFF:
                readable += 1
                if ch.isascii() or 0x4E00 <= code <= 0x9FFF:
                    cjk_ascii += 1
    return total, bad, cid, readable, cjk_ascii


def detect_garbled_pdf_page(text: str, font_stats: dict[str, Any] | None = None) -> GarbledProbeResult:
    raw = str(text or "")
    total, bad, pua, readable, cjk_ascii = _classify(raw)
    cid_tokens = 0
    lowered = raw.lower()
    pos = 0
    while True:
        idx = lowered.find("(cid:", pos)
        if idx < 0:
            break
        cid_tokens += 1
        pos = idx + 5
    bad += cid_tokens * 3
    garbled_ratio = (bad / total) if total else 0.0
    pua_ratio = ((pua + cid_tokens) / total) if total else 0.0
    readable_ratio = (cjk_ascii / total) if total else 0.0
    reasons: list[str] = []
    if garbled_ratio > 0.02:
        reasons.append("replacement_or_control_chars")
    if pua_ratio > 0.03:
        reasons.append("pua_or_cid_residue")
    if total >= 40 and readable_ratio < 0.45:
        reasons.append("low_readable_ratio")
    if font_stats and (font_stats.get("tounicode_missing") is True or font_stats.get("garbled_font") is True):
        reasons.append("font_cmap_garbled")
    return GarbledProbeResult(
        garbled=bool(reasons),
        garbled_ratio=round(garbled_ratio, 6),
        readable_ratio=round(readable_ratio, 6),
        char_count=total,
        reasons=tuple(reasons),
    )
