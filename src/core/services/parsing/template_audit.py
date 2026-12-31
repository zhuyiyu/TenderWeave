"""0-LLM template slot extraction and cross-bidder entity leak auditing."""

from __future__ import annotations

import re
from typing import Any, Iterable

SLOT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("underscore_blank", re.compile(r"_{2,}|＿{2,}")),
    ("paren_blank", re.compile(r"[（(]\s{1,8}[）)]")),
    ("date_slot", re.compile(r"(?:20\d{2}|年|月|日)\s*[年./-]\s*[_\s（）()]{2,}|____年__月__日")),
    ("placeholder", re.compile(r"(?:【\s*待填[^】]*】|<待填[^>]*>|待填写|请填写)")),
    ("slash_blank", re.compile(r"(?:/){3,}")),
)


def extract_template_slots(docx_blocks: Iterable[Any]) -> list[dict[str, Any]]:
    """Deterministically extract fill-in slots from blocks/strings (0 LLM)."""
    slots: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for idx, block in enumerate(docx_blocks or ()):
        if isinstance(block, str):
            text = block
            locator = f"block-{idx + 1}"
        elif isinstance(block, dict):
            text = str(block.get("text") or block.get("content") or "")
            locator = str(block.get("locator") or block.get("block_id") or f"block-{idx + 1}")
        else:
            text = str(getattr(block, "text", "") or "")
            locator = str(getattr(block, "locator", f"block-{idx + 1}") or f"block-{idx + 1}")
        for kind, pattern in SLOT_PATTERNS:
            for match in pattern.finditer(text):
                raw = match.group(0)
                key = (locator, f"{kind}:{raw}")
                if key in seen:
                    continue
                seen.add(key)
                slots.append(
                    {
                        "slot_id": f"slot-{len(slots) + 1:04d}",
                        "kind": kind,
                        "text": raw,
                        "locator": locator,
                        "context": text[max(0, match.start() - 24) : match.end() + 24],
                    }
                )
    return slots


class _AuditResult(dict):
    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None


def _block_text(block: Any) -> str:
    if isinstance(block, str):
        return block
    if isinstance(block, dict):
        text = str(block.get("text") or block.get("content") or "")
        for row in block.get("rows") or ():
            if isinstance(row, (list, tuple)):
                text += "\n" + " | ".join(str(c) for c in row)
            elif isinstance(row, dict):
                text += "\n" + " | ".join(str(c) for c in row.values())
        headers = block.get("headers") or ()
        if headers:
            text += "\n" + " | ".join(str(c) for c in headers)
        return text
    text = str(getattr(block, "text", "") or "")
    for row in getattr(block, "rows", ()) or ():
        if isinstance(row, (list, tuple)) and len(row) >= 3:
            cells = row[2]
            text += "\n" + " | ".join(str(c) for c in cells)
    headers = getattr(block, "headers", ()) or ()
    if headers:
        text += "\n" + " | ".join(str(c) for c in headers)
    return text


def audit_cross_bidder_leaks(
    blocks: Iterable[Any],
    expected_bidder: str,
    reference_entities: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Deterministic cross-bidder entity leak scan (0 LLM)."""
    expected_norm = re.sub(r"\s+", "", str(expected_bidder or "")).casefold()
    entities: list[str] = []
    for entity in reference_entities or ():
        clean = str(entity or "").strip()
        if clean and re.sub(r"\s+", "", clean).casefold() != expected_norm:
            if clean not in entities:
                entities.append(clean)
    leaks: list[dict[str, Any]] = []
    for index, block in enumerate(blocks or ()):
        text = _block_text(block)
        norm = re.sub(r"\s+", "", text).casefold()
        if not norm:
            continue
        locator = (
            block.get("locator") if isinstance(block, dict) else getattr(block, "locator", "")
        ) or f"block-{index + 1}"
        for entity in entities:
            needle = re.sub(r"\s+", "", entity).casefold()
            if needle and needle in norm and needle != expected_norm:
                pos = norm.find(needle)
                leaks.append(
                    {
                        "entity": entity,
                        "expected_bidder": str(expected_bidder or ""),
                        "locator": str(locator),
                        "snippet": text[max(0, pos - 24) : pos + len(entity) + 24],
                    }
                )
    anomalies = [
        {
            "code": "CROSS_BIDDER_ENTITY_LEAK",
            "severity": "blocking",
            "auto_fixable": False,
            "evidence": f"检测到非当前投标主体残留：{item['entity']}",
            "target_id": item["locator"],
            "entity": item["entity"],
        }
        for item in leaks
    ]
    return _AuditResult(
        ok=not leaks,
        leaks=leaks,
        anomalies=anomalies,
        expected_bidder=expected_bidder,
        reference_entities=entities,
        **({"code": "CROSS_BIDDER_ENTITY_LEAK"} if leaks else {}),
    )
