"""Wave 3.5 HITL gap-question and decision-apply contracts."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import Field, model_validator

from core.contracts.workbench import WorkbenchModel
from core.models import Id

GAP_DECISIONS_SCHEMA_VERSION = "gaw_gap_decisions_v1"
GapCategory = Literal["vendor_evidence", "commercial_commitment", "deviation_strategy"]
GapStatus = Literal["open", "answered", "deferred_placeholder", "applied", "superseded"]
GapSeverity = Literal["blocker", "high", "normal"]


class GapQuestionView(WorkbenchModel):
    gap_id: str = Field(pattern=r"^GAP-[0-9A-F]{8}$")
    category: GapCategory
    severity: GapSeverity
    status: GapStatus
    title: str = Field(min_length=1, max_length=40)
    question: str = Field(min_length=1, max_length=500)
    suggested_options: list[str] = Field(default_factory=list, max_length=12)
    req_id: str | None = None
    module_id: str
    block_id: str
    target_snippet: str = Field(default="", max_length=240)
    answer_text: str | None = Field(default=None, max_length=500)
    structured_answer: dict[str, Any] = Field(default_factory=dict)
    defer_reason: str | None = Field(default=None, max_length=500)
    applied_document_revision: int | None = None
    version: int = Field(ge=1)
    created_by: str
    updated_by: str
    created_at: str
    updated_at: str


class GapSummary(WorkbenchModel):
    open: int = 0
    answered: int = 0
    deferred_placeholder: int = 0
    applied: int = 0
    superseded: int = 0


class GapListResponse(WorkbenchModel):
    items: list[GapQuestionView] = Field(default_factory=list)
    summary: GapSummary = Field(default_factory=GapSummary)
    document_revision: int = Field(ge=0)


class GapSyncBody(WorkbenchModel):
    operation_key: Id
    module_ids: list[str] | None = Field(default=None, max_length=200)


class GapSyncResponse(WorkbenchModel):
    created_count: int = 0
    reused_count: int = 0
    superseded_count: int = 0
    items: list[GapQuestionView] = Field(default_factory=list)


class GapExportResponse(WorkbenchModel):
    format: Literal["json", "markdown"] = "json"
    content: str | None = None
    items: list[GapQuestionView] = Field(default_factory=list)
    exported_at: str


class GapDecisionBody(WorkbenchModel):
    operation_key: Id
    expected_version: int = Field(ge=1)
    action: Literal["answer", "defer"]
    answer_text: str | None = Field(default=None, max_length=500)
    structured_answer: dict[str, Any] = Field(default_factory=dict)
    defer_reason: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def validate_decision(self) -> GapDecisionBody:
        if (self.action == "answer" and not (self.answer_text or "").strip()
                and not self.structured_answer):
            raise ValueError("answer 操作必须提供 answer_text 或 structured_answer")
        if self.action == "defer" and not (self.defer_reason or "").strip():
            raise ValueError("defer 操作必须提供 defer_reason")
        return self


class GapDecisionItem(WorkbenchModel):
    gap_id: str = Field(pattern=r"^GAP-[0-9A-F]{8}$")
    expected_version: int | None = Field(default=None, ge=1)
    action: Literal["answer", "defer"]
    answer_text: str | None = Field(default=None, max_length=500)
    structured_answer: dict[str, Any] = Field(default_factory=dict)
    defer_reason: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def validate_decision(self) -> GapDecisionItem:
        if (self.action == "answer" and not (self.answer_text or "").strip()
                and not self.structured_answer):
            raise ValueError("answer 操作必须提供 answer_text 或 structured_answer")
        if self.action == "defer" and not (self.defer_reason or "").strip():
            raise ValueError("defer 操作必须提供 defer_reason")
        return self


class GapBatchAnswerBody(WorkbenchModel):
    operation_key: Id
    decisions: list[GapDecisionItem] = Field(min_length=1, max_length=200)


class GapBatchAnswerResponse(WorkbenchModel):
    updated_ids: list[str] = Field(default_factory=list)
    skipped_ids: list[str] = Field(default_factory=list)
    items: list[GapQuestionView] = Field(default_factory=list)


class GapApplyBody(WorkbenchModel):
    operation_key: Id
    expected_document_revision: int = Field(ge=0)
    gap_ids: list[str] | None = Field(default=None, max_length=200)
    module_ids: list[str] | None = Field(default=None, max_length=200)
    mode: Literal["auto", "deterministic_only"] = "auto"


class GapBlockDiff(WorkbenchModel):
    module_id: str
    block_id: str
    gap_ids: list[str] = Field(default_factory=list)
    before_text: str = ""
    after_text: str = ""
    before_sha256: str
    after_sha256: str


class GapConvergenceReport(WorkbenchModel):
    ok: bool
    checks: dict[str, bool] = Field(default_factory=dict)
    failures: list[str] = Field(default_factory=list)
    block_diffs: list[GapBlockDiff] = Field(default_factory=list)


class GapApplyResponse(WorkbenchModel):
    document_revision: int = Field(ge=0)
    applied_gap_ids: list[str] = Field(default_factory=list)
    deferred_gap_ids: list[str] = Field(default_factory=list)
    updated_modules: list[str] = Field(default_factory=list)
    convergence_report: GapConvergenceReport
