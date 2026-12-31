"""Unified Finding construction and Phase 2b audit-hook formatting."""

from __future__ import annotations

import re
from typing import Any

from core.models import Finding
from core.validation import finding

PHASE2B_RULES_VERSION = "phase2b-det-v1"
PHASE2B_LOCATION_KEYS = ("doc_id", "section_id", "section_path", "paragraph_id", "page_no", "table_cell", "char_start", "char_end")

CONTACT_MOBILE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
CONTACT_HOTLINE_RE = re.compile(r"(?<!\d)(?:400|800)[-\s]?\d{3}[-\s]?\d{4}(?!\d)")
CONTACT_LANDLINE_RE = re.compile(r"(?<!\d)0\d{2,3}[-\s]?\d{7,8}(?!\d)")
CONTACT_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def as_dict(obj: Any) -> dict[str, Any]:
    """Coerce a Pydantic model or mapping into a plain JSON-compatible dict."""
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json")
    return dict(obj) if isinstance(obj, dict) else {}


def mask_contact_number(value: str) -> str:
    """Mask a phone/hotline/email while preserving a human-checkable prefix/suffix."""
    text = str(value)
    if CONTACT_HOTLINE_RE.fullmatch(text):
        digits = re.sub(r"\D", "", text)
        return f"{digits[:3]}-***-**{digits[-2:]}"
    if CONTACT_MOBILE_RE.fullmatch(text):
        return f"{text[:3]}******{text[-2:]}"
    if CONTACT_LANDLINE_RE.fullmatch(text):
        return f"{text[:3]}****{text[-2:]}"
    if CONTACT_EMAIL_RE.fullmatch(text):
        local, _, domain = text.partition("@")
        return f"{local[:2]}***@{domain}"
    return text


def phase2b_finding(
    rule_id: str,
    code: str,
    message: str,
    *,
    severity: str = "blocker",
    target_id: str,
    section_domain: str = "tech_body",
    location: dict[str, Any] | None = None,
    matched: str = "",
    suggested_fix: str = "",
    non_disableable: bool = False,
    extra: dict[str, Any] | None = None,
) -> Finding:
    loc = {key: None for key in PHASE2B_LOCATION_KEYS}
    loc.update(location or {})
    details: dict[str, Any] = {
        "rules_version": PHASE2B_RULES_VERSION,
        "section_domain": section_domain,
        "location": loc,
        "matched_excerpt_redacted": mask_contact_number(matched),
        "suggested_fix": suggested_fix,
        "audit_hook": {
            "allow_ignore_with_reason": True,
            "allow_pack_rule_toggle": not non_disableable,
            "non_disableable_policy": non_disableable,
            "require_reason_min_chars": 4,
            "disposition": "open",
            "ignore_reason": None,
            "decided_by": None,
            "decided_at": None,
        },
        **(extra or {}),
    }
    return Finding(
        rule_id=rule_id, severity=severity, blocking=(severity == "blocker"),  # type: ignore[arg-type]
        target_id=target_id, code=code, message=message, details=details,
    )


class FindingCollector:
    """Compact collector replacing verbose Finding(...) construction across rules."""

    def __init__(self, rule_id: str) -> None:
        self.rule_id = rule_id
        self.items: list[Finding] = []

    def block(self, code: str, message: str, *, target_id: str, rule_id: str | None = None, **kwargs: Any) -> None:
        self.items.append(finding(rule_id or self.rule_id, code, message, target_id=target_id, **kwargs))

    def note(
        self, code: str, message: str, *, target_id: str, severity: str = "human_decision_required",
        blocking: bool = False, rule_id: str | None = None, details: dict[str, Any] | None = None, **kwargs: Any,
    ) -> None:
        self.items.append(Finding(
            rule_id=rule_id or self.rule_id, severity=severity, blocking=blocking,  # type: ignore[arg-type]
            target_id=target_id, code=code, message=message, details=details or {}, **kwargs,
        ))

    def p2b(self, code: str, message: str, *, target_id: str, rule_id: str | None = None, **kwargs: Any) -> None:
        self.items.append(phase2b_finding(rule_id or self.rule_id, code, message, target_id=target_id, **kwargs))

    def extend(self, findings: list[Finding]) -> None:
        self.items.extend(findings)
