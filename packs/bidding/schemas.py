"""Bidding pack strong-typed stage outputs."""

from __future__ import annotations

import unicodedata
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from core.storage.text import strip_invisible_and_ws

MaterialOwner = Literal["vendor", "bidder", "shared", "commercial_team"]
DeliverableKind = Literal[
    "brochure", "qualification_cert", "bom_config", "deviation_table",
    "manufacturer_auth", "vendor_service_commitment", "technical_proposal",
    "after_sales", "quotation_support",
]
MaterialOwnerConfirmationState = Literal["unassigned", "proposed", "confirmed", "stale_needs_recheck"]


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class VerificationStatus(StrEnum):
    AI_SUGGESTED = "ai_suggested"
    PENDING_VERIFICATION = "pending_verification"
    VERIFIED_BY_HUMAN = "verified_by_human"
    UNVERIFIED = "unverified"
    GAP = "gap"
    NON_COMPLIANT = "non_compliant"
    STALE_NEEDS_RECHECK = "stale_needs_recheck"
    NOT_APPLICABLE = "not_applicable"


class ComplianceStatus(StrEnum):
    COMPLIANT = "compliant"
    PARTIALLY_COMPLIANT = "partially_compliant"
    NON_COMPLIANT = "non_compliant"
    GAP = "gap"
    NEEDS_CLARIFICATION = "needs_clarification"
    UNVERIFIED = "unverified"
    NOT_APPLICABLE = "not_applicable"


class DocumentRole(StrEnum):
    OFFICIAL_RFP = "official_rfp"
    OFFICIAL_ADDENDUM = "official_addendum"
    BID_RESPONSE = "bid_response"
    EVIDENCE_MATERIAL = "evidence_material"
    BOM_CONFIG = "bom_config"
    EXTERNAL_REFERENCE = "external_reference"


class SourceAnchor(_StrictModel):
    source_doc_id: str = Field(..., min_length=3, pattern=r"^DOC-[A-Z0-9_-]+$")
    page_or_section: str = Field(..., min_length=1, max_length=120)
    source_quote: str = Field(..., min_length=6, max_length=500)
    anchor_kind: Literal["paragraph", "table_cell", "heading", "addendum_clause"] = "paragraph"
    doc_version: str | None = None
    char_start: int | None = Field(default=None, ge=0)
    char_end: int | None = Field(default=None, ge=0)

    @field_validator("source_quote")
    @classmethod
    def reject_blank_or_zero_width_quote(cls, v: str) -> str:
        if len(strip_invisible_and_ws(v)) < 6:
            raise ValueError("source_quote 清洗零宽字符与空白后不得少于 6 个有效字符")
        return v


class AuditTraceFields(_StrictModel):
    project_id: str = Field(..., min_length=2)
    lot_id: str = Field(..., min_length=1)
    operator: str = Field(default="local_user")
    approver: str | None = None
    approved_at: datetime | None = None


class DocumentQualityIssue(_StrictModel):
    issue_code: Literal["MISSING_PAGES", "SCANNED_IMAGE_ONLY", "CORRUPTED_TABLE", "UNREADABLE_TEXT", "SCOPE_AMBIGUOUS"]
    page_or_section: str
    detail: str
    blocking: bool


class IngestedDocumentRecord(_StrictModel):
    doc_id: str = Field(pattern=r"^DOC-[A-Z0-9_-]+$")
    project_id: str
    lot_id: str
    filename: str
    role: DocumentRole
    version: str
    effective_scope: str
    supersedes_doc_id: str | None = None
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    parse_status: Literal["parsed", "partial", "failed_needs_manual"]
    index_status: Literal["indexed", "skipped"]
    recall_verified: bool = False
    evidence_verified: bool = False
    quality_issues: list[DocumentQualityIssue] = Field(default_factory=list)


class IntakeManifestOutput(_StrictModel):
    documents: list[IngestedDocumentRecord]
    has_blocking_quality_issues: bool
    summary_for_cp1: str


class NumericConstraint(_StrictModel):
    metric_name: str
    operator: Literal[">=", "<=", "==", ">", "<", "range"]
    threshold_value: Decimal
    max_value: Decimal | None = None
    unit: str
    condition_note: str | None = None


class RequirementItem(_StrictModel):
    req_id: str = Field(pattern=r"^REQ-\d{3,}$")
    project_id: str
    lot_id: str
    categories: list[Literal[
        "qualification", "mandatory_star", "disqualifying", "scoring",
        "technical", "commercial", "format", "delivery",
    ]] = Field(..., min_length=1)
    mandatory: bool
    symbol_marker: str | None = None
    title: str = Field(..., min_length=2, max_length=120)
    responsible_party: str
    action: str
    target_object: str
    logic_operator: Literal["single", "all_of", "any_of"] = "single"
    numeric_constraints: list[NumericConstraint] = Field(default_factory=list)
    time_start_trigger: str | None = None
    duration_value: Decimal | None = None
    duration_unit: str | None = None
    required_evidence_type: str | None = None
    submission_phase: Literal["at_bid_submission", "post_award_delivery", "not_required"]
    anchor: SourceAnchor
    verification_status: VerificationStatus = VerificationStatus.AI_SUGGESTED
    material_owner: MaterialOwner | None = None
    deliverable_kind: DeliverableKind | None = None
    is_quote_stage_vendor_item: bool = False
    vendor_label: str | None = None

    @field_validator("vendor_label")
    @classmethod
    def normalize_vendor_label(cls, v: str | None) -> str | None:
        if v is None:
            return None
        normalized = unicodedata.normalize("NFC", v).strip()
        if not normalized:
            raise ValueError("vendor_label 去首尾空白后不得为空")
        if any(unicodedata.category(ch).startswith("C") for ch in normalized):
            raise ValueError("vendor_label 禁止包含控制字符")
        if len(normalized) > 80:
            raise ValueError("vendor_label 不得超过 80 个 Unicode 字符")
        return normalized

    @model_validator(mode="after")
    def enforce_material_owner_boundaries(self) -> "RequirementItem":
        if self.deliverable_kind in {"manufacturer_auth", "vendor_service_commitment"} and self.material_owner not in {None, "vendor", "shared"}:
            raise ValueError("原厂授权函/售后承诺函的 material_owner 必须为 vendor 或 shared")
        if self.is_quote_stage_vendor_item is True and self.material_owner not in {None, "vendor", "shared"}:
            raise ValueError("报价阶段原厂配合项的 material_owner 必须为 vendor 或 shared")
        return self

    @field_validator("verification_status")
    @classmethod
    def forbid_ai_self_approval(cls, v: VerificationStatus) -> VerificationStatus:
        if v == VerificationStatus.VERIFIED_BY_HUMAN:
            raise ValueError("AI 抽取结果禁止自标 verified_by_human（FR-025）")
        return v


class AddendumImpactProposal(_StrictModel):
    addendum_doc_id: str = Field(pattern=r"^DOC-[A-Z0-9_-]+$")
    target_req_ids: list[str] = Field(..., min_length=1)
    changed_field: str
    old_condition_summary: str
    new_condition_summary: str
    anchor: SourceAnchor
    human_confirmed_effective: Literal[False] = False


class ClarificationItem(_StrictModel):
    clarification_id: str = Field(pattern=r"^CLR-\d{3,}$")
    related_req_ids: list[str]
    conflict_or_ambiguity: str
    anchors: list[SourceAnchor] = Field(..., min_length=1)


class ClauseExtractionOutput(_StrictModel):
    requirements: list[RequirementItem]
    addendum_impacts: list[AddendumImpactProposal] = Field(default_factory=list)
    clarifications: list[ClarificationItem] = Field(default_factory=list)
    reconciliation_counts: dict[str, int] = Field(default_factory=dict)
    prompt_injection_alerts: list[str] = Field(default_factory=list)


class OfferedMetric(_StrictModel):
    metric_name: str
    offered_value: Decimal
    unit: str
    source_anchor: SourceAnchor | None = None


class ConfigItem(_StrictModel):
    config_id: str = Field(pattern=r"^CFG-\d{3,}$")
    project_id: str
    lot_id: str
    item_name: str
    category: Literal["main_hardware", "accessory", "software_license", "service", "redundancy"]
    model_spec: str
    quantity: int = Field(..., ge=0)
    unit: str
    unit_price: Decimal | None = Field(default=None, ge=0)
    line_total: Decimal | None = Field(default=None, ge=0)
    offered_metrics: list[OfferedMetric] = Field(default_factory=list)
    required_dependencies: list[str] = Field(default_factory=list)
    included_in_bom: bool = True
    service_start_trigger: str | None = None
    service_duration_months: int | None = Field(default=None, ge=0)


class EvidenceItem(_StrictModel):
    evidence_id: str = Field(pattern=r"^EVID-\d{3,}$")
    project_id: str
    lot_id: str
    source_doc_id: str = Field(pattern=r"^DOC-[A-Z0-9_-]+$")
    evidence_type: Literal["official_spec", "test_report", "manufacturer_auth", "service_commitment", "enterprise_cert", "bom_extract"]
    covered_entity: str
    covered_models: list[str] = Field(default_factory=list)
    valid_from: date | None = None
    valid_until: date | None = None
    page_count_expected: int | None = Field(default=None, ge=1)
    page_count_actual: int | None = Field(default=None, ge=0)
    missing_pages: list[int] = Field(default_factory=list)
    integrity_status: Literal["complete", "missing_pages", "expired", "out_of_scope", "scanned_unverified"]
    anchor: SourceAnchor


class RequirementEvidenceLink(_StrictModel):
    link_id: str = Field(pattern=r"^LNK-\d{3,}$")
    req_id: str = Field(pattern=r"^REQ-\d{3,}$")
    config_ids: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    support_scope_note: str = Field(..., min_length=4)
    readiness_status: Literal["supported_pending_bom", "configured_missing_evidence", "ai_suggested_compliant", "explicit_non_compliant", "gap", "not_applicable"]
    missing_dependencies: list[str] = Field(default_factory=list)
    gap_reason: str | None = None
    verification_status: VerificationStatus = VerificationStatus.AI_SUGGESTED


class SelectionEvidenceOutput(_StrictModel):
    configs: list[ConfigItem]
    evidences: list[EvidenceItem]
    links: list[RequirementEvidenceLink]
    prompt_injection_alerts: list[str] = Field(default_factory=list)


class DraftSectionItem(_StrictModel):
    draft_id: str = Field(pattern=r"^DRF-\d{3,}$")
    project_id: str
    lot_id: str
    req_id: str = Field(pattern=r"^REQ-\d{3,}$")
    section_path: str
    draft_kind: Literal["clause_by_clause_response", "technical_narrative", "deviation_entry", "attachment_index"]
    response_text: str = Field(..., min_length=4)
    cited_evidence_ids: list[str] = Field(default_factory=list)
    cited_config_ids: list[str] = Field(default_factory=list)
    claimed_compliance: ComplianceStatus
    internal_review_notes: list[str] = Field(default_factory=list)
    verification_status: VerificationStatus = VerificationStatus.AI_SUGGESTED

    @field_validator("verification_status")
    @classmethod
    def forbid_ai_self_approval(cls, v: VerificationStatus) -> VerificationStatus:
        if v == VerificationStatus.VERIFIED_BY_HUMAN:
            raise ValueError("AI 起草产物禁止自标 verified_by_human")
        return v


class DraftingOutput(_StrictModel):
    draft_items: list[DraftSectionItem]
    short_circuited_req_ids: list[str] = Field(default_factory=list)
    prompt_injection_alerts: list[str] = Field(default_factory=list)


class ReviewFinding(_StrictModel):
    finding_id: str = Field(pattern=r"^REV-\d{3,}$")
    severity: Literal["blocker", "human_decision_required", "improvement"]
    source_layer: Literal["deterministic_rule", "ai_independent_review"]
    rule_code: str
    related_ids: list[str] = Field(..., min_length=1)
    basis_anchor: SourceAnchor | None = None
    issue_summary: str
    impact: str
    suggested_remediation: str
    owner_role: str = "bid_owner"
    resolution_status: Literal["open", "remediated_pending_recheck", "closed_verified"] = "open"


class FinalReviewOutput(_StrictModel):
    reviewed_baseline_version: str
    checked_scope: list[str]
    unchecked_manual_scope: list[str] = Field(
        default_factory=lambda: [
            "纸质或电子签章真伪验证（N05）",
            "Word/PDF 最终渲染排版视觉核对（N05）",
            "正式报价策略与法律条款效力拍板（N01/NFR-007）",
        ]
    )
    findings: list[ReviewFinding]
    blocker_count: int = Field(..., ge=0)
    can_enter_human_release: bool
    residual_risks: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def forbid_release_with_blockers(self) -> "FinalReviewOutput":
        if self.blocker_count > 0 and self.can_enter_human_release:
            raise ValueError("blocker_count > 0 时不得允许进入人工放行")
        return self


class CheckpointDecision(_StrictModel):
    checkpoint_id: Literal["CP1", "CP2", "CP3", "CP4", "CP5"]
    action: Literal["approve", "reject", "return_to_stage"]
    operator: str = Field(..., min_length=1)
    approver: str = Field(..., min_length=1)
    approved_at: datetime
    comment: str = Field(default="")
    return_target_stage: int | None = Field(default=None, ge=1, le=5)
    confirmed_addendum_ids: list[str] = Field(default_factory=list)
    accepted_risk_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_decision_fields(self) -> "CheckpointDecision":
        if self.action in {"reject", "return_to_stage"} and len(strip_invisible_and_ws(self.comment)) < 2:
            raise ValueError("退回或拒绝检查点时必须填写明确原因 comment（FR-007）")
        if self.action == "return_to_stage" and self.return_target_stage is None:
            raise ValueError("action='return_to_stage' 时必须指定 return_target_stage")
        return self


_D18_SCHEMA_EXPORTS: frozenset[str] = frozenset({
    "AnnotatedRequirementPatch", "AnnotationIncrementalInput", "AnnotationIncrementalOutput",
    "AnnotationTagType", "AnnotationUnitContext", "ConfirmedAddendumDirective", "D18Snapshot",
    "DeviationConfigProjection", "DeviationEvidenceCitation", "DeviationEvidenceWhitelistEntry",
    "DeviationRowDraft", "DeviationRowInput", "DeviationTableAssistInput", "DeviationTableAssistOutput",
    "EditableWritingRegister", "ExistingRequirementSummary", "FormatSpecPatch", "MissingEvidenceItem",
    "OcrPageSliceMeta", "ParagraphAssistAction", "ParagraphAssistInput", "ParagraphAssistMode",
    "ParagraphAssistOutput", "ParagraphGroundingStatus", "ParagraphMarkContext", "ParagraphRevisionItem",
    "ParagraphSelectionItem", "ParagraphTargetKind", "RequirementConflictProposal", "TableColumnSpec",
    "TableTemplatePatch", "UncertainCellNotice", "UnresolvableAnnotationNotice", "UserSourceAnnotation",
    "WritingRegister",
})



_V11_EXPORTS = {
    "RequirementLevel", "PartyRole", "V11SourceAnchor", "V11RequirementItem", "ScaledRect",
    "IntakeSanitizationNotice", "AddendumDiffItem", "VendorFileVerifyResult",
    "VendorRejectionListOutput", "DeviationImportDiffItem", "SelectionRewriteInput",
    "SelectionRewriteOutput", "BidReviewReportOutput", "BidReviewRunConfig", "CopilotToolMeta",
    "VendorBatchVerifyInput", "VendorBatchVerifyOutput", "AddendumDiffOutput",
}


def __getattr__(name: str):
    if name in _V11_EXPORTS:
        from packs.bidding import v11_schemas

        return getattr(v11_schemas, name)
    if name in _D18_SCHEMA_EXPORTS:
        from packs.bidding import d18_schemas

        return getattr(d18_schemas, name)
    raise AttributeError(name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | _V11_EXPORTS | _D18_SCHEMA_EXPORTS)
