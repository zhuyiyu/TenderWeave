"""Phase 2 DTOs: persistent tasks, sessions, uploads, artifacts, assets and Pack UI projection."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from core.models import Id, Scope
from core.packs.manifest import SafePackCatalogItem

TaskKind = Literal[
    "start", "rerun", "export", "annotation_recognition", "template_extract",
    "deviation_assist", "reconcile", "paragraph_assist",
    "phase2b_ingest", "media_render", "ocr_extract", "vendor_reconciliation",
    "external_technical_review", "whole_bid_assembly_qa",
]
TaskState = Literal[
    "queued", "running", "waiting_review", "returned", "completed", "failed", "superseded"
]


class Phase2Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SubmitTask(Phase2Model):
    kind: TaskKind
    operation_key: Id
    plan_id: str | None = None
    callback_id: str | None = None
    export_profile_id: str | None = None
    source_run_id: str | None = None
    source_revision: int | None = Field(default=None, ge=1)
    payload: dict[str, Any] | None = None


class ApprovalRef(Phase2Model):
    checkpoint_id: str
    revision: int = Field(ge=1)
    stage_num: int = Field(ge=1)
    gate_type: str
    can_approve: bool = False
    blocking_findings: list[dict[str, Any]] = Field(default_factory=list)
    allowed_return_stages: list[int] = Field(default_factory=list)


class TaskView(Phase2Model):
    scope: Scope
    task_id: str
    kind: TaskKind
    state: TaskState
    revision: int = Field(ge=1)
    pack_id: str
    pack_version: str
    operation_key: str | None = None
    run_id: str | None = None
    plan_id: str | None = None
    stage_num: int | None = None
    approval: ApprovalRef | None = None
    result_id: str | None = None
    export_profile_id: str | None = None
    source_run_id: str | None = None
    source_revision: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    updated_at: datetime


class TaskQuery(Phase2Model):
    scope: Scope
    task_id: Id


class TaskListQuery(Phase2Model):
    scope: Scope
    state: TaskState | None = None
    limit: int = Field(default=50, ge=1, le=200)


class TaskEvent(Phase2Model):
    scope: Scope
    task_id: str
    event_id: str
    revision: int = Field(ge=1)
    event_type: str
    state: str
    occurred_at: datetime
    details: dict[str, Any] = Field(default_factory=dict)


class TaskEventPage(Phase2Model):
    items: list[TaskEvent]


class DecisionRequest(Phase2Model):
    checkpoint_id: str
    expected_revision: int = Field(ge=1)
    operation_key: Id
    action: Literal["approve", "return"]
    reason: str = Field(default="", max_length=2000)
    return_stage: int | None = Field(default=None, ge=1)


class TaskDecisionReceipt(Phase2Model):
    scope: Scope
    task_id: str
    decision_id: str
    checkpoint_id: str
    decision_state: Literal["recorded", "applied"]
    task_revision: int


class TaskClaim(Phase2Model):
    scope: Scope
    owner_epoch: int | None = None


class TaskClaimResult(Phase2Model):
    task: TaskView | None = None
    owner_epoch: int


# ---------------------------------------------------------------------------
# Sources / uploads / artifacts / assets / placeholders


class UploadIntent(Phase2Model):
    scope: Scope
    original_filename: str = Field(min_length=1, max_length=255)
    content_type: str = Field(default="application/octet-stream", max_length=128)
    expected_size: int | None = Field(default=None, ge=0)
    operation_key: Id


class UploadView(Phase2Model):
    scope: Scope
    upload_id: str
    state: str
    original_filename: str
    content_type: str
    size_bytes: int
    sha256: str | None = None
    source_doc_id: str | None = None
    error_code: str | None = None
    updated_at: datetime


class ParsedUnit(Phase2Model):
    page_or_section: str
    raw_text: str
    ordinal: int = Field(ge=1)
    meta: dict[str, Any] = Field(default_factory=dict)


class ParseIssue(Phase2Model):
    code: str
    detail: str
    blocking: bool = False


class ParseResult(Phase2Model):
    filename: str
    content_type: str
    size_bytes: int
    sha256: str
    units: list[ParsedUnit]
    issues: list[ParseIssue] = Field(default_factory=list)
    needs_manual_review: bool = False
    sanitization_notice: dict[str, Any] | None = None


class ArtifactView(Phase2Model):
    scope: Scope
    artifact_id: str
    state: str
    source_run_id: str
    source_revision: int
    pack_id: str
    pack_version: str
    sha256: str
    size_bytes: int
    content_type: str
    storage_key: str
    artifact_role: str = "document"
    export_group_id: str | None = None
    created_at: datetime


class AssetCreate(Phase2Model):
    scope: Scope
    asset_id: str | None = None
    asset_type: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=200)
    version: str = Field(min_length=1, max_length=80)
    valid_from: str | None = None
    valid_until: str | None = None
    covered_models: list[str] = Field(default_factory=list)
    source_doc_id: str | None = None
    ext_json: dict[str, Any] = Field(default_factory=dict)
    operation_key: Id


class AssetView(Phase2Model):
    scope: Scope
    asset_id: str
    asset_type: str
    name: str
    version: str
    valid_from: str | None = None
    valid_until: str | None = None
    covered_models: list[str] = Field(default_factory=list)
    source_doc_id: str | None = None
    state: str
    revision: int
    updated_at: datetime


class PlaceholderView(Phase2Model):
    scope: Scope
    placeholder_id: str
    item_id: str
    field_id: str
    label: str
    value: str | None = None
    state: str
    revision: int


class BatchFillItem(Phase2Model):
    placeholder_id: str
    field_id: str
    expected_revision: int = Field(ge=1)
    operation_key: Id
    value: str = Field(min_length=1, max_length=5000)
    source: str = Field(default="manual", max_length=200)


class BatchFillRequest(Phase2Model):
    scope: Scope
    items: list[BatchFillItem] = Field(min_length=1)


class BatchFillResultItem(Phase2Model):
    placeholder_id: str
    ok: bool
    revision: int | None = None
    code: str | None = None
    message: str | None = None


class BatchFillResult(Phase2Model):
    items: list[BatchFillResultItem]


class SectionRewriteRequest(Phase2Model):
    scope: Scope
    draft_id: str
    expected_revision: int = Field(ge=1)
    operation_key: Id
    section_path: str = Field(min_length=1, max_length=200)
    target_section_no: str = Field(min_length=1, max_length=40)
    new_text: str = Field(min_length=1, max_length=20000)


class PackStageCatalog(Phase2Model):
    stage_num: int
    stage_id: str
    title: str
    gate_type: str


PackCatalogItem = SafePackCatalogItem


class PackCatalogPage(Phase2Model):
    items: list[SafePackCatalogItem]
