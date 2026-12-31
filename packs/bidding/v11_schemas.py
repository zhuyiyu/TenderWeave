"""GAW V1.1 bidding pack schemas (incremental, backwards compatible)."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from packs.bidding.schemas import RequirementItem, SourceAnchor, _StrictModel

RequirementLevel = Literal["star_disqualify", "triangle_key", "scoring", "normal"]
PartyRole = Literal["bidder", "vendor", "supplier", "party_b", "shared", "commercial_team"]
VendorMaterialKind = Literal[
    "brochure", "parameter_table", "test_report", "qualification_cert", "manufacturer_auth",
    "vendor_service_commitment", "bom_config", "deviation_table", "other",
]
DeviationVerdict = Literal["unfilled", "no_deviation", "positive", "negative", "needs_review"]
RewriteInstruction = Literal["fit_scoring", "concise", "expand_details", "verify_basis", "custom"]


class ScaledRect(_StrictModel):
    page: int = Field(ge=1)
    x1: float = Field(ge=0)
    y1: float = Field(ge=0)
    x2: float = Field(gt=0)
    y2: float = Field(gt=0)
    width: float = Field(gt=0)
    height: float = Field(gt=0)

    @model_validator(mode="after")
    def validate_bounds(self) -> "ScaledRect":
        if self.x1 >= self.x2 or self.y1 >= self.y2:
            raise ValueError("矩形坐标必须满足 x1 < x2 且 y1 < y2")
        if self.x2 > self.width + 1e-3 or self.y2 > self.height + 1e-3:
            raise ValueError("矩形坐标不得超出页面 width/height")
        return self


class V11SourceAnchor(SourceAnchor):
    preview_id: str | None = None
    match_method: Literal["L1_exact", "L1_lcs", "L2_table", "L3_ocr", "L4_page", "unlocated"] | None = None
    verbatim_verified: bool = False
    rects: list[ScaledRect] = Field(default_factory=list)


class V11RequirementItem(RequirementItem):
    clause_label: str | None = Field(default=None, max_length=64)
    requirement_level: RequirementLevel = "normal"
    score_points: Decimal | None = Field(default=None, ge=0)
    default_collapsed: bool = False
    level_needs_review: bool = False
    party_role_verbatim: PartyRole = "bidder"
    softener_terms: list[str] = Field(default_factory=list)
    evidence_required_summary_zh: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def align_level_and_defaults(self) -> "V11RequirementItem":
        if self.requirement_level == "normal":
            if (self.mandatory or (self.symbol_marker and "★" in self.symbol_marker)
                    or "mandatory_star" in self.categories or "disqualifying" in self.categories):
                self.requirement_level = "star_disqualify"
            elif self.symbol_marker and "▲" in self.symbol_marker:
                self.requirement_level = "triangle_key"
            elif "scoring" in self.categories or self.score_points is not None:
                self.requirement_level = "scoring"
        self.default_collapsed = self.requirement_level == "normal"
        if self.requirement_level == "star_disqualify":
            self.mandatory = True
        return self

    @field_validator("softener_terms")
    @classmethod
    def softener_terms_shape(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(term.strip() for term in value if term.strip()))


class IntakeSanitizationNotice(_StrictModel):
    code: Literal["SANITIZED_ACTIVE_CONTENT"] = "SANITIZED_ACTIVE_CONTENT"
    blocking: Literal[False] = False
    removed: list[Literal["macro", "activex", "embedded_active", "external_link", "unsafe_field"]]
    user_message_zh: str = (
        "检测到上传 Word 含宏或嵌入交互对象，已自动安全剥离并正常解析正文与表格（原文件未改动，未拒收）。"
    )


class TriggerConflictAlert(_StrictModel):
    conflict_id: str
    req_ids: list[str]
    found_triggers: list[str]
    message_zh: str


class AddendumDiffItem(_StrictModel):
    change_id: str
    change: Literal["added", "modified", "withdrawn", "clarified"]
    req_id: str | None = None
    match: Literal["unique", "ambiguous", "unmatched"]
    requirement_level: RequirementLevel | None = None
    old_quote: str | None = None
    new_quote: str | None = None
    changed_fields: list[str] = Field(default_factory=list)
    affected_modules: list[Literal["vendors", "deviation", "editor"]] = Field(default_factory=list)
    trigger_conflict: TriggerConflictAlert | None = None
    impact_summary_zh: str

    @model_validator(mode="after")
    def added_has_no_old(self) -> "AddendumDiffItem":
        if self.change == "added" and self.req_id is not None:
            raise ValueError("新增条款不得绑定旧 req_id")
        if self.change in {"modified", "withdrawn"} and self.req_id is None:
            raise ValueError("修改/撤回必须绑定旧 req_id")
        return self


class VendorFileVerifyResult(_StrictModel):
    file_id: str
    batch_id: str
    display_name: str
    detected_kind: VendorMaterialKind
    vendor_label: str
    matched_req_ids: list[str] = Field(default_factory=list)
    verdict: Literal["qualified", "risk_needs_human", "reject_rework"]
    verdict_label_zh: Literal["合格", "存在风险（需人工确认）", "建议打回重改"]
    risk_items: list[dict[str, Any]] = Field(default_factory=list)
    risk_summary_zh: str | None = None
    missing_or_defect_types: list[Literal[
        "model_mismatch", "param_below_threshold", "missing_test_pages",
        "expired_or_near_expiry", "missing_official_seal", "trigger_mismatch",
        "scope_narrowed", "unmatched_requirement",
    ]] = Field(default_factory=list)
    suggested_fix_for_vendor_zh: str | None = None
    requires_human_override_to_qualify: bool = False
    verification_status: Literal["ai_suggested"] = "ai_suggested"

    @model_validator(mode="after")
    def sync_verdict_and_override(self) -> "VendorFileVerifyResult":
        self.verdict_label_zh = {
            "qualified": "合格", "risk_needs_human": "存在风险（需人工确认）",
            "reject_rework": "建议打回重改",
        }[self.verdict]
        if self.verdict in {"risk_needs_human", "reject_rework"}:
            self.requires_human_override_to_qualify = True
            if not self.risk_summary_zh:
                raise ValueError("存在风险或建议打回重改时必须提供面向人话的 risk_summary_zh")
        return self


class VendorRejectionItem(_StrictModel):
    file_id: str
    tender_clause_ref: str
    requirement_level: RequirementLevel
    uploaded_filename: str
    issue_summary_zh: str
    requested_fix_zh: str
    anchors: list[V11SourceAnchor] = Field(default_factory=list)


class VendorRejectionListOutput(_StrictModel):
    vendor_id: str
    vendor_label: str
    items: list[VendorRejectionItem] = Field(min_length=1)
    copy_text_zh: str
    prompt_injection_alerts: list[str] = Field(default_factory=list)


class DeviationFrameRow(_StrictModel):
    row_id: str
    req_id: str
    requirement_level: RequirementLevel
    tender_verbatim: str
    response_text: str
    verdict: DeviationVerdict
    source_anchor: V11SourceAnchor


class DeviationFrameOutput(_StrictModel):
    rows: list[DeviationFrameRow]
    groups: dict[str, int]


class DeviationImportDiffItem(_StrictModel):
    diff_id: str
    matched_row_id: str | None = None
    match_status: Literal["unique", "ambiguous", "unmatched"]
    requirement_level: RequirementLevel | None = None
    tender_verbatim: str | None = None
    current_response_text: str | None = None
    vendor_imported_text: str
    suggested_verdict: DeviationVerdict
    diff_category: Literal[
        "aligned_no_deviation", "aligned_positive", "negative_deviation", "parameter_insufficient",
        "evidence_missing", "softener_or_scope_drift", "tense_pollution_only", "new_vendor_row_unmapped",
    ]
    risk_summary_zh: str | None = None
    recommended_action: Literal["accept_direct", "keep_and_reject_vendor", "needs_human_override_to_accept"]
    has_conflict_or_risk: bool = False
    vendor_source_anchor: V11SourceAnchor | None = None


class DeviationImportDiffOutput(_StrictModel):
    items: list[DeviationImportDiffItem]


class SelectionRewriteInput(_StrictModel):
    target_kind: Literal["module", "assembly"]
    target_id: str
    document_revision: int = Field(ge=1)
    selection_segments: list[dict[str, Any]] = Field(min_length=1, max_length=5)
    surrounding_before: str | None = Field(default=None, max_length=1200)
    surrounding_after: str | None = Field(default=None, max_length=1200)
    instruction: RewriteInstruction
    custom_instruction_text: str | None = Field(default=None, max_length=500)
    linked_requirements: list[dict[str, Any]] = Field(default_factory=list)
    evidence_whitelist: list[dict[str, Any]] = Field(default_factory=list)
    config_projections: list[dict[str, Any]] = Field(default_factory=list)
    active_outline_sections: list[dict[str, Any]] = Field(default_factory=list)

    @model_validator(mode="after")
    def custom_required(self) -> "SelectionRewriteInput":
        if self.instruction == "custom" and not (self.custom_instruction_text or "").strip():
            raise ValueError("自由指令必须提供 custom_instruction_text")
        return self


class SelectionRewriteDiffChunk(_StrictModel):
    op: Literal["same", "delete", "insert"]
    text: str


class SelectionRewriteOutput(_StrictModel):
    target_kind: Literal["module", "assembly"]
    target_id: str
    document_revision: int = Field(ge=1)
    original_text: str
    proposed_text: str = Field(min_length=1, max_length=12000)
    diff: list[SelectionRewriteDiffChunk] = Field(min_length=1)
    change_summary_zh: str = Field(min_length=4, max_length=600)
    preserved_section_refs: list[str] = Field(default_factory=list)
    cited_evidence_ids: list[str] = Field(default_factory=list)
    placeholder_tokens: list[str] = Field(default_factory=list)
    risk_warnings_zh: list[str] = Field(default_factory=list)
    triggers_override_gate: bool = False
    requires_human_confirmation: Literal[True] = True


class BidReviewCard(_StrictModel):
    kind: Literal["disqualify", "score_risk", "consistency_gap", "verified"]
    title_zh: Literal["废标红线（★项）", "评分扣分风险", "矛盾 / 漏填占位", "已核验通过"]
    count: int = Field(ge=0)
    total: int | None = Field(default=None, ge=0)
    estimated_points: Decimal | None = None
    subtitle_zh: str


class BidReviewFindingAction(_StrictModel):
    kind: Literal["jump_to_editor", "nudge_vendor", "acknowledge_risk",
                  "copy_commercial_todo", "ai_unify_prose", "locate_both_originals"]
    label_zh: str
    target_href: str | None = None
    copy_text_zh: str | None = None


class BidReviewIssueItem(_StrictModel):
    finding_id: str
    severity_card: Literal["disqualify", "score_risk", "consistency_gap"]
    requirement_level: RequirementLevel | None = None
    badge_zh: str
    title_zh: str
    location_label_zh: str
    description_zh: str
    suggested_fix_zh: str
    tender_anchors: list[V11SourceAnchor] = Field(default_factory=list)
    bid_anchors: list[V11SourceAnchor] = Field(default_factory=list)
    actions: list[BidReviewFindingAction] = Field(default_factory=list)
    disposition: Literal["open", "acknowledged", "addressed", "referred"] = "open"
    technical_detail_collapsed: dict[str, Any] | None = None


class BidReviewReportOutput(_StrictModel):
    report_id: str
    mode: Literal["technical", "whole_bid"]
    compliance_redlines_locked: Literal[True] = True
    cards: list[BidReviewCard] = Field(min_length=4, max_length=4)
    unchecked_count: int = Field(ge=0)
    unchecked_manual_scope_zh: list[str] = Field(default_factory=list)
    issues: list[BidReviewIssueItem] = Field(default_factory=list)
    summary_zh: str
    prompt_injection_alerts: list[str] = Field(default_factory=list)


class CopilotToolMeta(_StrictModel):
    action: Literal[
        "vendor_classify", "vendor_verify", "vendor_returns", "deviation_patch", "assembly_build",
        "query_tender_clauses", "query_vendor_progress", "query_deviation_rows",
        "query_assembly_versions", "query_review_findings",
    ]
    input_schema_id: str
    effect: Literal["read", "proposal", "write"]
    confirmation: Literal["never", "conditional", "always"]
    required_scopes: list[str]
    execution: Literal["disabled", "enabled"] = "disabled"


class VendorBatchVerifyInput(_StrictModel):
    vendor_id: str
    batch_id: str
    files: list[dict[str, Any]] = Field(min_length=1, max_length=20)


class VendorBatchVerifyOutput(_StrictModel):
    batch_id: str
    vendor_id: str
    files: list[VendorFileVerifyResult]
    prompt_injection_alerts: list[str] = Field(default_factory=list)


class AddendumDiffOutput(_StrictModel):
    addendum_id: str
    items: list[AddendumDiffItem]


class BidReviewRunConfig(_StrictModel):
    mode: Literal["technical", "whole_bid"]
    compliance_redlines_enabled: Literal[True] = True
    standalone_quick: bool = False
