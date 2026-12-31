"""GAW V1.1 workbench contracts shared by HTTP, MCP and CLI adapters."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.models import Id, Scope

Rev = AnnotatedRev = int
Module = Literal["tender", "vendors", "deviation", "editor", "check"]
ModuleState = Literal["empty", "in_progress", "ready", "attention"]
RequirementDomain = Literal["technical", "commercial"]
ChapterClassification = Literal["technical_core", "commercial_core", "template_skip"]
ZoneId = str
TaskKind = Literal[
    "tender_ingest", "vendor_verify", "vendor_checklist", "vendor_returns_export", "vendor_pack_export",
    "deviation_compare", "deviation_export", "deviation_frame", "deviation_sync",
    "outline_generate", "chapter_draft", "chapter_draft_apply", "attachment_compose",
    "chapter_export", "assembly_build",
    "assembly_export", "editor_save", "rewrite_suggest", "rewrite_apply",
    "rewrite_undo", "review_ingest", "bid_review", "review_export",
    "chapter_import", "review_checklist_export", "review_docx_sanitize",
]
TaskState = Literal["queued", "running", "completed", "failed", "superseded", "cancelled"]
RequirementLevel = Literal["star_disqualify", "triangle_key", "scoring", "normal"]
OverrideAction = Literal["replace_ai_text", "replace_existing_version", "qualify_risky_vendor_material", "export_deviation_with_pending"]


class WorkbenchModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SourceRef(WorkbenchModel):
    source_doc_id: Id
    version: int = Field(ge=1)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class ScaledRect(WorkbenchModel):
    page: int = Field(ge=1)
    x1: float = Field(ge=0)
    y1: float = Field(ge=0)
    x2: float = Field(gt=0)
    y2: float = Field(gt=0)
    width: float = Field(gt=0)
    height: float = Field(gt=0)

    @model_validator(mode="after")
    def bounds(self) -> ScaledRect:
        if self.x1 >= self.x2 or self.y1 >= self.y2:
            raise ValueError("矩形坐标必须满足 x1 < x2 且 y1 < y2")
        if self.x2 > self.width + 1e-3 or self.y2 > self.height + 1e-3:
            raise ValueError("矩形坐标不得超出页面宽高")
        return self


class Anchor(WorkbenchModel):
    preview_id: Id
    page: int | None = Field(default=None, ge=1)
    method: Literal["l1_text", "l2_table", "l3_ocr", "l4_page", "unlocated"]
    rects: list[ScaledRect] = Field(default_factory=list)
    source_quote: str | None = None
    hint: str | None = None


class Notice(WorkbenchModel):
    code: Literal["SANITIZED_ACTIVE_CONTENT"] = "SANITIZED_ACTIVE_CONTENT"
    blocking: Literal[False] = False
    removed: list[Literal["macro", "activex", "embedded_active", "external_link", "unsafe_field"]]
    message: str
    user_message_zh: str | None = None


class Preview(WorkbenchModel):
    preview_id: Id
    source_ref: SourceRef | None = None
    artifact_id: Id | None = None
    content_url: str
    page_count: int = Field(ge=1)
    image_url: str | None = None


class Requirement(WorkbenchModel):
    req_id: Id
    revision: int = Field(ge=1)
    requirement_level: RequirementLevel
    original_marker: str | None = None
    clause_label: str | None = None
    title: str
    source_quote: str
    score_points: float | None = Field(default=None, ge=0)
    source_ref: SourceRef
    anchors: list[Anchor] = Field(default_factory=list)
    level_needs_review: bool = False
    default_collapsed: bool = False
    party_role_verbatim: str = "bidder"
    softener_terms: list[str] = Field(default_factory=list)
    change: Literal["added", "modified", "withdrawn", "unchanged"] = "unchanged"
    affected: list[dict[str, Any]] = Field(default_factory=list)
    section_path: str | None = None
    owner: Literal["vendor", "bidder", "business"] | None = None
    delivery_stage: Literal["bid_submission", "post_award", "both"] | None = None
    requires_vendor_seal: bool | None = None
    hidden_commercial_item: bool | None = None
    anchor_locator: dict[str, Any] | None = None
    evidence_spans: list[dict[str, Any]] = Field(default_factory=list)
    chapter_id: str | None = None
    chapter_path: str | None = None
    requirement_domain: RequirementDomain = "technical"
    product_group: str | None = None
    vendor_scope: Literal["product", "common_vendor"] | None = None
    material_kind: str | None = None
    source_order: int | None = Field(default=None, ge=0)
    domain_needs_review: bool = False


class ModuleView(WorkbenchModel):
    module: Module
    state: ModuleState
    ready_count: int = Field(ge=0)
    total_count: int = Field(ge=0)
    pending_count: int = Field(ge=0)
    href: str


class PendingItem(WorkbenchModel):
    kind: Literal["missing_vendor", "addendum_impact", "review_risk", "module_gap"]
    count: int = Field(ge=0)
    label: str
    href: str


class AssemblyRef(WorkbenchModel):
    assembly_id: Id
    version_no: int = Field(ge=0)
    revision: int = Field(ge=1)


class DashboardLot(WorkbenchModel):
    lot_id: Id
    lot_name: str
    deadline_at: datetime | None = None
    remaining_seconds: int | None = None
    modules: list[ModuleView] = Field(min_length=5, max_length=5)
    bottleneck: PendingItem | None = None
    pending_items: list[PendingItem] = Field(default_factory=list)
    vendor_missing_count: int = Field(default=0, ge=0)
    unhandled_addenda_count: int = Field(default=0, ge=0)
    current_assembly: AssemblyRef | None = None
    clarification_deadline: datetime | None = None
    bid_deadline: datetime | None = None
    deadline_revision: int = 0
    timeline_has_conflicts: bool = False
    server_time: datetime | None = None
    resume: dict[str, Any]


class DashboardProject(WorkbenchModel):
    project_id: Id
    name: str
    lots: list[DashboardLot]
    default_lot_id: Id | None = None
    resume_href: str


class DashboardPage(WorkbenchModel):
    items: list[DashboardProject]
    next_cursor: Id | None = None
    server_time: datetime


class ZoneLock(WorkbenchModel):
    zone_id: ZoneId
    task_id: Id
    state: Literal["queued", "running"]
    progress: Progress | None = None


class WorkbenchView(WorkbenchModel):
    scope: Scope
    lot: DashboardLot
    baseline_revision: int = Field(ge=0)
    server_time: datetime | None = None
    locks: list[ZoneLock] = Field(default_factory=list)
    temporary: bool = False
    expires_at: datetime | None = None


class DeadlineBody(WorkbenchModel):
    deadline_at: datetime | None
    expected_revision: int = Field(ge=0)
    operation_key: Id


class DeadlineView(WorkbenchModel):
    deadline_at: datetime | None
    revision: int = Field(ge=1)


class ResumeBody(WorkbenchModel):
    module: Module
    entity_id: Id | None = None
    operation_key: Id


class ResumeView(WorkbenchModel):
    module: Module
    entity_id: Id | None = None
    href: str


class QuickWorkspaceBody(WorkbenchModel):
    purpose: Literal["vendor_checklist", "bid_review"]
    operation_key: Id


class QuickWorkspaceView(WorkbenchModel):
    scope: Scope
    expires_at: datetime
    href: str


class PromoteBody(WorkbenchModel):
    name: str = Field(min_length=1, max_length=120)
    deadline_at: datetime | None = None
    operation_key: Id


class PromoteView(WorkbenchModel):
    scope: Scope
    href: str


class TaskSubject(WorkbenchModel):
    type: str
    id: Id


class TaskReceipt(WorkbenchModel):
    task_id: Id
    scope: Scope
    kind: TaskKind
    state: TaskState
    revision: int = Field(ge=1)
    zone_id: ZoneId
    status_url: str
    events_url: str
    subject: TaskSubject | None = None
    report_id: Id | None = None
    warnings: list[dict[str, Any]] = Field(default_factory=list)
    human_locked_blocks: list[str] | None = None
    locked_skipped: int | None = None
    fallback_mode: str | None = None
    fallback_label: str | None = None


class Progress(WorkbenchModel):
    stage: Literal["queued", "sanitizing", "converting", "parsing", "extracting", "classifying",
                   "anchoring", "verifying", "composing", "checking", "exporting", "publishing"]
    stage_label: str
    current_page: int | None = None
    total_pages: int | None = None
    percent: int | None = Field(default=None, ge=0, le=100)
    progress_pct: int | None = Field(default=None, ge=0, le=100)
    elapsed_ms: int = Field(ge=0)
    eta_seconds: int | None = None
    identified_star_count: int | None = None
    completed_batches: int | None = Field(default=None, ge=0)
    total_batches: int | None = Field(default=None, ge=0)
    completed_slices: int | None = Field(default=None, ge=0)
    total_slices: int | None = Field(default=None, ge=0)
    covered_slices: int | None = Field(default=None, ge=0)
    covered_chars: int | None = Field(default=None, ge=0)
    total_chars: int | None = Field(default=None, ge=0)
    visual_checked: int | None = Field(default=None, ge=0)
    visual_total: int | None = Field(default=None, ge=0)
    message: str


class UserError(WorkbenchModel):
    code: Id
    message: str
    retryable: bool
    field: str | None = None
    request_id: str | None = None
    user_title: str
    user_reason: str
    user_next_step: str
    what: str | None = None
    reason: str | None = None
    action: dict[str, Any] | None = None
    technical_detail: dict[str, Any] | None = None
    details: dict[str, Any] | None = None


class TaskResult(WorkbenchModel):
    source_doc_id: Id | None = None
    source_ref: SourceRef | None = None
    companion_source_ref: SourceRef | None = None
    preview_id: Id | None = None
    preview: Preview | None = None
    addendum_id: Id | None = None
    addendum_changes: int | None = None
    batch_id: Id | None = None
    file_id: Id | None = None
    import_id: Id | None = None
    import_revision: int | None = None
    assembly_id: Id | None = None
    revision: int | None = None
    document_revision: int | None = None
    deviation_revision: int | None = None
    suggestion_id: Id | None = None
    report_id: Id | None = None
    report_revision: int | None = None
    module_id: Id | None = None
    module_revision: int | None = None
    import_warnings: list[dict[str, Any]] = Field(default_factory=list)
    format: str | None = None
    output_sha256: str | None = None
    sanitization_counts: dict[str, int] = Field(default_factory=dict)
    active_content_removed: int | None = None
    artifact_id: Id | None = None
    sanitization_notice: Notice | None = None
    cleaning: dict[str, Any] | None = None
    warnings: list[dict[str, Any]] = Field(default_factory=list)
    invocation_log_ids: list[Id] = Field(default_factory=list)
    verified_file_ids: list[Id] = Field(default_factory=list)
    failed_file_ids: list[Id] = Field(default_factory=list)
    failures: list[dict[str, Any]] = Field(default_factory=list)
    batch_state: str | None = None
    failed_rows: list[dict[str, Any]] = Field(default_factory=list)
    stale_row_ids: list[Id] = Field(default_factory=list)
    proposal_digest: str | None = None
    proposals: list[dict[str, Any]] = Field(default_factory=list)
    applied_count: int | None = None
    kept_diff_ids: list[Id] = Field(default_factory=list)
    remaining_count: int | None = None
    restored_row_ids: list[Id] = Field(default_factory=list)
    missing_fields: list[dict[str, Any]] = Field(default_factory=list)
    frame_mode: str | None = None
    created_count: int | None = None
    updated_count: int | None = None
    synced_row_ids: list[Id] = Field(default_factory=list)
    pending: list[dict[str, Any]] = Field(default_factory=list)
    failed_batches: list[dict[str, Any]] = Field(default_factory=list)
    deleted_batch_id: Id | None = None
    deleted_count: int | None = None
    restored_count: int | None = None
    merged_row_id: Id | None = None
    row: dict[str, Any] | None = None
    changed: list[dict[str, Any]] = Field(default_factory=list)
    export_format: str | None = None
    export_style: str | None = None
    outline_candidate: dict[str, Any] | None = None
    chapter_candidate: dict[str, Any] | None = None
    attachment_result: dict[str, Any] | None = None
    reference_artifact_id: Id | None = None
    fallback_mode: str | None = None
    fallback_label: str | None = None


class TaskView(TaskReceipt):
    progress: Progress | None = None
    result: TaskResult | None = None
    error: UserError | None = None
    created_at: datetime
    updated_at: datetime


class TaskEvent(WorkbenchModel):
    event_id: Id
    task_id: Id
    scope: Scope
    zone_id: ZoneId
    revision: int = Field(ge=1)
    occurred_at: datetime
    type: Literal["state", "progress", "notice"]
    state: TaskState
    progress: Progress | None = None
    notice: Notice | None = None
    error: dict[str, Any] | None = None


class TaskPage(WorkbenchModel):
    items: list[TaskView]
    next_cursor: Id | None = None


class Risk(WorkbenchModel):
    code: Id
    summary: str
    requirement_id: Id | None = None
    anchors: list[Anchor] = Field(default_factory=list)


class OverrideChallenge(WorkbenchModel):
    challenge_id: Id
    action: OverrideAction
    target_type: str
    target_id: Id
    target_revision: int = Field(ge=1)
    risk_summary: str
    risks: list[Risk] = Field(default_factory=list)
    statement_text: str
    statement_version: Literal["v1.1"] = "v1.1"
    expires_at: datetime


class Confirmation(WorkbenchModel):
    challenge_id: Id
    acknowledged: Literal[True]
    note: str | None = Field(default=None, max_length=2000)


class OverrideReceipt(WorkbenchModel):
    audit_id: Id
    scope: Scope
    occurred_at: datetime
    operator: str
    approver: str
    action: OverrideAction
    target_type: str
    target_id: Id
    target_revision: int = Field(ge=1)
    risk_summary: str
    statement_text: str
    statement_version: Literal["v1.1"] = "v1.1"
    acknowledged: Literal[True] = True
    note: str = ""
    sequence: int = Field(ge=1)
    prev_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    entry_hash: str = Field(pattern=r"^[a-f0-9]{64}$")


class OverrideAuditPage(WorkbenchModel):
    items: list[OverrideReceipt]
    next_cursor: Id | None = None


class CopilotActionMeta(WorkbenchModel):
    action: Literal["vendor_classify", "vendor_verify", "vendor_returns", "deviation_patch", "assembly_build"]
    input_schema_id: str
    effect: Literal["read", "proposal", "write"]
    confirmation: Literal["never", "conditional"]
    required_scopes: list[Literal["lot.read", "lot.mutate", "workflow.run"]]
    execution: Literal["disabled"] = "disabled"


class CopilotQuickCommand(WorkbenchModel):
    id: Literal["gap_and_overpromise", "draft_section_prose",
                "review_paragraph_redlines", "audit_vendor_and_reject"]
    label: str
    description: str
    required_context: list[Literal["chapter", "selection", "vendor_id"]] = Field(default_factory=list)
    execution: Literal["read_only"] = "read_only"


class CopilotCapabilities(WorkbenchModel):
    enabled: Literal[True] = True
    phase: Literal["v1.2"] = "v1.2"
    scope: Scope
    actions: list[CopilotActionMeta] = Field(min_length=5, max_length=5)
    quick_commands: list[CopilotQuickCommand] = Field(min_length=4, max_length=4)


class CopilotChapterContext(WorkbenchModel):
    module_id: Id
    revision: int = Field(ge=1)
    selection: dict[str, int] | None = None


class CopilotContext(WorkbenchModel):
    tab: Literal["tender", "vendors", "deviation", "editor", "check"]
    chapter: CopilotChapterContext | None = None
    vendor_id: Id | None = None
    source_ref: SourceRef | None = None
    report_id: Id | None = None


class CopilotChatBody(WorkbenchModel):
    session_id: Id | None = None
    client_message_id: str = Field(min_length=1, max_length=128)
    message: str = Field(min_length=1, max_length=4000)
    quick_command_id: Literal["gap_and_overpromise", "draft_section_prose",
                              "review_paragraph_redlines", "audit_vendor_and_reject"] | None = None
    context: CopilotContext = Field(default_factory=lambda: CopilotContext(tab="check"))
    bypass_cache: bool = False


class CopilotSession(WorkbenchModel):
    session_id: Id
    title: str
    created_at: str
    updated_at: str


class CopilotSessionPage(WorkbenchModel):
    items: list[CopilotSession]
    next_cursor: str | None = None


class CopilotMessageView(WorkbenchModel):
    message_id: Id
    role: Literal["user", "assistant"]
    state: Literal["pending", "streaming", "complete", "interrupted", "failed"]
    text: str
    citations: list[dict[str, Any]] = Field(default_factory=list)
    draft_suggestions: list[dict[str, Any]] = Field(default_factory=list)
    created_at: str


class CopilotSessionView(WorkbenchModel):
    session: CopilotSession
    messages: list[CopilotMessageView]
    next_cursor: str | None = None


class ModelStatus(WorkbenchModel):
    slot: Literal["tender_parse", "vendor_verify", "deviation", "draft_rewrite", "bid_review", "copilot"]
    effective_slot: str | None = None
    effective_model_name: str | None = None
    status: Literal["ready", "unassigned", "unavailable"]
    settings_revision: int = Field(ge=0)


ZoneLock.model_rebuild()
TaskView.model_rebuild()
