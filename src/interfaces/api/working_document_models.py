"""HTTP bodies for §12 working document / marks / paragraph assist."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MarkCreateBody(Strict):
    document_kind: Literal["working", "source", "artifact"] = "working"
    document_id: str = "working"
    paragraph_id: str = Field(min_length=2, max_length=96)
    expected_content_revision: int = Field(ge=1)
    mark_type: Literal["important", "needs_edit", "needs_evidence", "note"]
    note: str = Field(default="", max_length=500)
    operation_key: str = Field(min_length=1, max_length=128)


class MarkUpdateBody(Strict):
    action: Literal["resolve", "dismiss", "edit_note"]
    expected_revision: int = Field(ge=1)
    expected_content_revision: int = Field(ge=1)
    operation_key: str = Field(min_length=1, max_length=128)
    reason: str = Field(default="", max_length=500)
    note: str = Field(default="", max_length=500)


class ParagraphEditBody(Strict):
    expected_content_revision: int = Field(ge=1)
    expected_revision: int = Field(ge=1)
    expected_outline_revision: int = Field(ge=1)
    text: str = Field(min_length=0, max_length=200000)
    operation_key: str = Field(min_length=1, max_length=128)


class ParagraphTargetBody(Strict):
    paragraph_id: str = Field(min_length=2, max_length=96)
    expected_revision: int = Field(ge=1)
    expected_content_revision: int = Field(ge=1)


class AssistCreateBody(Strict):
    mode: Literal["rewrite", "strengthen_evidence"]
    expected_outline_revision: int = Field(ge=1)
    selected_paragraphs: list[ParagraphTargetBody] = Field(min_length=1, max_length=5)
    user_instruction: str = Field(default="", max_length=1000)
    linked_mark_ids: list[str] = Field(default_factory=list, max_length=20)
    operation_key: str = Field(min_length=1, max_length=128)


class AssistApplyBody(Strict):
    expected_revision: int = Field(ge=1)
    expected_outline_revision: int = Field(ge=1)
    expected_targets: list[ParagraphTargetBody] = Field(min_length=1, max_length=5)
    resolve_mark_refs: list[dict[str, Any]] = Field(default_factory=list, max_length=20)
    operation_key: str = Field(min_length=1, max_length=128)


class AssistActionBody(Strict):
    expected_revision: int = Field(ge=1)
    expected_outline_revision: int | None = Field(default=None, ge=1)
    expected_targets: list[ParagraphTargetBody] = Field(default_factory=list, max_length=5)
    reason: str = Field(default="", max_length=500)
    operation_key: str = Field(min_length=1, max_length=128)
