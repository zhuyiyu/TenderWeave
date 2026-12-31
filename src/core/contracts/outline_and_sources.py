"""Phase 2a §11 DTOs: annotations, outline cards, templates, deviations and export."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from core.models import Id, Scope


class Phase3Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


AnnotationTag = Literal["important_star", "format", "deviation_format", "normal"]
AnnotationState = Literal["active", "withdrawn"]


class SourceAnnotationCreate(Phase3Model):
    scope: Scope
    run_id: str = Field(min_length=1, max_length=80)
    checkpoint_id: str = Field(min_length=1, max_length=80)
    expected_checkpoint_revision: int = Field(ge=1)
    expected_annotation_revision: int = Field(ge=1)
    operation_key: Id
    source_doc_id: str = Field(min_length=3, max_length=64)
    source_version: str = Field(min_length=1, max_length=80)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    unit_id: int = Field(ge=1)
    char_start: int = Field(ge=0)
    char_end: int = Field(gt=0)
    quote: str = Field(min_length=1, max_length=5000)
    tag_type: AnnotationTag
    note: str = Field(default="", max_length=2000)


class SourceAnnotationWithdraw(Phase3Model):
    scope: Scope
    annotation_id: str = Field(min_length=3, max_length=64)
    run_id: str = Field(min_length=1, max_length=80)
    checkpoint_id: str = Field(min_length=1, max_length=80)
    expected_checkpoint_revision: int = Field(ge=1)
    expected_annotation_revision: int = Field(ge=1)
    expected_revision: int = Field(ge=1)
    operation_key: Id
    reason: str = Field(default="", max_length=500)


class SourceAnnotationView(Phase3Model):
    scope: Scope
    annotation_id: str
    revision: int
    annotation_revision: int
    state: AnnotationState
    run_id: str
    checkpoint_id: str
    checkpoint_revision: int
    source_doc_id: str
    source_version: str
    source_sha256: str
    unit_id: int
    page_or_section: str
    char_start: int
    char_end: int
    quote: str
    tag_type: AnnotationTag
    note: str
    operator: str
    created_at: datetime
    withdrawn_at: datetime | None = None


class RecognitionRequest(Phase3Model):
    scope: Scope
    run_id: str = Field(min_length=1, max_length=80)
    checkpoint_id: str = Field(min_length=1, max_length=80)
    expected_checkpoint_revision: int = Field(ge=1)
    expected_annotation_revision: int = Field(ge=1)
    annotation_ids: list[str] = Field(min_length=1, max_length=100)
    operation_key: Id


class RecognitionBatchView(Phase3Model):
    scope: Scope
    batch_id: str
    revision: int
    state: Literal["pending", "completed", "failed"]
    run_id: str
    checkpoint_id: str
    annotation_revision: int
    suggestions: list[dict[str, Any]] = Field(default_factory=list)
    conflicts: list[dict[str, Any]] = Field(default_factory=list)
    notices: list[str] = Field(default_factory=list)


class OutlineCardCreate(Phase3Model):
    scope: Scope
    expected_outline_revision: int = Field(ge=1)
    operation_key: Id
    title: str = Field(min_length=1, max_length=200)
    parent_section_id: str | None = None
    sort_order: int = Field(ge=1, le=10000)
    body_text: str = Field(default="", max_length=200000)
    writing_register: Literal["technical", "commercial"] = "technical"


class OutlineCardUpdate(Phase3Model):
    scope: Scope
    section_id: str = Field(min_length=4, max_length=64)
    expected_outline_revision: int = Field(ge=1)
    expected_revision: int = Field(ge=1)
    expected_body_revision: int | None = Field(default=None, ge=1)
    operation_key: Id
    title: str | None = Field(default=None, min_length=1, max_length=200)
    active: bool | None = None
    body_text: str | None = Field(default=None, max_length=200000)
    ledger_bindings: list[str] | None = Field(default=None, max_length=200)
    cascade_subtree_deactivate: bool = False


class ReorderGroup(Phase3Model):
    parent_section_id: str | None = None
    section_ids: list[str] = Field(max_length=1000)


class OutlineReorder(Phase3Model):
    scope: Scope
    expected_outline_revision: int = Field(ge=1)
    operation_key: Id
    ordered_groups: list[ReorderGroup] = Field(min_length=1, max_length=1000)


class OutlineRefCheck(Phase3Model):
    scope: Scope
    expected_outline_revision: int = Field(ge=1)
    text: str = Field(min_length=1, max_length=200000)


class OutlineCardView(Phase3Model):
    scope: Scope
    section_id: str
    revision: int
    outline_revision: int
    active: bool
    parent_section_id: str | None
    sort_order: int
    section_no: str
    level: int
    title: str
    body_text: str
    body_revision: int
    writing_register: str
    ledger_bindings: list[str] = Field(default_factory=list)
    resolved_refs: list[dict[str, Any]] = Field(default_factory=list)
    findings: list[dict[str, Any]] = Field(default_factory=list)


class OutlineView(Phase3Model):
    scope: Scope
    outline_revision: int
    cards: list[OutlineCardView]


class TemplateExtractRequest(Phase3Model):
    scope: Scope
    source_doc_id: str = Field(min_length=3, max_length=64)
    source_version: str = Field(min_length=1, max_length=80)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    unit_id: int = Field(ge=1)
    template_kind: Literal[
        "technical_deviation", "commercial_deviation", "fixed_commitment", "fixed_response"
    ]
    target_section_id: str | None = None
    expected_outline_revision: int | None = Field(default=None, ge=1)
    operation_key: Id


class TemplateConfirmRequest(Phase3Model):
    scope: Scope
    template_id: str = Field(min_length=3, max_length=64)
    expected_revision: int = Field(ge=1)
    operation_key: Id
    cell_resolutions: list[dict[str, Any]] = Field(default_factory=list, max_length=10000)


class TemplateView(Phase3Model):
    scope: Scope
    template_id: str
    revision: int
    state: Literal["candidate", "confirmed", "superseded"]
    template_kind: str
    source_doc_id: str
    source_version: str
    source_sha256: str
    unit_id: int
    extractor_version: str
    structure: dict[str, Any]
    snapshot_sha256: str
    uncertain_cells: list[dict[str, Any]] = Field(default_factory=list)
    target_section_id: str | None = None
    confirmed_at: datetime | None = None
    created_at: datetime


class DeviationRowPatch(Phase3Model):
    scope: Scope
    row_id: str = Field(min_length=3, max_length=64)
    expected_revision: int = Field(ge=1)
    expected_outline_revision: int = Field(ge=1)
    operation_key: Id
    bidder_response_text: str | None = Field(default=None, max_length=20000)
    deviation_type: Literal["positive", "negative", "none"] | None = None
    claimed_compliance: Literal[
        "compliant", "partially_compliant", "non_compliant", "gap", "unverified"
    ] | None = None
    cited_evidence_ids: list[str] | None = Field(default=None, max_length=200)
    missing_evidence_items: list[str] | None = Field(default=None, max_length=200)


class DeviationReview(Phase3Model):
    scope: Scope
    row_id: str = Field(min_length=3, max_length=64)
    expected_revision: int = Field(ge=1)
    expected_outline_revision: int = Field(ge=1)
    operation_key: Id
    action: Literal["approve", "return", "dispose"]
    reason: str = Field(default="", max_length=2000)
    disposition_scope: list[str] = Field(default_factory=list, max_length=200)
    basis_anchor: dict[str, Any] | None = None


class DeviationRowView(Phase3Model):
    scope: Scope
    row_id: str
    revision: int
    template_id: str
    template_revision: int
    row_ordinal: int
    req_id: str
    requirement_revision: int
    section_id: str | None
    section_no: str | None = None
    source: dict[str, Any]
    response: dict[str, Any]
    grounding: dict[str, Any]
    review_state: str
    milestones: dict[str, str] = Field(default_factory=dict)
    updated_at: datetime


class AssistRequest(Phase3Model):
    scope: Scope
    template_id: str = Field(min_length=3, max_length=64)
    template_revision: int = Field(ge=1)
    row_refs: list[dict[str, Any]] = Field(min_length=1, max_length=500)
    expected_outline_revision: int = Field(ge=1)
    operation_key: Id


class ReconciliationRequest(Phase3Model):
    scope: Scope
    word: dict[str, Any]
    excel: dict[str, Any]
    baseline_side: Literal["word", "excel"] = "word"
    template_id: str = Field(min_length=3, max_length=64)
    template_revision: int = Field(ge=1)
    operation_key: Id


class ReconciliationView(Phase3Model):
    scope: Scope
    report_id: str
    revision: int
    template_id: str
    template_revision: int
    baseline_side: str
    snapshot_sha256: str
    summary: dict[str, int]
    differences: list[dict[str, Any]]
    inputs: dict[str, Any]
    created_at: datetime


class RecognitionDecisionItem(Phase3Model):
    proposal_id: str = Field(min_length=3, max_length=80)
    expected_revision: int = Field(default=1, ge=1)
    action: Literal["accept", "reject", "link_only", "propose_revision"]
    target_req_id: str | None = Field(default=None, pattern=r"^REQ-\d{3,}$")
    expected_requirement_revision: int | None = Field(default=None, ge=1)
    reason: str = Field(default="", max_length=1000)


class RecognitionDecision(Phase3Model):
    scope: Scope
    run_id: str = Field(min_length=1, max_length=80)
    checkpoint_id: str = Field(min_length=1, max_length=80)
    expected_checkpoint_revision: int = Field(ge=1)
    expected_annotation_revision: int = Field(ge=1)
    expected_batch_revision: int = Field(ge=1)
    operation_key: Id
    decisions: list[RecognitionDecisionItem] = Field(min_length=1, max_length=100)
