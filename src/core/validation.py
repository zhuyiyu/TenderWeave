"""Framework-neutral validation data passed to Domain Pack validators."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

from core.models import Finding, Scope


@dataclass
class ValidationItem:
    item_id: str
    item_kind: str
    revision: int
    status: str
    body: dict[str, Any]
    ext: dict[str, Any] = field(default_factory=dict)
    source_doc_id: str | None = None
    source_unit_id: int | None = None
    evidence_id: str | None = None
    approved_at: str | None = None

    @property
    def verification_status(self) -> str | None:
        return self.ext.get("verification_status")


@dataclass
class ValidationEvidence:
    evidence_id: str
    source_doc_id: str
    unit_id: int
    source_quote: str
    locator: dict[str, Any] = field(default_factory=dict)


@dataclass
class ValidationSource:
    source_doc_id: str
    sha256: str
    version_label: str
    relative_path: str
    ext: dict[str, Any] = field(default_factory=dict)


@dataclass
class ValidationContext:
    scope: Scope
    items: list[ValidationItem]
    evidences: list[ValidationEvidence]
    sources: dict[str, ValidationSource]
    bid_deadline: date | None = None
    section_index: dict[str, str] | None = None
    hash_ok: dict[str, bool] = field(default_factory=dict)
    approved_item_ids: set[str] | None = None
    evidence_binding_errors: list[tuple[str, str, str]] = field(default_factory=list)

    def current(self, kind: str) -> list[ValidationItem]:
        return [item for item in self.items if item.item_kind == kind]

    def by_id(self, item_id: str) -> ValidationItem | None:
        for item in self.items:
            if item.item_id == item_id:
                return item
        return None

    def evidence(self, evidence_id: str) -> ValidationEvidence | None:
        for item in self.evidences:
            if item.evidence_id == evidence_id:
                return item
        return None


def finding(
    rule_id: str,
    code: str,
    message: str,
    *,
    target_id: str,
    source_doc_id: str | None = None,
    page_or_section: str | None = None,
    details: dict[str, Any] | None = None,
) -> Finding:
    return Finding(
        rule_id=rule_id,
        severity="blocker",
        blocking=True,
        target_id=target_id,
        code=code,
        message=message,
        source_doc_id=source_doc_id,
        page_or_section=page_or_section,
        details=details or {},
    )
