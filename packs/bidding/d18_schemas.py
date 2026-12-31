"""Phase 2 D018/D019/D023/Phase 2b Bidding Domain Pack strong-typed schemas."""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import ConfigDict, Field, field_validator, model_validator

from packs.bidding.schemas import ComplianceStatus, RequirementItem, SourceAnchor
from packs.protocol_phase2 import OutlineSectionNode, ProtocolPhase2Model, extract_explicit_placeholders

_SENSITIVE_PATH_OR_SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9]{16,}|AKIA[0-9A-Z]{16}|(?:^|\s)/(?:home|etc|opt|var|Users)/|[A-Za-z]:\\)",
    re.IGNORECASE,
)

AnnId = Annotated[str, Field(pattern=r"^ANN-[A-Z0-9_-]{2,48}$")]
DocId = Annotated[str, Field(pattern=r"^DOC-[A-Z0-9_-]{2,64}$")]
ReqId = Annotated[str, Field(pattern=r"^REQ-\d{3,}$")]
SecId = Annotated[str, Field(pattern=r"^SEC-[A-Z0-9_-]{2,48}$")]
TplId = Annotated[str, Field(pattern=r"^TPL-[A-Z0-9_-]{2,48}$")]
Sha256Hex = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
PackId = Annotated[str, Field(pattern=r"^[a-z0-9_-]+$")]
SemVer = Annotated[str, Field(pattern=r"^\d+\.\d+\.\d+$")]

WritingRegister = Literal["technical_prose", "bidder_response", "verbatim_source"]
AnnotationTagType = Literal["mandatory_star", "format_layout", "deviation_table_template", "general_clause"]
ParagraphAssistMode = Literal["rewrite", "strengthen_evidence"]
ParagraphAssistAction = ParagraphAssistMode
ParagraphTargetKind = Literal["outline_card", "draft", "deviation_row"]
EditableWritingRegister = Literal["technical_prose", "bidder_response"]
ParagraphGroundingStatus = Literal["grounded", "partially_grounded", "ungrounded"]


class UserSourceAnnotation(ProtocolPhase2Model):
    annotation_id: AnnId
    project_id: str = Field(..., min_length=2, max_length=64)
    lot_id: str = Field(..., min_length=1, max_length=64)
    source_doc_id: DocId
    source_version: str = Field(..., min_length=1, max_length=32)
    source_sha256: Sha256Hex
    unit_id: str = Field(..., min_length=1, max_length=128)
    page_or_section: str = Field(..., min_length=1, max_length=160)
    quote: str = Field(..., min_length=2, max_length=4000)
    char_start: int | None = Field(default=None, ge=0)
    char_end: int | None = Field(default=None, ge=1)
    tag_type: AnnotationTagType
    note: str = Field(default="", max_length=1000)
    created_by: str = Field(..., min_length=1, max_length=128)
    created_at: datetime

    @model_validator(mode="after")
    def validate_char_span(self) -> "UserSourceAnnotation":
        if (self.char_start is None) != (self.char_end is None):
            raise ValueError("char_start 与 char_end 必须成对提供或同时为空")
        if self.char_start is not None and self.char_end is not None and not (0 <= self.char_start < self.char_end):
            raise ValueError("偏移区间必须满足 0 <= char_start < char_end")
        return self


class ExistingRequirementSummary(ProtocolPhase2Model):
    req_id: ReqId
    clause_ref: str = Field(..., min_length=1, max_length=120)
    title: str = Field(..., min_length=1, max_length=160)
    is_mandatory: bool
    confirmation_state: Literal["ai_suggested", "confirmed", "superseded"]
    ledger_version: int = Field(..., ge=1)
    source_doc_id: DocId
    unit_id: str = Field(..., min_length=1, max_length=128)


class AnnotationUnitContext(ProtocolPhase2Model):
    source_doc_id: DocId
    source_version: str = Field(..., min_length=1, max_length=32)
    unit_id: str = Field(..., min_length=1, max_length=128)
    page_or_section: str = Field(..., min_length=1, max_length=160)
    unit_text: str = Field(..., min_length=1)
    source_sha256: Sha256Hex | None = None
    prev_unit_excerpt: str | None = None
    next_unit_excerpt: str | None = None


class AnnotationIncrementalInput(ProtocolPhase2Model):
    pack_id: PackId
    pack_version: SemVer
    run_id: str = Field(..., min_length=2, max_length=128)
    next_req_seq: int = Field(..., ge=1)
    next_format_seq: int = Field(..., ge=1)
    existing_requirements: list[ExistingRequirementSummary] = Field(default_factory=list)
    existing_format_spec_ids: list[str] = Field(default_factory=list)
    existing_template_ids: list[str] = Field(default_factory=list)
    active_outline_sections: list[OutlineSectionNode] = Field(default_factory=list)
    user_annotations: list[UserSourceAnnotation] = Field(..., min_length=1)
    unit_context: list[AnnotationUnitContext] = Field(..., min_length=1)
    assembled_context: dict[str, Any] | None = None


class AnnotatedRequirementPatch(RequirementItem):
    """Incremental requirement candidate linked back to a user annotation."""

    annotation_id: AnnId | None = None
    needs_human_confirmation: Literal[True] = True


class FormatSpecPatch(ProtocolPhase2Model):
    format_spec_id: str = Field(..., pattern=r"^FMT-\d{3,}$")
    annotation_id: AnnId
    scope_kind: Literal["global_document", "target_section", "deviation_table", "attachment_form"]
    target_section_id: SecId | None = None
    target_template_id: TplId | None = None
    rule_category: Literal[
        "typography", "page_layout", "numbering_toc", "header_footer",
        "seal_signature", "table_styling", "binding_order", "other",
    ]
    rule_summary: str = Field(..., min_length=4, max_length=600)
    structured_constraints: dict[str, str | int | float | bool] = Field(default_factory=dict)
    source_anchor: SourceAnchor
    needs_human_confirmation: Literal[True] = True


class TableColumnSpec(ProtocolPhase2Model):
    col_index: int = Field(..., ge=0, le=32)
    header_text: str = Field(..., min_length=1, max_length=120)
    canonical_role: Literal[
        "seq_no", "clause_ref", "rfp_requirement", "bidder_response",
        "deviation_flag", "evidence_or_page_ref", "remark", "custom_fixed",
    ]
    required: bool = True
    editable_by_bidder: bool
    width_ratio: float | None = Field(default=None, gt=0.0, le=1.0)
    needs_human_proofread: bool = False


class UncertainCellNotice(ProtocolPhase2Model):
    row_index: int = Field(..., ge=0)
    col_index: int = Field(..., ge=0)
    reason: Literal["merged_cell_ambiguous", "scan_blurry", "nested_table", "missing_border", "other"]
    raw_excerpt: str = Field(default="", max_length=300)


class TableTemplatePatch(ProtocolPhase2Model):
    template_id: TplId
    annotation_id: AnnId | None = None
    template_kind: Literal["technical_deviation", "commercial_deviation", "fixed_commitment_letter", "fixed_response_form"]
    title: str = Field(..., min_length=2, max_length=160)
    source_doc_id: DocId
    source_version: str = Field(..., min_length=1, max_length=32)
    source_anchor: SourceAnchor
    columns: list[TableColumnSpec] = Field(..., min_length=2)
    fixed_footnotes: list[str] = Field(default_factory=list)
    preserved_row_skeleton: list[dict[str, str]] = Field(default_factory=list)
    style_constraints: dict[str, str | int | float | bool] = Field(
        default_factory=lambda: {"background_color": "white", "text_color": "black"}
    )
    uncertain_cells: list[UncertainCellNotice] = Field(default_factory=list)
    target_section_id: SecId | None = None
    needs_human_confirmation: Literal[True] = True

    @model_validator(mode="after")
    def validate_contiguous_columns(self) -> "TableTemplatePatch":
        if [c.col_index for c in self.columns] != list(range(len(self.columns))):
            raise ValueError("TableTemplatePatch.columns 的 col_index 必须从 0 开始严格连续递增")
        return self


class RequirementConflictProposal(ProtocolPhase2Model):
    annotation_id: AnnId
    existing_req_id: ReqId
    relation: Literal["duplicate_of_existing", "refines_existing", "conflicts_with_existing", "promotes_to_mandatory_star"]
    diff_summary: str = Field(..., min_length=4, max_length=800)
    proposed_patch_fields: dict[str, object] = Field(default_factory=dict)
    recommended_action: Literal["link_only", "propose_revision", "create_separate"]
    source_anchor: SourceAnchor
    preserves_existing_confirmed: Literal[True] = True
    needs_human_confirmation: Literal[True] = True


class UnresolvableAnnotationNotice(ProtocolPhase2Model):
    annotation_id: AnnId
    reason_code: Literal["anchor_mismatch", "source_version_stale", "non_actionable_excerpt", "scan_unreadable", "prompt_injection_rejected"]
    detail: str = Field(..., min_length=4, max_length=500)


class AnnotationIncrementalOutput(ProtocolPhase2Model):
    processed_annotation_ids: list[str] = Field(..., min_length=1)
    added_requirements: list[AnnotatedRequirementPatch] = Field(default_factory=list)
    requirement_revision_proposals: list[RequirementConflictProposal] = Field(default_factory=list)
    added_format_specs: list[FormatSpecPatch] = Field(default_factory=list)
    added_table_templates: list[TableTemplatePatch] = Field(default_factory=list)
    unresolvable_annotations: list[UnresolvableAnnotationNotice] = Field(default_factory=list)
    prompt_injection_alerts: list[str] = Field(default_factory=list)


class DeviationEvidenceCitation(ProtocolPhase2Model):
    evidence_id: str = Field(..., pattern=r"^EVID-\d{3,}$")
    source_doc_id: DocId
    source_version: str = Field(..., min_length=1, max_length=32)
    page_or_section: str = Field(..., min_length=1, max_length=160)
    quote_excerpt: str = Field(..., min_length=2, max_length=600)
    bound_config_ids: list[str] = Field(default_factory=list)
    scope_match: Literal["matched"] = "matched"


class MissingEvidenceItem(ProtocolPhase2Model):
    gap_code: Literal[
        "no_evidence_registered", "missing_pages", "expired_cert",
        "model_out_of_scope", "metric_not_in_bom", "trigger_mismatch", "human_manual_field",
    ]
    required_item_desc: str = Field(..., min_length=4, max_length=300)
    placeholder_token: str = Field(..., pattern=r"^【待填写：[^】]{1,80}】$")
    remediation_hint: str = Field(..., min_length=4, max_length=400)


class DeviationRowInput(ProtocolPhase2Model):
    row_id: str = Field(..., pattern=r"^DEV-\d{3,}$")
    row_revision: int = Field(default=1, ge=1)
    req_id: ReqId
    requirement_revision: int = Field(default=1, ge=1)
    clause_ref: str = Field(..., min_length=1, max_length=64)
    mandatory_symbol: Literal["★", "▲", ""] = ""
    is_mandatory: bool
    rfp_requirement_verbatim: str = Field(..., min_length=2, max_length=4000)
    required_proof_verbatim: str = Field(default="", max_length=1000)
    rfp_source_anchor: SourceAnchor
    required_evidence_type: str | None = None
    time_start_trigger: str | None = None


class DeviationEvidenceWhitelistEntry(ProtocolPhase2Model):
    citation: DeviationEvidenceCitation
    evidence_type: str = Field(default="official_document", max_length=80)
    integrity_status: Literal["complete", "missing_pages", "expired", "corrupted", "unverified"] = "complete"
    applicable: bool = True
    covered_models: list[str] = Field(default_factory=list)
    valid_until: date | None = None
    service_start_trigger: str | None = None
    has_feature_page: bool | None = None
    has_cli_or_example_page: bool | None = None


class DeviationConfigProjection(ProtocolPhase2Model):
    config_id: str = Field(..., pattern=r"^CFG-[A-Z0-9_-]{2,48}$")
    revision: int = Field(default=1, ge=1)
    model_spec: str = Field(..., min_length=1, max_length=160)
    quantity: int = Field(default=1, ge=0)
    included_in_bom: bool = True
    applicable: bool = True
    service_start_trigger: str | None = None
    offered_metrics: list[dict[str, Any]] = Field(default_factory=list)
    eol_date: date | None = None


class DeviationTableAssistInput(ProtocolPhase2Model):
    """Frozen §11.1 input payload for `deviation_assist(input, *, model)`."""

    template: TableTemplatePatch
    rows: list[DeviationRowInput] = Field(..., min_length=1)
    evidence_whitelist_by_req: dict[str, list[DeviationEvidenceWhitelistEntry]] = Field(default_factory=dict)
    config_by_req: dict[str, list[DeviationConfigProjection]] = Field(default_factory=dict)
    active_outline_sections: list[OutlineSectionNode] = Field(default_factory=list)
    outline_revision: int = Field(..., ge=1)
    project_id: str | None = Field(default=None, min_length=2, max_length=64)
    lot_id: str | None = Field(default=None, min_length=1, max_length=64)
    pack_id: PackId = "bidding"
    pack_version: SemVer = "1.0.0"
    run_id: str | None = Field(default=None, min_length=2, max_length=128)
    assembled_context: dict[str, Any] | None = None


class DeviationRowDraft(ProtocolPhase2Model):
    row_id: str = Field(..., pattern=r"^DEV-\d{3,}$")
    template_id: TplId
    req_id: ReqId
    clause_ref: str = Field(..., min_length=1, max_length=64)
    is_mandatory: bool
    mandatory_symbol: Literal["★", "▲", ""] = ""
    rfp_requirement_verbatim: str = Field(..., min_length=2, max_length=4000)
    rfp_source_anchor: SourceAnchor
    required_proof_verbatim: str = Field(default="", max_length=1000)
    bidder_response_text: str = Field(..., min_length=4, max_length=4000)
    deviation_type: Literal["no_deviation", "positive_deviation", "negative_deviation", "pending_evidence"]
    claimed_compliance: ComplianceStatus
    grounding_status: Literal["grounded", "ungrounded"]
    cited_evidence_ids: list[str] = Field(default_factory=list)
    evidence_citations: list[DeviationEvidenceCitation] = Field(default_factory=list)
    missing_evidence_items: list[MissingEvidenceItem] = Field(default_factory=list)
    target_section_id: SecId | None = None
    cross_refs: list[str] = Field(default_factory=list)
    review_state: Literal["ai_suggested_pending_review"] = "ai_suggested_pending_review"

    @model_validator(mode="after")
    def validate_grounding_invariants(self) -> "DeviationRowDraft":
        if self.grounding_status == "grounded":
            if not self.cited_evidence_ids or not self.evidence_citations:
                raise ValueError("grounded 状态必须绑定非空 cited_evidence_ids 与 evidence_citations")
            if self.deviation_type == "pending_evidence":
                raise ValueError("grounded 状态不得同时标为 pending_evidence")
            if self.missing_evidence_items:
                raise ValueError("grounded 状态不得存在未解决的 missing_evidence_items")
            if set(self.cited_evidence_ids) != {c.evidence_id for c in self.evidence_citations}:
                raise ValueError("cited_evidence_ids 必须与 evidence_citations.evidence_id 集合一致")
            if self.deviation_type == "negative_deviation" and self.claimed_compliance == ComplianceStatus.COMPLIANT:
                raise ValueError("negative_deviation 不得声明 compliant")
        else:
            if self.deviation_type in {"no_deviation", "positive_deviation"}:
                raise ValueError("ungrounded 状态严禁标为 no_deviation 或 positive_deviation")
            if self.claimed_compliance == ComplianceStatus.COMPLIANT:
                raise ValueError("ungrounded 状态严禁将 claimed_compliance 设为 compliant")
            if self.cited_evidence_ids or self.evidence_citations:
                raise ValueError("ungrounded 状态不得声明有效 cited_evidence_ids 或 evidence_citations")
            if not self.missing_evidence_items:
                raise ValueError("ungrounded 状态必须显式列出 missing_evidence_items")
            if not extract_explicit_placeholders(self.bidder_response_text):
                raise ValueError("ungrounded 状态必须在 bidder_response_text 中给出【待填写：…】缺口占位")
        return self


class DeviationTableAssistOutput(ProtocolPhase2Model):
    template_id: TplId
    template_kind: Literal["technical_deviation", "commercial_deviation"]
    preserved_columns: list[TableColumnSpec] = Field(..., min_length=2)
    preserved_footnotes: list[str] = Field(default_factory=list)
    rows: list[DeviationRowDraft] = Field(..., min_length=1)
    prompt_injection_alerts: list[str] = Field(default_factory=list)


class ConfirmedAddendumDirective(ProtocolPhase2Model):
    """Immutable per-requirement directive built by core from confirmed addendum plan."""

    req_id: ReqId
    expected_revision: int = Field(default=1, ge=1)
    addendum_source_doc_id: DocId
    addendum_source_version: str = Field(..., min_length=1, max_length=32)
    addendum_source_sha256: Sha256Hex
    unit_ids: list[str] = Field(default_factory=list)
    supersedes_source_doc_id: DocId
    supersedes_source_version: str = Field(default="v1.0", min_length=1, max_length=32)
    old_trigger_verbatim: str | None = None
    old_trigger_key: str | None = None
    confirmation_receipt_id: str = Field(default="RCPT-CONFIRMED", min_length=1, max_length=128)


class ParagraphMarkContext(ProtocolPhase2Model):
    mark_id: str = Field(..., pattern=r"^MRK-[A-Z0-9_-]{2,48}$")
    paragraph_id: str = Field(..., min_length=2, max_length=96)
    mark_type: Literal["important", "needs_edit", "needs_evidence", "note"]
    comment: str = Field(default="", max_length=500)
    status: Literal["open", "resolved"] = "open"

    @field_validator("comment")
    @classmethod
    def reject_sensitive_comment(cls, value: str) -> str:
        if _SENSITIVE_PATH_OR_SECRET_RE.search(value):
            raise ValueError("ParagraphMarkContext.comment 不得包含宿主机路径或明文凭据特征")
        return value


class ParagraphSelectionItem(ProtocolPhase2Model):
    paragraph_id: str = Field(..., min_length=2, max_length=96)
    paragraph_index: int = Field(..., ge=0)
    target_kind: ParagraphTargetKind
    target_id: str = Field(..., pattern=r"^(?:DRF|SEC|DEV)-[A-Z0-9_-]{2,48}$")
    expected_revision: int = Field(..., ge=1)
    original_text: str = Field(..., min_length=1, max_length=4000)
    writing_register: EditableWritingRegister
    is_frozen: Literal[False] = False
    is_protected_column: Literal[False] = False
    intentionally_blank: bool = False
    existing_section_refs: list[str] = Field(default_factory=list)
    existing_evidence_ids: list[str] = Field(default_factory=list)
    allowed_evidence_ids: list[str] | None = None
    linked_req_ids: list[str] = Field(default_factory=list)
    is_mandatory_clause: bool = False


class ParagraphAssistInput(ProtocolPhase2Model):
    """Frozen §12.6 / §9.2.2 input payload for `paragraph_assist(input, *, model)`."""

    project_id: str = Field(..., min_length=2, max_length=64)
    lot_id: str = Field(..., min_length=1, max_length=64)
    pack_id: PackId = "bidding"
    pack_version: SemVer = "1.0.0"
    run_id: str | None = Field(default=None, min_length=2, max_length=128)
    assist_id: str | None = Field(default=None, pattern=r"^AST-[A-Z0-9_-]{2,64}$")
    mode: ParagraphAssistMode
    target_kind: ParagraphTargetKind
    writing_register: EditableWritingRegister
    selected_paragraphs: list[ParagraphSelectionItem] = Field(..., min_length=1, max_length=5)
    user_instruction: str = Field(default="", max_length=1000)
    surrounding_before: str = Field(default="", max_length=800)
    surrounding_after: str = Field(default="", max_length=800)
    active_marks: list[ParagraphMarkContext] = Field(default_factory=list)
    allowed_evidence_ids: list[str] = Field(default_factory=list)
    evidence_whitelist: list[DeviationEvidenceWhitelistEntry] = Field(default_factory=list)
    config_projections: list[DeviationConfigProjection] = Field(default_factory=list)
    allowed_section_refs: list[str] = Field(default_factory=list)
    active_outline_sections: list[OutlineSectionNode] = Field(default_factory=list)
    outline_revision: int = Field(..., ge=1)
    preserve_existing_citations: bool = True
    preserve_existing_refs: bool = True
    allow_explicit_placeholders: bool = True
    assembled_context: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _validate_selection_and_budget(self) -> "ParagraphAssistInput":
        seen_ids: set[str] = set()
        total_chars = 0
        expected_indices = list(range(len(self.selected_paragraphs)))
        actual_indices: list[int] = []
        for item in self.selected_paragraphs:
            if item.paragraph_id in seen_ids:
                raise ValueError(f"selected_paragraphs 存在重复 paragraph_id: {item.paragraph_id}")
            seen_ids.add(item.paragraph_id)
            actual_indices.append(item.paragraph_index)
            if item.writing_register != self.writing_register:
                raise ValueError(f"MIXED_REGISTER_SELECTION: 段落 {item.paragraph_id} 语态 {item.writing_register} 与请求语态 {self.writing_register} 不一致")
            if item.target_kind != self.target_kind:
                raise ValueError(f"PARAGRAPH_SCOPE_MISMATCH: 段落 {item.paragraph_id} 类型 {item.target_kind} 与请求类型 {self.target_kind} 不一致")
            total_chars += len(item.original_text)
        if actual_indices != expected_indices:
            raise ValueError(f"PARAGRAPH_SCOPE_MISMATCH: paragraph_index 必须按 0-based 连续排序 {expected_indices}，实际 {actual_indices}")
        if total_chars > 6000:
            raise ValueError(f"SELECTION_BUDGET_EXCEEDED: 选中段落合计 {total_chars} 字符超过上限 6000 字符")
        if self.mode == "strengthen_evidence" and not self.preserve_existing_citations:
            raise ValueError("mode='strengthen_evidence' 时 preserve_existing_citations 必须为 True")
        if not self.allowed_section_refs and self.active_outline_sections:
            self.allowed_section_refs = [sec.section_id for sec in self.active_outline_sections if sec.active]
        for field_name, val in (("user_instruction", self.user_instruction), ("surrounding_before", self.surrounding_before), ("surrounding_after", self.surrounding_after)):
            if val and _SENSITIVE_PATH_OR_SECRET_RE.search(val):
                raise ValueError(f"{field_name} 不得包含宿主机路径或明文凭据特征")
        for entry in self.evidence_whitelist:
            if _SENSITIVE_PATH_OR_SECRET_RE.search(entry.citation.quote_excerpt):
                raise ValueError(f"evidence_whitelist[{entry.citation.evidence_id}] 摘要不得包含宿主机路径或明文凭据特征")
        return self


class ParagraphRevisionItem(ProtocolPhase2Model):
    paragraph_id: str = Field(..., min_length=2, max_length=96)
    suggested_text: str = Field(..., min_length=1, max_length=6000)
    grounding_status: ParagraphGroundingStatus
    cited_evidence_ids: list[str] = Field(default_factory=list)
    evidence_citations: list[DeviationEvidenceCitation] = Field(default_factory=list)
    preserved_section_refs: list[str] = Field(default_factory=list)
    added_evidence_ids: list[str] = Field(default_factory=list)
    removed_evidence_ids: list[str] = Field(default_factory=list)
    missing_evidence_items: list[MissingEvidenceItem] = Field(default_factory=list)
    change_summary: str = Field(..., min_length=4, max_length=600)


class ParagraphAssistOutput(ProtocolPhase2Model):
    """Frozen §12.6 / §9.2.3 output payload for `paragraph_assist(input, *, model)`."""

    mode: ParagraphAssistMode
    target_kind: ParagraphTargetKind
    writing_register: EditableWritingRegister
    outline_revision: int = Field(..., ge=1)
    revisions: list[ParagraphRevisionItem] = Field(..., min_length=1, max_length=5)
    suggested_text: str = Field(..., min_length=1, max_length=12000)
    cited_evidence_ids: list[str] = Field(default_factory=list)
    missing_evidence_items: list[MissingEvidenceItem] = Field(default_factory=list)
    preserved_section_refs: list[str] = Field(default_factory=list)
    change_summary: str = Field(..., min_length=4, max_length=1000)
    overall_grounding_status: ParagraphGroundingStatus
    requires_human_confirmation: Literal[True] = True
    cannot_auto_apply_reason: str | None = Field(default=None, max_length=400)


try:
    from core.contracts.ocr import OcrPageSliceMeta  # type: ignore[import-not-found]
except ImportError:
    class OcrPageSliceMeta(ProtocolPhase2Model):
        """OCR provenance for OCR extraction slices."""

        model_config = ConfigDict(extra="forbid")

        doc_id: str = Field(..., pattern=r"^DOC-[A-Z0-9_-]+$")
        physical_page_no: int = Field(..., ge=1)
        extraction_method: Literal["native_text", "ocr_vision", "manual_entry"] = "native_text"
        ocr_provider: Literal["disabled", "vision_model", "docling_http"] = "disabled"
        ocr_unverified: bool = False
        review_state: Literal["pending", "human_confirmed_ocr", "discarded"] = "pending"
        region_anchor: str | None = Field(default=None, max_length=120)
        needs_human_confirmation: bool = False
        reviewed_by: str | None = None
        reviewed_at: str | None = None

        @model_validator(mode="after")
        def enforce_ocr_unverified_invariant(self) -> "OcrPageSliceMeta":
            if self.extraction_method == "ocr_vision":
                if not self.ocr_unverified:
                    raise ValueError("OCR 视觉提取切片的 ocr_unverified=True 为永久来源属性")
                if self.review_state == "pending" and not self.needs_human_confirmation:
                    raise ValueError("未人工确认的 OCR 切片必须保持 needs_human_confirmation=True")
                if self.review_state == "human_confirmed_ocr" and not self.reviewed_by:
                    raise ValueError("human_confirmed_ocr 必须绑定具名审核人 reviewed_by")
            return self


class D18Snapshot(ProtocolPhase2Model):
    """Frozen §11.1 / §12.6 top-level envelope for `validate_d18_snapshot(snapshot)`."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal[
        "annotation", "deviation", "outline", "template", "export", "reconciliation",
        "paragraph_assist", "material_owner", "vendor_checklist", "style_rules_a",
        "style_rules_b", "excel_export", "ocr_gate", "vendor_reconciliation",
        "external_review", "whole_bid_assembly_qa",
    ]
    scope: dict[str, str]
    pack_id: PackId
    pack_version: SemVer
    outline_revision: int | None = Field(default=None, ge=1)
    release_mode: Literal["formal", "review_draft"] | None = None
    rules: list[str] = Field(default_factory=list)
    inputs: dict[str, Any] = Field(default_factory=dict)
    candidate: dict[str, Any] = Field(default_factory=dict)
    observations: dict[str, Any] = Field(default_factory=dict)

    @field_validator("scope")
    @classmethod
    def require_project_and_lot(cls, value: dict[str, str]) -> dict[str, str]:
        if not value.get("project_id") or not value.get("lot_id"):
            raise ValueError("D18Snapshot.scope 必须包含非空 project_id 与 lot_id")
        return value
