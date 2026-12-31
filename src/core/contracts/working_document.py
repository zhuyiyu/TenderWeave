"""T50 §12 working-document, mark and paragraph-assist DTOs."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from core.models import Scope


class P4Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class WorkingBlock(P4Model):
    block_id: str
    block_kind: Literal["heading", "paragraph", "table", "table_row", "table_cell"]
    content_revision: int = Field(ge=1)
    paragraph_id: str | None = None
    paragraph_index: int = Field(ge=0)
    text: str = ""
    depth: int | None = None
    section_id: str | None = None
    section_no: str | None = None
    target: dict[str, Any] | None = None
    writing_register: str | None = None
    permissions: dict[str, Any] = Field(default_factory=dict)
    spans: list[dict[str, Any]] = Field(default_factory=list)
    cells: list[dict[str, Any]] | None = None
    locator: dict[str, Any] = Field(default_factory=dict)


class DocumentMarkView(P4Model):
    mark_id: str
    document_kind: str
    document_id: str
    paragraph_id: str
    paragraph_index: int
    content_revision: int
    revision: int
    mark_type: str
    note: str
    quote: str
    state: str
    effective_state: str
    locator: dict[str, Any] = Field(default_factory=dict)
    operator: str
    created_at: datetime
    updated_at: datetime
    resolved_by: str | None = None
    resolved_at: datetime | None = None
    resolved_content_revision: int | None = None
    dismissed_by: str | None = None
    dismissed_at: datetime | None = None
    resolution_reason: str | None = None
    can_resolve: bool = True
    can_dismiss: bool = True
    can_edit_note: bool = True


class WorkingDocumentIR(P4Model):
    scope: Scope
    document_kind: str
    document_id: str
    source_version: str | None = None
    source_run_id: str | None = None
    sha256: str | None = None
    readonly_reason: str | None = None
    document_revision: int
    marks_revision: int
    outline_revision: int
    mode: str
    pack_id: str
    pack_version: str
    schema_version: int = 1
    page: dict[str, Any] = Field(default_factory=lambda: {"width_mm": 210, "height_mm": 297})
    blocks: list[WorkingBlock] = Field(default_factory=list)
    marks: list[DocumentMarkView] = Field(default_factory=list)
    pending_assists: list[dict[str, Any]] = Field(default_factory=list)
    open_high_risk_marks_count: int = 0
    checks: dict[str, Any] = Field(default_factory=dict)
    export_readiness: dict[str, Any] = Field(default_factory=dict)
    media: list[dict[str, Any]] = Field(default_factory=list)
    next_cursor: str | None = None


class DocumentMarkCreate(P4Model):
    scope: Scope
    document_kind: Literal["working", "source", "artifact"] = "working"
    document_id: str = "working"
    paragraph_id: str = Field(min_length=2, max_length=96)
    expected_content_revision: int = Field(ge=1)
    mark_type: Literal["important", "needs_edit", "needs_evidence", "note"]
    note: str = Field(default="", max_length=500)
    operation_key: str = Field(min_length=1, max_length=128)


class DocumentMarkUpdate(P4Model):
    scope: Scope
    mark_id: str = Field(min_length=3, max_length=64)
    action: Literal["resolve", "dismiss", "edit_note"]
    expected_revision: int = Field(ge=1)
    expected_content_revision: int = Field(ge=1)
    operation_key: str = Field(min_length=1, max_length=128)
    reason: str = Field(default="", max_length=500)
    note: str = Field(default="", max_length=500)


class ParagraphTarget(P4Model):
    paragraph_id: str = Field(min_length=2, max_length=96)
    expected_revision: int = Field(ge=1)
    expected_content_revision: int = Field(ge=1)


class ParagraphAssistCreate(P4Model):
    scope: Scope
    mode: Literal["rewrite", "strengthen_evidence"]
    expected_outline_revision: int = Field(ge=1)
    selected_paragraphs: list[ParagraphTarget] = Field(min_length=1, max_length=5)
    user_instruction: str = Field(default="", max_length=1000)
    linked_mark_ids: list[str] = Field(default_factory=list, max_length=20)
    operation_key: str = Field(min_length=1, max_length=128)


class ParagraphAssistView(P4Model):
    scope: Scope
    assist_id: str
    task_id: str | None
    mode: str
    target_kind: str
    state: str
    revision: int
    base_outline_revision: int
    selected_refs: list[dict[str, Any]] = Field(default_factory=list)
    findings: list[dict[str, Any]] = Field(default_factory=list)
    diff: list[dict[str, Any]] = Field(default_factory=list)
    evidence_delta: dict[str, Any] = Field(default_factory=dict)
    section_ref_delta: dict[str, Any] = Field(default_factory=dict)
    placeholder_tokens: list[str] = Field(default_factory=list)
    review_output: dict[str, Any] | None = None
    can_apply: bool = False
    can_undo: bool = False
    applied_revision: dict[str, Any] | None = None
    undone_by_revision: dict[str, Any] | None = None


class ParagraphAssistApply(P4Model):
    scope: Scope
    assist_id: str
    expected_revision: int = Field(ge=1)
    expected_outline_revision: int = Field(ge=1)
    expected_targets: list[ParagraphTarget] = Field(min_length=1, max_length=5)
    resolve_mark_refs: list[dict[str, Any]] = Field(default_factory=list, max_length=20)
    operation_key: str = Field(min_length=1, max_length=128)


class ParagraphAssistAction(P4Model):
    scope: Scope
    assist_id: str
    expected_revision: int = Field(ge=1)
    operation_key: str = Field(min_length=1, max_length=128)
    reason: str = Field(default="", max_length=500)
    expected_outline_revision: int | None = Field(default=None, ge=1)
    expected_targets: list[ParagraphTarget] = Field(default_factory=list, max_length=5)


class ParagraphEdit(P4Model):
    scope: Scope
    paragraph_id: str = Field(min_length=2, max_length=96)
    expected_content_revision: int = Field(ge=1)
    expected_revision: int = Field(ge=1)
    expected_outline_revision: int = Field(ge=1)
    text: str = Field(min_length=0, max_length=200000)
    operation_key: str = Field(min_length=1, max_length=128)
