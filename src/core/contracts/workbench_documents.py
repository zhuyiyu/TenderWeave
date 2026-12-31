"""V1.1 tender, vendor, deviation, editor and review contracts."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, cast

from pydantic import AliasChoices, ConfigDict, Field, field_validator, model_validator

from core.contracts.workbench import (
    Anchor,
    AssemblyRef,
    ChapterClassification,
    Confirmation,
    Preview,
    Requirement,
    RequirementDomain,
    Risk,
    SourceRef,
    WorkbenchModel,
)
from core.models import Id

VendorKind = Literal[
    "brochure",
    "parameter_table",
    "test_report",
    "qualification_cert",
    "manufacturer_auth",
    "vendor_service_commitment",
    "bom_config",
    "deviation_table",
    "other",
]
VENDOR_KIND_VALUES: tuple[str, ...] = (
    "brochure",
    "parameter_table",
    "test_report",
    "qualification_cert",
    "manufacturer_auth",
    "vendor_service_commitment",
    "bom_config",
    "deviation_table",
    "other",
)
VENDOR_KIND_ALIAS_MAP: dict[str, str] = {
    "service_commitment": "vendor_service_commitment",
    "case_study": "other",
    "staff_cert": "other",
    "solution_doc": "other",
    "commercial_quote": "other",
    "qualification": "qualification_cert",
    "authorization": "manufacturer_auth",
    "bom": "bom_config",
    "vendor_deviation": "deviation_table",
}


def normalize_vendor_kind(value: str | None, *, allow_none: bool = True) -> VendorKind | None:
    if value is None:
        return None if allow_none else "other"
    text = str(value).strip().lower()
    if text in {"", "none"}:
        return None if allow_none else "other"
    if text in VENDOR_KIND_VALUES:
        return cast(VendorKind, text)
    mapped = VENDOR_KIND_ALIAS_MAP.get(text)
    if mapped is not None:
        return cast(VendorKind, mapped)
    return "other"


VendorState = Literal["received", "verifying", "risk", "qualified", "returned", "superseded", "failed"]
DeviationVerdict = Literal["unfilled", "no_deviation", "positive", "negative", "needs_review"]
Instruction = Literal["fit_scoring", "concise", "de_fluff", "expand_details", "add_detail", "verify_basis", "custom"]


class LevelCount(WorkbenchModel):
    level: Literal["star_disqualify", "triangle_key", "scoring", "normal"]
    count: int = Field(ge=0)


TimelineField = Literal[
    "clarification_deadline", "bid_deadline", "submission_mode", "presentation_required", "bid_validity_days"
]


class TimelineQuote(WorkbenchModel):
    field: TimelineField
    source_ref: SourceRef
    quote: str
    anchor_locator: dict[str, Any] | None = None


class TimelineConflict(WorkbenchModel):
    field: TimelineField
    quotes: list[TimelineQuote] = Field(min_length=2)
    status: Literal["open", "acknowledged"] = "open"


class Timeline(WorkbenchModel):
    clarification_deadline: datetime | None = None
    bid_deadline: datetime | None = None
    submission_mode: str | None = Field(default=None, min_length=1, max_length=500)
    presentation_required: bool | None = None
    bid_validity_days: int | None = Field(default=None, ge=1)
    source_quotes: list[TimelineQuote] = Field(default_factory=list)
    conflicts: list[TimelineConflict] = Field(default_factory=list)
    manual_fields: list[TimelineField] = Field(default_factory=list)


class TimelineFieldsPatch(WorkbenchModel):
    clarification_deadline: datetime | None = None
    bid_deadline: datetime | None = None
    submission_mode: str | None = Field(default=None, min_length=1, max_length=500)
    presentation_required: bool | None = None
    bid_validity_days: int | None = Field(default=None, ge=1)


class TimelinePatchBody(WorkbenchModel):
    expected_baseline_revision: int = Field(ge=0)
    operation_key: Id
    changes: TimelineFieldsPatch
    clear_overrides: list[TimelineField] = Field(default_factory=list, max_length=5)


class TenderSource(WorkbenchModel):
    source_ref: SourceRef
    kind: Literal["procurement", "addendum"]
    display_name: str
    preview: Preview | None = None
    sanitization_notice: dict[str, Any] | None = None


class TenderChapter(WorkbenchModel):
    chapter_id: Id
    parent_id: Id | None = None
    chapter_path: str
    source_ref: SourceRef
    classification: ChapterClassification
    revision: int = Field(ge=1)
    template_anchors: list[dict[str, Any]] = Field(default_factory=list)
    extraction_state: Literal["extracted", "skipped", "needs_review"] = "extracted"


class TenderView(WorkbenchModel):
    # Domain view carries additive summary fields; the HTTP boundary explicitly
    # projects the legacy response shape (see interfaces.api.workbench_models).
    model_config = ConfigDict(extra="ignore", json_schema_extra={"additionalProperties": False})

    baseline_revision: int = Field(ge=0)
    groups: list[LevelCount] = Field(min_length=4, max_length=4)
    items: list[Requirement]
    sources: list[TenderSource]
    next_cursor: Id | None = None
    timeline: Timeline = Field(default_factory=Timeline)
    generation_mode: Literal["ai", "rule_only", "legacy"] | None = None
    domain_counts: dict[str, int] = Field(default_factory=dict)
    chapter_map: list[TenderChapter] = Field(default_factory=list)
    anomalies: list[dict[str, Any]] = Field(default_factory=list)


class TenderChapterChange(WorkbenchModel):
    source_doc_id: Id
    source_version: int = Field(ge=1)
    chapter_id: Id
    expected_revision: int = Field(ge=1)
    classification: ChapterClassification


class TenderChapterPatchBody(WorkbenchModel):
    expected_baseline_revision: int = Field(ge=0)
    operation_key: Id
    changes: list[TenderChapterChange] = Field(min_length=1, max_length=256)


class TenderRequirementPatchBody(WorkbenchModel):
    expected_baseline_revision: int = Field(ge=0)
    expected_revision: int = Field(ge=1)
    operation_key: Id
    requirement_domain: RequirementDomain


class TenderPatchView(WorkbenchModel):
    model_config = ConfigDict(extra="ignore", json_schema_extra={"additionalProperties": False})

    baseline_revision: int = Field(ge=0)
    deviation_revision: int = Field(ge=0)
    updated_requirements: int = Field(ge=0)
    updated_deviation_rows: int = Field(ge=0)


class AddendumChange(WorkbenchModel):
    change_id: Id
    change: Literal["added", "modified", "withdrawn", "clarified"]
    req_id: Id | None = None
    old_revision: int | None = Field(default=None, ge=1)
    new_quote: str | None = None
    anchors: list[Anchor] = Field(default_factory=list)
    match: Literal["unique", "ambiguous", "unmatched"]
    change_type: Literal["add", "modify", "revoke", "clarify", "conflict"] | None = None
    target_section_path: str | None = None
    original_quote: str | None = None
    addendum_quote: str | None = None
    impact_summary: str | None = None
    affected_surfaces: list[Any] = Field(default_factory=list, max_length=20)
    candidates: list[dict[str, Any]] = Field(default_factory=list)
    original_locators: list[dict[str, Any]] = Field(default_factory=list)
    addendum_locators: list[dict[str, Any]] = Field(default_factory=list)
    affected: list[dict[str, Any]] = Field(default_factory=list)
    state: Literal["candidate", "effective", "stale", "acknowledged"] = "candidate"


class AddendumView(WorkbenchModel):
    addendum_id: Id
    source_ref: SourceRef
    revision: int = Field(ge=1)
    baseline_revision: int = Field(ge=0)
    state: Literal["candidate", "effective", "stale"]
    changes: list[AddendumChange]
    timeline: dict[str, Any] | None = None
    timeline_candidates: Timeline = Field(default_factory=Timeline)
    pending_timeline_fields: list[TimelineField] = Field(default_factory=list)
    generation_mode: Literal["ai", "rule_only", "legacy"] | None = None


class AddendumTarget(WorkbenchModel):
    change_id: Id
    req_id: Id | None = None
    expected_requirement_revision: int | None = Field(default=None, ge=1)
    action: Literal["apply", "acknowledge"] = "apply"


class AddendumApplyBody(WorkbenchModel):
    expected_revision: int = Field(ge=1)
    expected_baseline_revision: int = Field(ge=0)
    targets: list[AddendumTarget] = Field(default_factory=list, max_length=200)
    timeline_fields: list[TimelineField] = Field(default_factory=list, max_length=5)
    operation_key: Id


class ImpactRef(WorkbenchModel):
    module: Literal["vendors", "deviation", "editor"]
    entity_id: Id
    revision: int = Field(ge=1)
    href: str
    state: Literal["needs_sync", "synced"]


class AddendumApplyView(WorkbenchModel):
    baseline_revision: int = Field(ge=0)
    affected: list[ImpactRef]
    addendum_revision: int = Field(default=1, ge=1)
    state: Literal["candidate", "effective", "stale", "acknowledged"] = "candidate"


VendorDocKind = Literal[
    "brochure",
    "test_report",
    "qualification",
    "authorization",
    "service_commitment",
    "bom",
    "vendor_deviation",
    "scoring_response",
    "case_contract",
    "other",
]
VendorVerdict = Literal["qualified", "conditional", "reject_rework"]
CoverageState = Literal["full", "partial", "missing"]


class VendorVerifyMapping(WorkbenchModel):
    requirement_id: Id = Field(validation_alias=AliasChoices("requirement_id", "req_id"))
    page_refs: list[int] = Field(default_factory=list)
    coverage: CoverageState


class VendorBomFinding(WorkbenchModel):
    parameter: str
    brochure_claim: str
    bom_actual: str
    severity: Literal["high", "medium"]


class VendorAuthCheck(WorkbenchModel):
    addressee_ok: bool | None = None
    project_ref_ok: bool | None = None
    validity_ok: bool | None = None
    seal_ok: bool | None = None
    authorized_party_ok: bool | None = None
    seal_and_date_ok: bool | None = None


class VendorIssue(WorkbenchModel):
    issue_type: str
    page_ref: int | None = Field(default=None, ge=1)
    detail: str


class VendorVerifyResult(WorkbenchModel):
    doc_kind: VendorDocKind
    verdict: VendorVerdict
    mapped_requirements: list[VendorVerifyMapping] = Field(default_factory=list)
    bom_mismatch_findings: list[VendorBomFinding] = Field(default_factory=list)
    auth_check: VendorAuthCheck = Field(default_factory=VendorAuthCheck)
    commitment_substitute_blocked: bool = False
    issues: list[VendorIssue] = Field(default_factory=list)
    rejection_message: str = ""
    verified_facts: list[dict[str, Any]] = Field(default_factory=list)


class VerifiedMapping(WorkbenchModel):
    requirement: RequirementRef
    page_refs: list[int] = Field(default_factory=list)
    anchors: list[Anchor] = Field(default_factory=list)
    coverage: CoverageState


class VisualObservation(WorkbenchModel):
    """Visible facts read from real page images by the consent-authorized vision model.

    The model may return one observation item per checked field/page.  The
    envelope form keeps the same fields for callers that aggregate a page in
    a single object; both shapes are accepted and validated.
    """

    model_config = ConfigDict(extra="allow")

    field: (
        Literal[
            "seal", "signature", "date", "addressee", "project_ref", "authority", "validity", "cnas", "cma", "test_page"
        ]
        | None
    ) = None
    state: Literal["observed", "absent", "uncertain"] = "uncertain"
    visible_text: str = ""
    bbox: Any = None
    page: int | None = Field(default=None, ge=1)
    page_ref: int | None = Field(default=None, ge=1)
    page_no: int | None = Field(default=None, ge=1)
    page_refs: list[int] = Field(default_factory=list)
    observations: list[dict[str, Any]] = Field(default_factory=list)
    pages: list[dict[str, Any]] = Field(default_factory=list)
    facts: list[dict[str, Any]] = Field(default_factory=list)
    verified_facts: list[dict[str, Any]] = Field(default_factory=list)
    uncertain: list[str] = Field(default_factory=list)
    confidence: float | None = None


class VendorVerification(WorkbenchModel):
    mode: Literal["llm", "rules"]
    result: VendorVerifyResult | None = None
    baseline_revision: int = Field(default=0, ge=0)
    assignment_revision: int = Field(default=0, ge=0)
    invocation_log_ids: list[Id] = Field(default_factory=list)
    coverage_refs: list[VerifiedMapping] = Field(default_factory=list)
    visual: dict[str, Any] | None = None
    verified_facts: list[dict[str, Any]] = Field(default_factory=list)


class VendorFile(WorkbenchModel):
    file_id: Id
    batch_id: Id
    revision: int = Field(ge=1)
    display_name: str
    source_ref: SourceRef | None = None
    material_kind: VendorKind

    @field_validator("material_kind", mode="before")
    @classmethod
    def _normalize_material_kind(cls, value: object) -> object:
        return normalize_vendor_kind(None if value is None else str(value), allow_none=False)

    requirement_ids: list[Id] = Field(default_factory=list)
    state: VendorState
    risks: list[Risk] = Field(default_factory=list)
    risk_summary: str | None = None
    return_reason: str | None = None
    replaces_file_id: Id | None = None
    preview: Preview | None = None
    preview_id: Id | None = None
    preview_error: dict[str, Any] | None = None
    verification: VendorVerification | None = None
    error: dict[str, Any] | None = None
    needs_manual_visual_review: bool = False
    verified_facts: list[dict[str, Any]] = Field(default_factory=list)
    visual: dict[str, Any] | None = None


class VendorBatch(WorkbenchModel):
    batch_id: Id
    vendor_id: Id
    revision: int = Field(ge=1)
    received_at: datetime
    operator: str
    state: Literal["received", "verifying", "completed", "partial_failed", "failed"]
    files: list[VendorFile] = Field(default_factory=list)


class VendorCard(WorkbenchModel):
    vendor_id: Id
    name: str
    revision: int = Field(default=1, ge=1)
    expected_count: int = Field(default=0, ge=0)
    assigned_count: int = Field(default=0, ge=0)
    received_count: int = Field(default=0, ge=0)
    qualified_count: int = Field(default=0, ge=0)
    missing_count: int = Field(default=0, ge=0)
    verifying_count: int = Field(default=0, ge=0)
    returned_count: int = Field(default=0, ge=0)
    risk_count: int = Field(default=0, ge=0)


class Assignment(WorkbenchModel):
    req_id: Id
    requirement_revision: int = Field(ge=1)
    owner: Literal["vendor", "bidder", "shared", "commercial_team"]
    vendor_id: Id | None = None
    material_kind: VendorKind | None = None

    @field_validator("material_kind", mode="before")
    @classmethod
    def _normalize_material_kind(cls, value: object) -> object:
        return normalize_vendor_kind(None if value is None else str(value), allow_none=True)

    material_responsibility: Literal["vendor_sealed", "bidder_with_vendor_material"] | None = None
    state: Literal["proposed", "confirmed", "needs_sync"]
    assignment_origin: Literal["legacy", "group", "manual"] = "legacy"
    product_group: str | None = None
    vendor_scope: Literal["product", "common_vendor"] | None = None
    association: Literal["primary", "auto_common", "manual_common"] | None = None
    clause_label: str | None = None
    title: str | None = None


class AssignmentInput(WorkbenchModel):
    req_id: Id
    requirement_revision: int = Field(default=0, ge=0)
    owner: Literal["vendor", "bidder", "shared", "commercial_team"]
    vendor_id: Id | None = None
    material_kind: VendorKind | None = None

    @field_validator("material_kind", mode="before")
    @classmethod
    def _normalize_material_kind(cls, value: object) -> object:
        return normalize_vendor_kind(None if value is None else str(value), allow_none=True)

    material_responsibility: Literal["vendor_sealed", "bidder_with_vendor_material"] | None = None


class AssignmentGroup(WorkbenchModel):
    dimension: Literal["category", "subsystem", "product"]
    dimension_key: str
    label: str
    requirement_count: int = Field(ge=0)
    technical_count: int = Field(default=0, ge=0)
    assigned_vendor_id: Id | None = None
    include_common_vendor: bool = True


class VendorView(WorkbenchModel):
    baseline_revision: int = Field(ge=0)
    assignment_revision: int = Field(ge=0)
    intake_revision: int = Field(ge=0)
    vendors: list[VendorCard]
    assignments: list[Assignment]
    batches: list[VendorBatch]
    assignment_groups: list[AssignmentGroup] = Field(default_factory=list)
    common_vendor_requirement_count: int = Field(default=0, ge=0)
    next_cursor: Id | None = None


class AssignmentConfirmBody(WorkbenchModel):
    expected_baseline_revision: int = Field(ge=0)
    expected_assignment_revision: int = Field(ge=0)
    selection: Literal["all_proposed", "explicit"]
    items: list[AssignmentInput] | None = Field(default=None, max_length=200)
    operation_key: Id

    @model_validator(mode="after")
    def selection_shape(self) -> AssignmentConfirmBody:
        if self.selection == "all_proposed" and self.items is not None:
            raise ValueError("all_proposed 不可携带 items")
        if self.selection == "explicit" and not self.items:
            raise ValueError("explicit 必须提供非空 items")
        return self


class AssignmentConfirmView(WorkbenchModel):
    assignment_revision: int = Field(ge=0)
    confirmed_count: int = Field(ge=0)


class AssignmentBulkBody(WorkbenchModel):
    expected_baseline_revision: int = Field(ge=0)
    expected_assignment_revision: int = Field(ge=0)
    dimension: Literal["category", "subsystem", "product"]
    dimension_key: str
    vendor_id: Id | None = None
    material_responsibility: Literal["vendor_sealed", "bidder_with_vendor_material"] | None = None
    include_common_vendor: bool = True
    replace_existing: bool = False
    operation_key: Id


class VendorPatchBody(WorkbenchModel):
    name: str = Field(min_length=1, max_length=120)
    expected_revision: int = Field(ge=1)
    operation_key: Id


class VendorCreatedView(WorkbenchModel):
    vendor_id: Id
    name: str
    revision: int = Field(ge=1)


class DispositionBody(WorkbenchModel):
    action: Literal["return", "qualify"]
    expected_revision: int = Field(ge=1)
    reason: str | None = Field(default=None, max_length=2000)
    operation_key: Id
    confirmation: Confirmation | None = None


class ReturnItem(WorkbenchModel):
    file_id: Id
    file_revision: int = Field(ge=1)
    requirement_ids: list[Id]
    summary: str
    requested_fix: str
    copy_text: str
    anchors: list[Anchor] = Field(default_factory=list)


class ReturnPage(WorkbenchModel):
    intake_revision: int = Field(ge=0)
    items: list[ReturnItem]
    next_cursor: Id | None = None


class RequirementRef(WorkbenchModel):
    req_id: Id
    revision: int = Field(ge=1)


DeviationFlag = Literal["none", "positive", "negative", "pending_evidence"]
Readiness = Literal["red_pending", "black_ready", "needs_vendor_confirm"]


class DeviationRow(WorkbenchModel):
    row_id: Id
    revision: int = Field(ge=1)
    requirement: Requirement | None = None
    response_text: str
    verdict: DeviationVerdict
    evidence_ids: list[Id] = Field(default_factory=list)
    vendor_anchors: list[Anchor] = Field(default_factory=list)
    needs_sync: bool = False
    display_order: int = Field(default=1, ge=1)
    display_no: int | None = Field(default=None, ge=1)
    section_path: str = ""
    requirement_text: str = ""
    concise_item_name: str = ""
    original_marker: str | None = None
    owner: Literal["vendor", "bidder", "business"] = "bidder"
    importance_level: Literal["star_disqualify", "triangle_key", "scoring", "normal"] = "normal"
    deviation_flag: DeviationFlag | None = None
    deviation_note: str = ""
    readiness_color: Readiness = "red_pending"
    red_reason: str | None = None
    deleted_at: datetime | None = None
    deleted_batch_id: Id | None = None
    requirement_refs: list[RequirementRef] = Field(default_factory=list)
    deviation_revision: int | None = None
    domain: RequirementDomain = "technical"
    mergeable_undo: bool = False
    bid_section_ref: str | None = None
    draft_issue: dict[str, Any] | None = None
    rich_spans: list[dict[str, Any]] = Field(default_factory=list)
    product_group: str = ""
    human_locked: bool = False


class DeviationCounts(WorkbenchModel):
    all: int = 0
    important: int = 0
    star_disqualify: int = 0
    triangle_key: int = 0
    scoring: int = 0
    normal: int = 0
    red_pending: int = 0
    black_ready: int = 0
    matched: int = 0
    needs_sync: int = 0


class DeviationPage(WorkbenchModel):
    baseline_revision: int = Field(ge=0)
    revision: int = Field(ge=0)
    groups: list[LevelCount] = Field(min_length=4, max_length=4)
    items: list[DeviationRow]
    next_cursor: str | None = Field(default=None, max_length=2048)
    counts: DeviationCounts = Field(default_factory=DeviationCounts)
    needs_sync: int = 0
    domain: Literal["technical", "commercial", "all"] = "technical"
    domain_counts: dict[str, int] = Field(default_factory=dict)


class DeviationReadinessRow(WorkbenchModel):
    row_id: Id
    expected_revision: int = Field(ge=1)


class DeviationReadinessBody(WorkbenchModel):
    domain: RequirementDomain = "technical"
    expected_deviation_revision: int = Field(ge=0)
    rows: list[DeviationReadinessRow] = Field(min_length=1, max_length=200)
    readiness_color: Literal["red_pending", "black_ready"]
    readiness_reason: str = Field(min_length=1, max_length=2000)
    operation_key: Id


class DeviationUnmergeBody(WorkbenchModel):
    domain: RequirementDomain = "technical"
    row_id: Id
    expected_revision: int = Field(ge=1)
    expected_deviation_revision: int = Field(ge=0)
    operation_key: Id


class DeviationUnmergeView(WorkbenchModel):
    deviation_revision: int = Field(ge=0)
    restored_row_ids: list[Id] = Field(default_factory=list)


class DeviationTarget(WorkbenchModel):
    row_id: Id
    revision: int = Field(ge=1)
    display_no: int | None = Field(default=None, ge=1)
    section_path: str = ""
    title: str = ""


class DeviationTargetPage(WorkbenchModel):
    items: list[DeviationTarget]
    next_cursor: str | None = None


class DeviationPatchBody(WorkbenchModel):
    expected_revision: int = Field(ge=1)
    human_locked: bool | None = None
    expected_deviation_revision: int | None = Field(default=None, ge=0)
    response_text: str | None = Field(default=None, max_length=30000)
    verdict: DeviationVerdict | None = None
    evidence_ids: list[Id] | None = Field(default=None, max_length=200)
    section_path: str | None = Field(default=None, max_length=500)
    requirement_text: str | None = Field(default=None, max_length=30000)
    deviation_note: str | None = Field(default=None, max_length=30000)
    deviation_flag: DeviationFlag | None = None
    readiness_color: Readiness | None = None
    importance_level: Literal["star_disqualify", "triangle_key", "scoring", "normal"] | None = None
    domain: Literal["technical", "commercial"] | None = None
    bid_section_ref: str | None = Field(default=None, max_length=500)
    operation_key: Id


class DeviationDiff(WorkbenchModel):
    diff_id: Id
    row_id: Id | None = None
    expected_row_revision: int | None = Field(default=None, ge=1)
    current_text: str | None = None
    proposed_text: str
    match: Literal["unique", "ambiguous", "unmatched"]
    suggested_verdict: DeviationVerdict
    risks: list[Risk] = Field(default_factory=list)
    source_anchor: Anchor | None = None
    vendor_row_index: int | None = Field(default=None, ge=1)
    vendor_row_locator: dict[str, Any] | None = None
    matched_requirement_id: Id | None = None
    match_status: Literal["exact_match", "partial", "negative_deviation", "shrinkage", "unmatched"] | None = None
    risk_summary: str = ""
    shrinkage_details: list[str] = Field(default_factory=list)
    suggested_response: str | None = None
    candidate_rows: list[dict[str, Any]] = Field(default_factory=list)


class DeviationImportView(WorkbenchModel):
    import_id: Id
    revision: int = Field(ge=1)
    base_deviation_revision: int = Field(ge=0)
    items: list[DeviationDiff]
    next_cursor: Id | None = None
    baseline_revision: int = Field(default=0, ge=0)
    source_ref: SourceRef | None = None
    status: Literal["ready", "applied", "queued", "running", "failed"] = "ready"
    domain: RequirementDomain = "technical"
    undecided_count: int = Field(default=0, ge=0)
    auto_eligible_count: int = Field(default=0, ge=0)


class DeviationDecision(WorkbenchModel):
    diff_id: Id
    action: Literal["accept", "keep"]
    row_id: Id | None = None
    expected_row_revision: int = Field(default=0, ge=0)


class DeviationApplyBody(WorkbenchModel):
    expected_revision: int = Field(ge=1)
    expected_deviation_revision: int | None = Field(default=None, ge=0)
    decisions: list[DeviationDecision] | None = Field(default=None, max_length=200)
    mode: Literal["decisions", "all_safe"] | None = None
    operation_key: Id
    confirmation: Confirmation | None = None

    @model_validator(mode="after")
    def apply_shape(self) -> DeviationApplyBody:
        if self.mode == "all_safe":
            if self.decisions:
                raise ValueError("all_safe 与 decisions 互斥")
        elif not self.decisions:
            raise ValueError("必须提供 decisions")
        return self


class DeviationApplyView(WorkbenchModel):
    revision: int = Field(ge=1)
    changed: list[DeviationRow]
    kept_diff_ids: list[Id]
    import_revision: int = Field(default=1, ge=1)
    applied_count: int = Field(default=0, ge=0)
    remaining_count: int = Field(default=0, ge=0)


class DocumentModule(WorkbenchModel):
    module_id: Id
    revision: int = Field(ge=1)
    kind: Literal["chapter", "deviation", "vendor_brochure", "qualification_attachment"]
    title: str
    parent_module_id: Id | None = None
    ordinal: int = Field(ge=0)
    state: Literal["pending", "editing", "ready", "needs_sync"]
    source_refs: list[SourceRef] = Field(default_factory=list)
    href: str
    outline_meta: dict[str, Any] | None = None


class ModulePage(WorkbenchModel):
    revision: int = Field(ge=0)
    outline_revision: int = Field(default=0, ge=0)
    items: list[DocumentModule]


class ModuleRef(WorkbenchModel):
    module_id: Id
    revision: int = Field(ge=1)
    editor_document_revision: int | None = Field(default=None, ge=0)


class AssemblySummary(WorkbenchModel):
    report_id: Id
    missing_count: int = Field(ge=0)
    new_conflict_count: int = Field(ge=0)
    residual_conflict_count: int = Field(ge=0)
    star_checked: int = Field(ge=0)
    star_total: int = Field(ge=0)
    triangle_checked: int = Field(ge=0)
    triangle_total: int = Field(ge=0)
    unchecked_count: int = Field(ge=0)
    coverage: dict[str, Any] | None = None


class Placeholder(WorkbenchModel):
    module_id: Id
    title: str
    reason: str
    href: str


class ArtifactRef(WorkbenchModel):
    artifact_id: Id
    name: str
    media_type: str
    download_url: str


class AssemblyVersion(WorkbenchModel):
    ref: AssemblyRef
    parent: AssemblyRef | None = None
    previous_revision: int | None = None
    baseline_revision: int = Field(ge=0)
    modules: list[ModuleRef]
    placeholders: list[Placeholder]
    document_revision: int = Field(ge=1)
    artifact: ArtifactRef
    preview: Preview | None = None
    review: AssemblySummary
    operator: str
    created_at: datetime


class AssemblyPage(WorkbenchModel):
    current: AssemblyRef | None = None
    items: list[AssemblyVersion]
    next_cursor: Id | None = None


class AssemblyCreateBody(WorkbenchModel):
    mode: Literal["new", "replace"]
    base: AssemblyRef
    selected: list[ModuleRef] = Field(max_length=200)
    inherit: list[ModuleRef] = Field(default_factory=list, max_length=200)
    expected_baseline_revision: int = Field(ge=0)
    operation_key: Id
    confirmation: Confirmation | None = None


WritingMode = Literal["standard_prose", "clause_by_clause", "commercial_draft"]


class OutlineNode(WorkbenchModel):
    level: int = Field(ge=1, le=4)
    title: str
    writing_mode: WritingMode = "standard_prose"
    mapped_requirement_ids: list[Id] = Field(default_factory=list)
    scoring_basis: str | None = None
    children: list[OutlineNode] = Field(default_factory=list)


class OutlineCandidate(WorkbenchModel):
    baseline_revision: int = Field(ge=0)
    outline_revision: int = Field(ge=0)
    chapters: list[OutlineNode] = Field(default_factory=list)


class OutlineNodeView(WorkbenchModel):
    module_id: Id
    revision: int = Field(ge=1)
    level: int = Field(ge=1, le=4)
    title: str
    writing_mode: WritingMode = "standard_prose"
    mapped_requirement_ids: list[Id] = Field(default_factory=list)
    direct_req_count: int = Field(default=0, ge=0)
    req_count: int = Field(default=0, ge=0)
    scoring_basis: str | None = None
    children: list[OutlineNodeView] = Field(default_factory=list)


class OutlineView(WorkbenchModel):
    baseline_revision: int = Field(ge=0)
    outline_revision: int = Field(ge=0)
    chapters: list[OutlineNodeView] = Field(default_factory=list)
    total_req_count: int = Field(default=0, ge=0)
    mapped_req_count: int = Field(default=0, ge=0)
    unmapped_req_count: int = Field(default=0, ge=0)


class OutlineBaseBody(WorkbenchModel):
    expected_baseline_revision: int = Field(ge=0)
    expected_outline_revision: int = Field(ge=0)
    operation_key: Id


class OutlineCommand(WorkbenchModel):
    op: Literal["add", "edit", "move", "remove", "adopt"]
    parent_module_id: Id | None = None
    ordinal: int | None = Field(default=None, ge=0)
    title: str | None = None
    writing_mode: WritingMode | None = None
    mapped_requirement_ids: list[Id] = Field(default_factory=list)
    scoring_basis: str | None = None
    module_id: Id | None = None
    revision: int | None = Field(default=None, ge=1)
    changes: dict[str, Any] | None = None
    task_id: Id | None = None


class OutlinePatchBody(OutlineBaseBody):
    commands: list[OutlineCommand] = Field(min_length=1, max_length=200)


class ChapterParagraph(WorkbenchModel):
    text: str
    cited_req_ids: list[Id] = Field(default_factory=list)
    evidence_refs: list[Id] = Field(default_factory=list)


class ChapterModelOutput(WorkbenchModel):
    writing_mode: WritingMode
    paragraphs: list[ChapterParagraph] = Field(default_factory=list)
    pending_placeholders: list[str] = Field(default_factory=list)
    t_origin_note: str | None = None


class RuleFinding(WorkbenchModel):
    code: str
    severity: Literal["warning", "blocking"]
    paragraph_index: int | None = Field(default=None, ge=0)
    message: str


class BasisQuote(WorkbenchModel):
    requirement: RequirementRef | None = None
    source_ref: SourceRef
    quote: str
    anchor: Anchor | None = None


class BodyLink(WorkbenchModel):
    requirement: RequirementRef
    block_id: Id
    text_sha256: str
    basis: list[BasisQuote] = Field(default_factory=list)


class ChapterCandidate(WorkbenchModel):
    module_id: Id
    module_revision: int = Field(ge=1)
    document_revision: int = Field(ge=0)
    baseline_revision: int = Field(ge=0)
    outline_revision: int = Field(ge=0)
    writing_mode: WritingMode
    blocks: list[dict[str, Any]] = Field(default_factory=list)
    body_links: list[BodyLink] = Field(default_factory=list)
    basis: list[BasisQuote] = Field(default_factory=list)
    rules: dict[str, Any] = Field(default_factory=dict)
    pending_placeholders: list[str] = Field(default_factory=list)
    t_origin_note: str | None = None


class AttachmentPage(WorkbenchModel):
    page: int = Field(ge=1)
    png_artifact_id: Id
    width_px: int = Field(ge=1)
    height_px: int = Field(ge=1)
    raster_dpi: int | None = None


class AttachmentInput(WorkbenchModel):
    file_id: Id
    file_revision: int = Field(ge=1)
    source_ref: SourceRef
    preview_id: Id
    pages: list[int] = Field(min_length=1, max_length=200)
    title: str = Field(min_length=1, max_length=200)
    certificate_no: str | None = Field(default=None, max_length=120)
    after_block_id: Id | None = None
    member_module_id: Id | None = None


class AttachmentComposeBody(WorkbenchModel):
    expected_document_revision: int = Field(ge=0)
    expected_baseline_revision: int = Field(ge=0)
    operation_key: Id
    mode: Literal["insert", "proof_docx"]
    items: list[AttachmentInput] = Field(min_length=1, max_length=20)


class AttachmentPatchBody(WorkbenchModel):
    expected_document_revision: int = Field(ge=0)
    expected_baseline_revision: int = Field(ge=0)
    operation_key: Id
    remove_binding_ids: list[Id] = Field(default_factory=list, max_length=200)
    body_links: list[dict[str, Any]] = Field(default_factory=list, max_length=200)


class LengthTarget(WorkbenchModel):
    unit: Literal["pages", "characters"]
    value: int = Field(ge=1, le=60000)


class ChapterDraftBody(WorkbenchModel):
    length_target: LengthTarget | None = None
    expected_baseline_revision: int = Field(ge=0)
    expected_outline_revision: int = Field(ge=0)
    expected_module_revision: int = Field(ge=1)
    expected_document_revision: int = Field(ge=0)
    operation_key: Id
    writing_mode: WritingMode | None = None
    t_origin: str | None = Field(default=None, max_length=500)
    custom_prompt: str | None = Field(default=None, max_length=1000)


class ChapterApplyBody(WorkbenchModel):
    accept_blocking_for_edit: bool = False
    expected_baseline_revision: int = Field(ge=0)
    expected_outline_revision: int = Field(ge=0)
    expected_module_revision: int = Field(ge=1)
    expected_document_revision: int = Field(ge=0)
    operation_key: Id
    confirmation: Confirmation | None = None


class AttachmentBinding(WorkbenchModel):
    binding_id: Id
    file_id: Id
    file_revision: int = Field(ge=1)
    source_ref: SourceRef
    preview_id: Id
    title: str
    certificate_no: str | None = None
    after_block_id: Id | None = None
    pages: list[AttachmentPage] = Field(default_factory=list)
    skipped_blank_pages: list[int] = Field(default_factory=list)


class AttachmentResult(WorkbenchModel):
    document_revision: int = Field(ge=0)
    artifact_id: Id
    preview_id: Id | None = None
    bindings: list[AttachmentBinding] = Field(default_factory=list)
    warnings: list[dict[str, Any]] = Field(default_factory=list)


class Coverage(WorkbenchModel):
    baseline_revision: int = Field(ge=0)
    assembly_revision: int = Field(ge=0)
    document_revision: int = Field(ge=0)
    intake_revision: int = Field(ge=0)
    total_requirements: int = Field(ge=0)
    identified_count: int = Field(ge=0)
    embedded_count: int = Field(ge=0)
    obtained_count: int = Field(ge=0)
    verified_count: int = Field(ge=0)


class Drift(WorkbenchModel):
    numeric_changed: bool = False
    unit_changed: bool = False
    deadline_changed: bool = False
    subject_escalated: bool = False
    requires_human_confirm: bool = False
    drift_details: list[str] = Field(default_factory=list)


class DiffOp(WorkbenchModel):
    segment_index: int = Field(ge=0)
    op: Literal["same", "delete", "insert"]
    text: str


class InlineMark(WorkbenchModel):
    start: int = Field(ge=0)
    end: int = Field(ge=0)
    style: Literal["bold", "italic"]


class EditorBlock(WorkbenchModel):
    block_id: Id
    kind: Literal["heading", "paragraph", "table_cell"]
    text: str
    level: int | None = Field(default=None, ge=1, le=9)
    inline_marks: list[InlineMark] = Field(default_factory=list)
    paragraph_style: Literal["plain", "bullet", "ordered"] = "plain"
    table_id: Id | None = None
    row: int | None = None
    column: int | None = None
    row_span: int | None = None
    col_span: int | None = None
    images: list[dict[str, Any]] = Field(default_factory=list)


class EditorTarget(WorkbenchModel):
    kind: Literal["module", "assembly"]
    id: Id


class EditorDocument(WorkbenchModel):
    target: EditorTarget
    revision: int = Field(ge=1)
    persisted_revision: int | None = Field(default=None, ge=0)
    is_empty_snapshot: bool = False
    total_blocks: int = Field(default=0, ge=0)
    window_start_cp: int = Field(default=0, ge=0)
    headings: list[dict[str, Any]] = Field(default_factory=list)
    next_cursor: str | None = None
    previous_cursor: str | None = None
    risk: list[dict[str, Any]] = Field(default_factory=list)
    risk_json: list[dict[str, Any]] = Field(default_factory=list)
    docx: ArtifactRef
    blocks: list[EditorBlock]
    editable: bool
    composition: dict[str, Any] | None = None
    inline_placeholders: list[dict[str, Any]] = Field(default_factory=list)
    human_locked_blocks: list[Any] = Field(default_factory=list)


class SelectionSegment(WorkbenchModel):
    block_id: Id
    start: int = Field(ge=0)
    end: int = Field(ge=0)
    expected_text: str


class Selection(WorkbenchModel):
    segments: list[SelectionSegment] = Field(min_length=1, max_length=5)


class DiffChunk(WorkbenchModel):
    op: Literal["same", "delete", "insert"]
    text: str


class RewriteBody(WorkbenchModel):
    expected_revision: int = Field(ge=1)
    selection: Selection
    instruction: Instruction | None = None
    rewrite_mode: Literal["fit_scoring", "de_fluff", "add_detail", "verify_basis", "custom"] | None = None
    custom_instruction: str | None = Field(default=None, max_length=500)
    operation_key: Id

    @model_validator(mode="after")
    def mode_present(self) -> RewriteBody:
        if self.instruction is None and self.rewrite_mode is None:
            raise ValueError("instruction 与 rewrite_mode 至少提供一个")
        if self.instruction is not None and self.rewrite_mode is not None:
            legacy_mode = {"concise": "de_fluff", "expand_details": "add_detail"}.get(
                self.instruction, self.instruction
            )
            if legacy_mode != self.rewrite_mode:
                raise ValueError("instruction 与 rewrite_mode 指向不同指令")
        if (self.rewrite_mode or self.instruction) == "custom" and not (self.custom_instruction or "").strip():
            raise ValueError("自定义改写必须提供 custom_instruction")
        return self


class RewriteSuggestion(WorkbenchModel):
    suggestion_id: Id
    target: EditorTarget
    document_revision: int = Field(ge=1)
    selection: Selection
    original_text: str
    proposed_text: str
    rewritten_text: str | None = None
    replacements: list[str] = Field(default_factory=list)
    diff: list[DiffChunk]
    risks: list[Risk] = Field(default_factory=list)
    expires_at: datetime
    rewrite_mode: str | None = None
    diff_ops: list[DiffOp] = Field(default_factory=list)
    rationale: str | None = None
    basis_quotes: list[str] = Field(default_factory=list)
    basis: list[BasisQuote] = Field(default_factory=list)
    drift_check: Drift | None = None
    applied_revision: int | None = None


class RewriteApplyBody(WorkbenchModel):
    expected_revision: int = Field(ge=1)
    operation_key: Id
    confirmation: Confirmation | None = None


class ReviewInput(WorkbenchModel):
    role: Literal["tender", "technical", "business", "assembled"]
    source_ref: SourceRef | None = None
    assembly: AssemblyRef | None = None

    @model_validator(mode="after")
    def exactly_one(self) -> ReviewInput:
        if (self.source_ref is None) == (self.assembly is None):
            raise ValueError("source_ref 与 assembly 必须二选一")
        if self.assembly is not None and self.role != "technical":
            raise ValueError("只有 technical 可引用合稿版本")
        return self


class ReviewRunBody(WorkbenchModel):
    mode: Literal["technical", "whole_bid"]
    inputs: list[ReviewInput] = Field(min_length=1, max_length=3)
    expected_baseline_revision: int | None = Field(default=None, ge=1)
    standalone_quick: bool = False
    operation_key: Id
    callback_id: Id | None = None
    compliance_redlines_enabled: Literal[True] = True
    allow_rule_fallback: bool = False


ReviewRoleV12 = Literal["technical", "commercial", "combined", "commitment_letter", "scan_evidence", "tender"]


class ReviewTargetV12(WorkbenchModel):
    role: ReviewRoleV12
    source_ref: SourceRef | None = None
    assembly: AssemblyRef | None = None

    @model_validator(mode="after")
    def exactly_one(self) -> ReviewTargetV12:
        if (self.source_ref is None) == (self.assembly is None):
            raise ValueError("source_ref 与 assembly 必须二选一")
        if self.assembly is not None and self.role not in {"technical", "combined"}:
            raise ValueError("只有技术标或商技合稿可引用合稿版本")
        return self


class ReviewProbeContext(WorkbenchModel):
    bidder_legal_name: str | None = Field(default=None, max_length=200)
    bidder_aliases: list[str] = Field(default_factory=list, max_length=32)
    sensitive_previous_customers: list[str] = Field(default_factory=list, max_length=32)


class ReviewRunV12Body(WorkbenchModel):
    mode: Literal["technical", "whole_bid"]
    inputs: list[ReviewTargetV12] = Field(min_length=1, max_length=32)
    probe_context: ReviewProbeContext | None = None
    expected_baseline_revision: int | None = Field(default=None, ge=1)
    standalone_quick: bool = False
    visual_strategy: Literal["sensitive_first", "all"] | None = None
    operation_key: Id
    callback_id: Id | None = None
    compliance_redlines_enabled: Literal[True] = True
    allow_rule_fallback: bool = False
    bypass_cache: bool = False


class ReviewResumeBody(WorkbenchModel):
    expected_report_revision: int = Field(ge=1)
    expected_task_id: Id
    operation_key: Id


class UnverifiedScopeV12(WorkbenchModel):
    scope_key: str
    label: str
    reason_code: str
    source_ref: SourceRef | None = None
    page: int | None = Field(default=None, ge=1)
    chapter_path: str | None = None
    image_key: str | None = None
    action: str | None = None
    anchor: Anchor | None = None
    unverified_pages: list[int] = Field(default_factory=list)


class ForensicProbeResult(WorkbenchModel):
    code: str
    status: Literal["pass", "fail", "unavailable"]
    checked_count: int = Field(default=0, ge=0)
    hit_count: int = Field(default=0, ge=0)
    anchors: list[Anchor] = Field(default_factory=list)


class ReviewTraceEntry(WorkbenchModel):
    node: Literal["forensic_probes", "semantic_review", "anchor_verify", "synthesize_report"]
    pass_no: int = Field(default=1, ge=0)
    attempt: int = Field(default=1, ge=0)
    phase: Literal["started", "completed", "failed", "resumed"]
    started_at: datetime | None = None
    finished_at: datetime | None = None
    elapsed_ms: int | None = Field(default=None, ge=0)
    checkpoint_id: str | None = None
    trace_id: str | None = None
    span_id: str | None = None
    invocation_ids: list[Id] = Field(default_factory=list)
    resumed_from_node: str | None = None
    error_code: str | None = None


class ScannedContractVerdict(WorkbenchModel):
    group_title: str
    verdict: Literal["scorable", "pending_verify", "unqualified"]
    reason: str
    missing_pages_or_seals: list[str] = Field(default_factory=list)


class ReviewFindingV12(WorkbenchModel):
    finding_id: Id
    revision: int = Field(ge=1)
    report_group: Literal["disqualify", "score_risk", "format_privacy", "verified", "unverified"] | None = None
    probe_code: str | None = None
    evidence_refs: list[dict[str, Any]] = Field(default_factory=list)
    kind: Literal["disqualify", "score_risk", "consistency_gap", "verified"]
    level: Literal["star_disqualify", "triangle_key", "scoring", "normal"] | None = None
    requirement_id: Id | None = None
    title: str
    reason: str
    next_step: str
    tender_anchors: list[Anchor] = Field(default_factory=list)
    bid_anchors: list[Anchor] = Field(default_factory=list)
    disposition: Literal["open", "acknowledged", "addressed", "referred"] = "open"
    actions: list[FindingAction] = Field(default_factory=list)
    technical_detail: dict[str, Any] | None = None
    severity: Literal["critical", "high", "medium", "info"] | None = None
    estimated_score_loss: float | None = None
    verification_state: Literal["verified", "needs_verification"] = "verified"
    anchors: dict[str, list[Anchor]] | None = None


class ReviewCoverageV12(WorkbenchModel):
    completed_slices: int = Field(default=0, ge=0)
    total_slices: int = Field(default=0, ge=0)
    covered_slices: int = Field(default=0, ge=0)
    covered_chars: int = Field(default=0, ge=0)
    total_chars: int = Field(default=0, ge=0)
    visual_checked: int = Field(default=0, ge=0)
    visual_total: int = Field(default=0, ge=0)
    reused_slices: int = Field(default=0, ge=0)
    evaluated_slices: int = Field(default=0, ge=0)


class VisualEvidenceItem(WorkbenchModel):
    image_id: str
    document_kind: str = "embedded_image"
    summary_text: str = ""
    issuer_entity: str | None = None
    has_official_seal: bool | None = None
    seal_text: str | None = None
    issue_date: str | None = None
    readability: str = "clear"
    fields: list[dict[str, Any]] = Field(default_factory=list)
    section_path: str | None = None
    image_index: int | None = None
    source_name: str | None = None


class ReviewRunView(WorkbenchModel):
    report_id: Id
    revision: int = Field(ge=1)
    coverage: ReviewCoverageV12 = Field(default_factory=ReviewCoverageV12)
    coverage_state: Literal["full", "partial"] | None = None
    group_counts: dict[str, int] = Field(default_factory=dict)
    mode: Literal["technical", "whole_bid"]
    baseline_revision: int | None = Field(default=None, ge=0)
    state: str
    task_id: Id | None = None
    resume_eligible: bool = False
    resumed_from_node: str | None = None
    analysis_state: Literal["legacy", "pending", "full", "partial", "rule_only"] = "legacy"
    target_files: list[dict[str, Any]] = Field(default_factory=list)
    cards: list[ReviewCard] = Field(default_factory=list)
    forensic_summary: list[ForensicProbeResult] = Field(default_factory=list)
    unverified_scope: list[UnverifiedScopeV12] = Field(default_factory=list)
    unchecked_count: int = Field(default=0, ge=0)
    scanned_contract_verdicts: list[ScannedContractVerdict] = Field(default_factory=list)
    graph_trace: list[ReviewTraceEntry] = Field(default_factory=list)
    invocation_ids: list[Id] = Field(default_factory=list)
    findings: list[ReviewFindingV12] = Field(default_factory=list)
    next_cursor: Id | None = None
    error: dict[str, Any] | None = None
    fallback_mode: Literal["rule_only"] | None = None
    visual_evidence: list[VisualEvidenceItem] = Field(default_factory=list)
    embedded_images_detected: int = Field(default=0, ge=0)
    visual_disabled_reason: str | None = None


class ReviewCard(WorkbenchModel):
    kind: Literal["disqualify", "score_risk", "consistency_gap", "verified"]
    count: int = Field(ge=0)
    total: int | None = Field(default=None, ge=0)
    estimated_points: float | None = None


class FindingAction(WorkbenchModel):
    kind: Literal["jump", "copy", "acknowledge"]
    label: str
    href: str | None = None
    copy_text: str | None = None


class ReviewFinding(WorkbenchModel):
    finding_id: Id
    revision: int = Field(ge=1)
    kind: Literal["disqualify", "score_risk", "consistency_gap"]
    level: Literal["star_disqualify", "triangle_key", "scoring", "normal"] | None = None
    requirement_id: Id | None = None
    title: str
    reason: str
    next_step: str
    tender_anchors: list[Anchor] = Field(default_factory=list)
    bid_anchors: list[Anchor] = Field(default_factory=list)
    disposition: Literal["open", "acknowledged", "addressed", "referred"] = "open"
    actions: list[FindingAction] = Field(default_factory=list)
    technical_detail: dict[str, Any] | None = None


class ReviewReport(WorkbenchModel):
    report_id: Id
    revision: int = Field(ge=1)
    mode: Literal["technical", "whole_bid"]
    baseline_revision: int | None = Field(default=None, ge=0)
    input_refs: list[ReviewInput]
    cards: list[ReviewCard] = Field(min_length=4, max_length=4)
    unchecked_count: int = Field(ge=0)
    findings: list[ReviewFinding]
    items: list[Any] = Field(default_factory=list)
    created_at: datetime | None = None
    next_cursor: Id | None = None


class ReviewRunList(WorkbenchModel):
    items: list[dict[str, Any]]
    next_cursor: Id | None = None


class CheckUploadView(WorkbenchModel):
    source_ref: SourceRef
    role: str
    filename: str
    media_type: str
    preview_id: Id | None = None
    task_id: Id | None = None
    created_at: datetime


class CheckUploadList(WorkbenchModel):
    items: list[CheckUploadView] = Field(default_factory=list)


class CheckUploadDeleteView(WorkbenchModel):
    source_doc_id: Id
    staged: bool = False


class FindingDispositionBody(WorkbenchModel):
    expected_report_revision: int = Field(ge=1)
    expected_revision: int = Field(ge=1)
    action: Literal["acknowledged", "addressed", "referred"]
    reason: str | None = Field(default=None, max_length=2000)
    operation_key: Id


class ReturnsExportBody(WorkbenchModel):
    expected_intake_revision: int = Field(ge=0)
    operation_key: Id


class VendorSyncRow(WorkbenchModel):
    row_id: Id
    expected_row_revision: int = Field(ge=0)
    file_id: Id
    expected_file_revision: int = Field(ge=1)


class VendorSyncBody(WorkbenchModel):
    rows: list[VendorSyncRow] = Field(default_factory=list, max_length=200)
    operation_key: Id
    expected_deviation_revision: int | None = Field(default=None, ge=0)
    domain: Literal["technical", "commercial"] = "technical"
    mode: Literal["preview", "apply"] = "apply"
    proposal_digest: str | None = Field(default=None, max_length=128)
    replace_existing_version: bool = False
    vendor_id: Id | None = None
    sync_all: bool = False


class ExportBody(WorkbenchModel):
    expected_revision: int = Field(ge=1)
    operation_key: Id
    format: Literal["docx", "xlsx"] | None = None
    profile: Literal["working", "formal"] = "working"
    allow_red_placeholders: bool = False
    style: Literal["minimal_submission", "legacy"] = "minimal_submission"
    revision: int | None = None
    expected_document_revision: int | None = Field(default=None, ge=0)
    domain: Literal["technical", "commercial", "both"] = "technical"
    columns_mode: Literal["auto", "5col", "6col"] = "auto"
    template_source: Literal["standard", "tender", "tender_sample"] = "standard"
    template_revision: int | None = Field(default=None, ge=0)
    confirmation: Confirmation | None = None


class UploadComplete(WorkbenchModel):
    source_doc_id: Id
    preview: Preview | None = None
    sanitization_notice: dict[str, Any] | None = None


class WordTemplateView(WorkbenchModel):
    revision: int = Field(default=0, ge=0)
    sha256: str | None = Field(default=None, max_length=64)
    display_name: str | None = Field(default=None, max_length=255)
    can_manage: bool = False


class ChapterImportResult(WorkbenchModel):
    module_id: Id
    module_revision: int = Field(ge=1)
    document_revision: int = Field(ge=1)
    import_warnings: list[dict[str, Any]] = Field(default_factory=list)


class ReviewChecklistExportBody(WorkbenchModel):
    format: Literal["docx", "xlsx"]
    expected_report_revision: int = Field(ge=1)
    operation_key: Id


class ReviewSanitizeBody(WorkbenchModel):
    source_ref: SourceRef
    expected_report_revision: int = Field(ge=1)
    operation_key: Id


class PreviewMetadata(WorkbenchModel):
    preview_id: Id
    source_ref: SourceRef | None = None
    artifact_id: Id | None = None
    content_url: str
    image_url: str | None = None
    page_count: int = Field(default=0, ge=0)


# ---------------------------------------------------------------------------
# V1.4 Wave 1: tender warnings / resume / chapter re-extraction


WarningKind = Literal[
    "uncovered_unit",
    "star_skipped",
    "scanned_page_unocr",
    "corrupt_file_skipped",
    "partial_resume_pending",
]
WarningImportance = Literal["star_disqualify", "triangle_key", "normal"]
WarningState = Literal["open", "included", "dismissed"]


class TenderExtractionWarningView(WorkbenchModel):
    warning_id: Id
    baseline_revision: int = Field(ge=0)
    source_doc_id: Id
    source_version: int = Field(ge=1)
    source_sha256: str = Field(min_length=64, max_length=64)
    warning_kind: WarningKind
    importance_level: WarningImportance = "normal"
    unit_ref: str | None = None
    chapter_path: str = ""
    page_or_section: str = ""
    cell_coords: dict[str, Any] = Field(default_factory=dict)
    source_quote: str = ""
    reason_code: str = ""
    detail_message: str = ""
    state: WarningState = "open"
    created_req_id: Id | None = None
    resolved_by: str | None = None
    resolution_note: str = ""
    resolved_at: str | None = None
    created_at: str


class TenderWarningsView(WorkbenchModel):
    baseline_revision: int = Field(ge=0)
    open_count: int = Field(ge=0)
    open_star_count: int = Field(ge=0)
    items: list[TenderExtractionWarningView] = Field(default_factory=list)


class TenderWarningResolveBody(WorkbenchModel):
    action: Literal["include", "dismiss"]
    note: str = Field(default="", max_length=2000)
    title: str | None = Field(default=None, max_length=500)
    requirement_level: WarningImportance | None = None
    operation_key: Id


class TenderResumeBody(WorkbenchModel):
    checkpoint_id: str | None = Field(default=None, max_length=160)
    bypass_cache: bool = False
    operation_key: Id


class TenderChapterExtractBody(WorkbenchModel):
    operation_key: Id
    bypass_cache: bool = False


# ---------------------------------------------------------------------------
# V1.4 Wave 1: deviation draft / RAG


class DeviationDraftBody(WorkbenchModel):
    kind: Literal["technical", "commercial", "all"] = "all"
    expected_baseline_revision: int | None = Field(default=None, ge=0)
    bypass_cache: bool = False
    operation_key: Id
    resume: bool = False
    checkpoint_id: Id | None = None


class RagSearchHit(WorkbenchModel):
    anchor_id: str
    source_doc_id: str
    page_or_section: str = ""
    heading_path: str = ""
    text: str = ""
    style_reference_only: bool = False


class RagSearchView(WorkbenchModel):
    query: str
    mode: str
    degraded_reason: str | None = None
    generation_id: str | None = None
    hit_count: int = Field(ge=0)
    items: list[RagSearchHit] = Field(default_factory=list)


class RagStatusView(WorkbenchModel):
    ready: bool
    generation_id: str | None = None
    active_sources: int = Field(ge=0)
    index_generations: int = Field(ge=0)
    embedded_chunks: int = Field(ge=0)
    degraded_reason: str | None = None


class RagReindexView(WorkbenchModel):
    ok: bool
    generation_id: str | None = None
    operation_id: str
    degraded_reason: str | None = None
