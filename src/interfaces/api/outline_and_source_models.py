"""HTTP-only request bodies for §11 (scope comes from the path, never body)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SourceAnnotationBody(Strict):
    run_id: str
    checkpoint_id: str
    expected_checkpoint_revision: int = Field(ge=1)
    expected_annotation_revision: int = Field(ge=1)
    operation_key: str
    source_doc_id: str
    source_version: str = Field(
        description="已登记来源的业务版次标签，必须匹配 GET /sources 的 version_label（非整数 version）"
    )
    source_sha256: str
    unit_id: int = Field(ge=1)
    char_start: int = Field(ge=0)
    char_end: int = Field(gt=0)
    quote: str = Field(min_length=1, max_length=5000)
    tag_type: Literal["important_star", "format", "deviation_format", "normal"]
    note: str = Field(default="", max_length=2000)


class WithdrawAnnotationBody(Strict):
    run_id: str
    checkpoint_id: str
    expected_checkpoint_revision: int = Field(ge=1)
    expected_annotation_revision: int = Field(ge=1)
    expected_revision: int = Field(ge=1)
    operation_key: str
    reason: str = Field(default="", max_length=500)


class RecognitionBody(Strict):
    run_id: str
    checkpoint_id: str
    expected_checkpoint_revision: int = Field(ge=1)
    expected_annotation_revision: int = Field(ge=1)
    annotation_ids: list[str] = Field(min_length=1, max_length=100)
    operation_key: str


class OutlineCreateBody(Strict):
    expected_outline_revision: int = Field(ge=1)
    operation_key: str
    title: str = Field(min_length=1, max_length=200)
    parent_section_id: str | None = None
    sort_order: int = Field(ge=1)
    body_text: str = Field(default="", max_length=200000)
    writing_register: Literal["technical", "commercial"] = "technical"


class OutlineUpdateBody(Strict):
    expected_outline_revision: int = Field(ge=1)
    expected_revision: int = Field(ge=1)
    expected_body_revision: int | None = Field(default=None, ge=1)
    operation_key: str
    title: str | None = None
    active: bool | None = None
    body_text: str | None = Field(default=None, max_length=200000)
    ledger_bindings: list[str] | None = None
    cascade_subtree_deactivate: bool = False


class ReorderGroupBody(Strict):
    parent_section_id: str | None = None
    section_ids: list[str] = Field(max_length=1000)


class OutlineReorderBody(Strict):
    expected_outline_revision: int = Field(ge=1)
    operation_key: str
    ordered_groups: list[ReorderGroupBody] = Field(min_length=1, max_length=1000)


class RefCheckBody(Strict):
    expected_outline_revision: int = Field(ge=1)
    text: str = Field(min_length=1, max_length=200000)


class TemplateExtractBody(Strict):
    source_doc_id: str
    source_version: str = Field(
        description="已登记来源的业务版次标签，必须匹配 GET /sources 的 version_label（非整数 version）"
    )
    source_sha256: str
    unit_id: int = Field(ge=1)
    template_kind: Literal[
        "technical_deviation", "commercial_deviation", "fixed_commitment", "fixed_response"
    ]
    target_section_id: str | None = None
    expected_outline_revision: int | None = Field(default=None, ge=1)
    operation_key: str


class TemplateConfirmBody(Strict):
    expected_revision: int = Field(ge=1)
    operation_key: str
    cell_resolutions: list[dict[str, Any]] = Field(default_factory=list)


class DeviationPatchBody(Strict):
    expected_revision: int = Field(ge=1)
    expected_outline_revision: int = Field(ge=1)
    operation_key: str
    bidder_response_text: str | None = Field(default=None, max_length=20000)
    deviation_type: Literal["positive", "negative", "none"] | None = None
    claimed_compliance: Literal[
        "compliant", "partially_compliant", "non_compliant", "gap", "unverified"
    ] | None = None
    cited_evidence_ids: list[str] | None = None
    missing_evidence_items: list[str] | None = None


class DeviationReviewBody(Strict):
    expected_revision: int = Field(ge=1)
    expected_outline_revision: int = Field(ge=1)
    operation_key: str
    action: Literal["approve", "return", "dispose"]
    reason: str = Field(default="", max_length=2000)
    disposition_scope: list[str] = Field(default_factory=list)
    basis_anchor: dict[str, Any] | None = None


class AssistBody(Strict):
    template_id: str
    template_revision: int = Field(ge=1)
    row_refs: list[dict[str, Any]] = Field(min_length=1)
    expected_outline_revision: int = Field(ge=1)
    operation_key: str


class ReconciliationBody(Strict):
    word: dict[str, Any]
    excel: dict[str, Any]
    baseline_side: Literal["word", "excel"] = "word"
    template_id: str
    template_revision: int = Field(ge=1)
    operation_key: str


class RecognitionDecisionItemBody(Strict):
    proposal_id: str = Field(min_length=3, max_length=80)
    expected_revision: int = Field(default=1, ge=1)
    action: Literal["accept", "reject", "link_only", "propose_revision"]
    target_req_id: str | None = Field(default=None, pattern=r"^REQ-\d{3,}$")
    expected_requirement_revision: int | None = Field(default=None, ge=1)
    reason: str = Field(default="", max_length=1000)


class RecognitionDecisionBody(Strict):
    run_id: str
    checkpoint_id: str
    expected_checkpoint_revision: int = Field(ge=1)
    expected_annotation_revision: int = Field(ge=1)
    expected_batch_revision: int = Field(ge=1)
    operation_key: str
    decisions: list[RecognitionDecisionItemBody] = Field(min_length=1, max_length=100)
