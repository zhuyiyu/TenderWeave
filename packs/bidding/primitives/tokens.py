"""Single source of truth for bidding structured tokens, ID sequences, and cross-refs."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Iterable

from core.models import Finding
from packs.bidding.primitives.finding import FindingCollector

if TYPE_CHECKING:
    from packs.protocol_phase2 import OutlineSectionNode

INLINE_EVID_RE = re.compile(r"\[(EVID-[A-Z0-9_-]+)\]")
PLACEHOLDER_TOKEN_RE = re.compile(r"【待(?:填写|补充)：([^】]{1,80})】")
SECTION_CROSS_REF_RE = re.compile(r"\[\[REF:(SEC-[A-Z0-9_-]{2,48})(?:\|mode=(number|title|full))?\]\]")
ANY_REF_TOKEN_RE = re.compile(r"\[\[REF:([^\]]*)\]\]")
ID_SEQ_RE = re.compile(r"^([A-Z]+)-(\d+)$")
REQ_ID_NUM_RE = re.compile(r"^REQ-(\d+)$")
FMT_ID_NUM_RE = re.compile(r"^FMT-(\d+)$")
SEC_ID_RE = re.compile(r"^SEC-[A-Z0-9_-]{2,48}$")


def extract_explicit_placeholders(text: str) -> list[str]:
    """Return all explicit `【待填写：...】` labels found in text, preserving order."""
    return [match.group(1).strip() for match in PLACEHOLDER_TOKEN_RE.finditer(text)]


def placeholder_release_findings(
    text: str,
    target_id: str,
    *,
    release_mode: str = "formal",
) -> list[Finding]:
    """Check unresolved `【待填写：...】` placeholders against export/release mode."""
    labels = extract_explicit_placeholders(text)
    if not labels:
        return []
    fc = FindingCollector("DET-008")
    details = {"placeholders": labels, "release_mode": release_mode}
    if release_mode == "review_draft":
        fc.note(
            "UNRESOLVED_PLACEHOLDER_REVIEW_ONLY",
            f"审阅副本保留未补全占位项 {len(labels)} 处（不得作为正式放行稿）: {labels}",
            target_id=target_id,
            details=details,
        )
    else:
        fc.block(
            "UNRESOLVED_PLACEHOLDER_BLOCKER",
            f"存在未补全的显式占位项 {len(labels)} 处，正式放行/导出阻断: {labels}",
            target_id=target_id,
            details=details,
        )
    return fc.items


def check_id_sequence(ids: Iterable[str]) -> tuple[list[str], list[str]]:
    """Return (duplicates, missing sequence numbers) per `PREFIX-###` family."""
    values = list(ids)
    duplicates: list[str] = []
    seen: set[str] = set()
    for value in values:
        if value in seen and value not in duplicates:
            duplicates.append(value)
        seen.add(value)
    gaps: list[str] = []
    groups: dict[str, list[int]] = {}
    for value in set(values):
        match = ID_SEQ_RE.match(value)
        if match:
            groups.setdefault(match.group(1), []).append(int(match.group(2)))
    for prefix, numbers in groups.items():
        ordered = sorted(numbers)
        for expected in range(ordered[0], ordered[-1] + 1):
            if expected not in ordered:
                gaps.append(f"{prefix}-{expected:03d}")
    return sorted(duplicates), sorted(gaps)


def id_sequence_findings(ids: Iterable[str], *, target_id: str = "ledger") -> list[Finding]:
    duplicates, gaps = check_id_sequence(ids)
    fc = FindingCollector("DET-003")
    for dup in duplicates:
        fc.block("ID_DUPLICATE", f"编号重复: {dup}", target_id=dup)
    for gap in gaps:
        fc.block("ID_GAP", f"编号跳号缺失: {gap}", target_id=gap)
    return fc.items


def extract_ref_sec_id(token: str) -> str | None:
    stripped = str(token or "").strip()
    m = SECTION_CROSS_REF_RE.fullmatch(stripped)
    if m:
        return m.group(1)
    return stripped if SEC_ID_RE.fullmatch(stripped) else None


def render_section_cross_refs(
    text: str,
    active_sections: dict[str, OutlineSectionNode | dict[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    """Deterministically resolve & render `[[REF:SEC-...|mode=...]]` tokens against active outline."""
    records: list[dict[str, Any]] = []

    def _get_sec(sec_id: str) -> tuple[bool, str | None, str]:
        node = active_sections.get(sec_id)
        if node is None:
            return False, None, ""
        if not isinstance(node, dict):
            return bool(node.active), node.section_no, node.title
        return bool(node.get("active", True)), str(node.get("section_no") or ""), str(node.get("title") or "")

    def _replace(match: re.Match[str]) -> str:
        full_tok = match.group(0)
        valid = SECTION_CROSS_REF_RE.fullmatch(full_tok)
        if not valid:
            records.append({"token": full_tok, "section_id": None, "mode": None, "status": "malformed", "resolved_section_no": None})
            return full_tok
        sec_id, mode = valid.group(1), valid.group(2) or "full"
        active, sec_no, title = _get_sec(sec_id)
        if not active or not sec_no:
            records.append({"token": full_tok, "section_id": sec_id, "mode": mode, "status": "broken_target", "resolved_section_no": None})
            return full_tok
        records.append({"token": full_tok, "section_id": sec_id, "mode": mode, "status": "resolved", "resolved_section_no": sec_no, "resolved_title": title})
        if mode == "number":
            return sec_no
        if mode == "title":
            return f"《{title}》"
        return f"第 {sec_no} 节《{title}》"

    return ANY_REF_TOKEN_RE.sub(_replace, text), records
