"""Public DTOs for the core application layer.

All request/response models are pure Pydantic so that Phase 2 MCP/FastAPI
adapters can reuse them without importing framework objects (D003/D006).
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from core.errors import ScopeDeniedError

Id = Annotated[
    str,
    StringConstraints(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"),
]
DocId = Annotated[
    str,
    StringConstraints(min_length=3, max_length=64, pattern=r"^DOC-[A-Z0-9_-]+$"),
]
RuleCode = str

Status = Literal[
    "pending",
    "candidate",
    "approved",
    "returned",
    "stale_needs_recheck",
    "retired",
]
RunStatus = Literal[
    "queued",
    "running",
    "waiting_review",
    "returned",
    "completed",
    "superseded",
    "failed",
]
SourceKind = Literal["procurement", "addendum", "response", "reference"]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Scope(Model):
    project_id: Id
    lot_id: Id
    org_id: str = Field(default="default", min_length=1, max_length=128)

    def model_dump(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        # Default-tenant compatibility: legacy tool schemas accept project/lot keys only.
        if self.org_id == "default" and "exclude" not in kwargs:
            kwargs["exclude"] = {"org_id"}
        return super().model_dump(*args, **kwargs)

    def key(self) -> str:
        return f"{self.project_id}:{self.lot_id}"


class ActorContext(Model):
    """Trusted identity assembled by an adapter, never by model output."""

    operator: str = Field(default="local_user", min_length=1, max_length=128)
    approver: str | None = Field(default=None, min_length=1, max_length=128)
    request_id: str = Field(default="local", min_length=1, max_length=128)

    org_id: str = Field(default="default", min_length=1, max_length=128)
    delegated_by: str | None = Field(default=None, min_length=1, max_length=128)
    actor_type: Literal["human", "agent", "service", "worker"] = "human"

    @property
    def can_approve(self) -> bool:
        return self.actor_type == "human" and bool(self.approver) and self.request_id != "mcp"

    def approver_id(self) -> str:
        if not self.can_approve or not self.approver:
            raise ScopeDeniedError("人工审批需要通过受信入口认证的具名自然人", field="approver")
        return self.approver


class PageCursor(Model):
    limit: int = Field(default=50, ge=1, le=500)
    cursor: str | None = None


# ---------------------------------------------------------------------------
# Project / lot


class CreateProject(Model):
    project_id: Id
    name: str = Field(min_length=1, max_length=200)
    pack_id: str = Field(default="bidding", pattern=r"^[a-z0-9_-]+$")
    lot_id: Id = "LOT-01"
    lot_name: str = Field(default="默认标包", min_length=1, max_length=200)


class ProjectView(Model):
    project_id: str
    name: str
    pack_id: str
    pack_version: str
    operator: str
    created_at: datetime


class ListProjects(Model):
    limit: int = Field(default=100, ge=1, le=500)
    cursor: str | None = None


class ProjectPage(Model):
    items: list[ProjectView]
    next_cursor: str | None = None


class CreateLot(Model):
    project_id: Id
    lot_id: Id
    name: str = Field(min_length=1, max_length=200)
    ext_json: dict[str, Any] = Field(default_factory=dict)


class LotView(Model):
    project_id: str
    lot_id: str
    name: str
    ext_json: dict[str, Any]


class ListLots(Model):
    project_id: Id
    limit: int = Field(default=100, ge=1, le=500)


class LotPage(Model):
    items: list[LotView]
    next_cursor: str | None = None


# ---------------------------------------------------------------------------
# Sources and search


class RegisterSource(Model):
    scope: Scope
    operation_key: Id
    source_doc_id: DocId
    source_key: str = Field(min_length=1, max_length=80)
    version: int = Field(ge=1)
    version_label: str = Field(min_length=1, max_length=80)
    source_kind: SourceKind
    relative_path: str = Field(min_length=1, max_length=400)
    origin_label: str = Field(min_length=1, max_length=200)
    ext_json: dict[str, Any] = Field(default_factory=dict)


class SourceView(Model):
    project_id: str
    lot_id: str
    source_doc_id: str
    source_key: str
    version: int
    version_label: str
    source_kind: str
    source_role: str = "reference"
    relative_path: str
    origin_label: str
    sha256: str
    ingest_state: str
    supersedes_source_doc_id: str | None
    unit_count: int
    ext_json: dict[str, Any]
    created_at: datetime


class SourceSearch(Model):
    scope: Scope
    query: str = Field(min_length=1, max_length=200)
    source_doc_id: str | None = None
    include_history: bool = False
    limit: int = Field(default=20, ge=1, le=100)
    cursor: str | None = None


class SourceHit(Model):
    unit_id: int
    source_doc_id: str
    version: int
    version_label: str
    source_kind: str
    page_or_section: str
    excerpt: str
    origin_label: str
    score: int = 0


class SourceHitPage(Model):
    items: list[SourceHit]
    next_cursor: str | None = None


# ---------------------------------------------------------------------------
# Ledger / evidence


class LedgerQuery(Model):
    scope: Scope
    item_kind: str | None = None
    item_id: str | None = None
    status: Status | None = None
    stage: int | None = Field(default=None, ge=1)
    include_history: bool = False
    limit: int = Field(default=100, ge=1, le=500)
    cursor: str | None = None


class LedgerItemView(Model):
    project_id: str
    lot_id: str
    item_id: str
    revision: int
    item_kind: str
    stage: int
    is_current: bool
    status: str
    verification_status: str | None = None
    source_doc_id: str | None = None
    source_unit_id: int | None = None
    evidence_id: str | None = None
    operator: str
    approver: str | None = None
    approved_at: datetime | None = None
    pack_id: str
    pack_version: str
    body: dict[str, Any]
    ext: dict[str, Any]
    created_at: datetime


class LedgerPage(Model):
    items: list[LedgerItemView]
    next_cursor: str | None = None


class ExportLedger(Model):
    scope: Scope
    out_path: str = Field(min_length=1, max_length=400)
    include_history: bool = False
    operation_key: Id | None = None


class ExportResult(Model):
    scope: Scope
    relative_path: str
    item_count: int
    sha256: str


class RegisterEvidence(Model):
    scope: Scope
    operation_key: Id
    evidence_id: str = Field(pattern=r"^EVID-\d{3,}$")
    source_doc_id: DocId
    page_or_section: str = Field(min_length=1, max_length=120)
    source_quote: str = Field(min_length=6, max_length=500)
    locator_json: dict[str, Any] = Field(default_factory=dict)


class EvidenceView(Model):
    project_id: str
    lot_id: str
    evidence_id: str
    source_doc_id: str
    unit_id: int
    page_or_section: str
    source_quote: str
    sha256_verified: bool
    locator_json: dict[str, Any]
    created_at: datetime


# ---------------------------------------------------------------------------
# Checks


class CheckRequest(Model):
    scope: Scope
    stage: int | None = Field(default=None, ge=1)
    item_ids: list[str] = Field(default_factory=list)


class Finding(Model):
    rule_id: RuleCode
    severity: Literal["blocker", "human_decision_required", "improvement"]
    blocking: bool
    target_id: str
    code: str
    message: str
    source_doc_id: str | None = None
    page_or_section: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class CheckReport(Model):
    scope: Scope
    stage: int | None = None
    findings: list[Finding]
    rule_results: dict[str, bool] = Field(default_factory=dict)

    @property
    def blocking_findings(self) -> list[Finding]:
        return [f for f in self.findings if f.blocking]

    @property
    def blocker_count(self) -> int:
        return len(self.blocking_findings)

    def rule_passed(self, rule_id: str) -> bool:
        return self.rule_results.get(rule_id, True)

    def can_release(self) -> bool:
        return self.blocker_count == 0


# ---------------------------------------------------------------------------
# Addendum / rerun


class AddendumTarget(Model):
    req_id: str = Field(pattern=r"^REQ-\d{3,}$")
    expected_revision: int = Field(ge=1)
    unit_ids: list[str] = Field(min_length=1, max_length=100)


class ConfirmAddendum(Model):
    scope: Scope
    operation_key: Id
    addendum_source_doc_id: DocId
    target_req_ids: list[str] = Field(min_length=1)
    reason: str = Field(min_length=2, max_length=500)
    addendum_source_version: str | None = Field(default=None, max_length=80)
    addendum_source_sha256: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$"
    )
    targets: list[AddendumTarget] = Field(default_factory=list, max_length=100)


class RerunPlanItem(Model):
    stage: int
    item_id: str
    expected_revision: int | None
    action: Literal["refresh", "create", "retire"]


class RerunPlanView(Model):
    scope: Scope
    plan_id: str
    cause_source_doc_id: str
    earliest_stage: int
    affected: list[RerunPlanItem]
    created_at: datetime


class RerunWorkflow(Model):
    scope: Scope
    operation_key: Id
    plan_id: str | None = None
    from_run_id: str | None = None
    start_stage: int | None = Field(default=None, ge=1, le=20)


# ---------------------------------------------------------------------------
# Workflow


class StartWorkflow(Model):
    scope: Scope
    operation_key: Id


class WorkflowQuery(Model):
    scope: Scope
    run_id: str | None = None


class PendingCheckpoint(Model):
    checkpoint_id: str
    stage: int
    checkpoint_code: str
    status: str
    revision: int
    interrupt_id: str | None = None
    summary: str = ""
    can_approve: bool = False
    blocking_findings: list[Finding] = Field(default_factory=list)


class WorkflowView(Model):
    scope: Scope
    run_id: str
    status: RunStatus
    current_stage: int | None
    active_gate_id: str | None = None
    plan_id: str | None = None
    rerun_mode: str = "full"
    pending: PendingCheckpoint | None = None
    blocking_findings: list[Finding] = Field(default_factory=list)
    created_at: datetime


class DecideCheckpoint(Model):
    scope: Scope
    run_id: str
    checkpoint_id: str
    expected_revision: int = Field(ge=1)
    operation_key: Id
    action: Literal["approve", "return"]
    reason: str = ""
    return_stage: int | None = Field(default=None, ge=1, le=20)
    confirmed_addendum_ids: list[str] = Field(default_factory=list)
    accepted_risk_ids: list[str] = Field(default_factory=list)


class DecisionReceipt(Model):
    scope: Scope
    run_id: str
    checkpoint_id: str
    decision_id: str
    decision_state: Literal["recorded", "applied"]
    action: Literal["approve", "return"]


class ResumeWorkflow(Model):
    scope: Scope
    run_id: str
    operation_key: Id


# ---------------------------------------------------------------------------
# General free mode


class GeneralTurn(Model):
    message: str = Field(min_length=1, max_length=20000)
    skill_names: list[str] = Field(default_factory=list)
    model_name: str | None = None
    session_id: str | None = Field(default=None, max_length=64)


class GeneralResponse(Model):
    mode: Literal["free"] = "free"
    pack_id: str
    pack_version: str
    loaded_skills: list[str] = Field(default_factory=list)
    prompt_injection_alerts: list[str] = Field(default_factory=list)
    output: dict[str, Any]


# ---------------------------------------------------------------------------
# Internal helper views used by services/tests


class GateDecision(Model):
    """Runtime-only pointer consumed by LangGraph `interrupt`."""

    checkpoint_id: str = Field(min_length=1, max_length=64)
    decision_id: str = Field(min_length=1, max_length=64)


class StageAttemptView(Model):
    run_id: str
    stage: int
    attempt: int
    input_digest: str
    committed_at: datetime


class OriginalReadResult(Model):
    sha256: str
    size: int
    data: bytes = Field(repr=False, exclude=True)
    relative_path: str
    lot_id: str


__all__ = [
    "ActorContext",
    "CheckReport",
    "CheckRequest",
    "ConfirmAddendum",
    "CreateLot",
    "CreateProject",
    "DecisionReceipt",
    "DecideCheckpoint",
    "EvidenceView",
    "Finding",
    "GateDecision",
    "GeneralResponse",
    "GeneralTurn",
    "LedgerItemView",
    "LedgerPage",
    "LedgerQuery",
    "ListLots",
    "ListProjects",
    "LotPage",
    "LotView",
    "PendingCheckpoint",
    "ProjectPage",
    "ProjectView",
    "RegisterEvidence",
    "RegisterSource",
    "RerunPlanItem",
    "RerunPlanView",
    "RerunWorkflow",
    "ResumeWorkflow",
    "Scope",
    "SourceHit",
    "SourceHitPage",
    "SourceSearch",
    "SourceView",
    "StartWorkflow",
    "WorkflowQuery",
    "WorkflowView",
]
