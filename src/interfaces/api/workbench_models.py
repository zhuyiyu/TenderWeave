"""HTTP-only request wrappers for the V1.1 workbench."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from core.contracts.tender_dto import TenderFieldPatchBody as TenderFieldPatchBody
from core.contracts.workbench import WorkbenchModel
from core.contracts.workbench_documents import (
    TenderPatchView as _TenderPatchView,
    TenderView as _TenderView,
    VendorSyncBody as VendorSyncBody,
)
from core.models import Id


def project_tender_view_http(payload: dict[str, Any]) -> _TenderView:
    """Explicitly project the domain tender view onto the frozen HTTP response shape."""
    return _TenderView.model_validate({key: payload[key] for key in _TenderView.model_fields if key in payload})


def project_tender_patch_view_http(payload: dict[str, Any]) -> _TenderPatchView:
    """Explicitly project correction results onto the frozen HTTP patch shape."""
    return _TenderPatchView.model_validate(
        {key: payload[key] for key in _TenderPatchView.model_fields if key in payload}
    )


class VendorCreateBody(WorkbenchModel):
    name: str = Field(min_length=1, max_length=120)
    operation_key: Id


class EditorSaveBody(WorkbenchModel):
    representation: Literal["ooxml", "block_patch"] = "block_patch"
    expected_revision: int = Field(ge=0)
    operation_key: Id
    block_patch: dict[str, Any] | None = None
    blocks: list[dict[str, Any]] | None = None
    unlock_block_ids: list[str] | None = Field(default=None, max_length=500)


class EmptyCommandBody(WorkbenchModel):
    operation_key: Id


class FrameBody(WorkbenchModel):
    operation_key: Id | None = None
    expected_baseline_revision: int | None = None
    expected_deviation_revision: int | None = None
    mode: Literal["empty", "ai_draft"] = "empty"
    domain: Literal["technical", "commercial", "both", "all"] = "technical"
    response_prefix: str | None = Field(default=None, max_length=200)
    row_ids: list[Id] | None = Field(default=None, max_length=600)
    allow_rule_fallback: bool = False
    resume: bool = False
    checkpoint_id: str | None = None


class ChecklistBody(WorkbenchModel):
    expected_baseline_revision: int | None = Field(default=None, ge=0)
    expected_assignment_revision: int = Field(default=0, ge=0)
    operation_key: Id


class VendorPackExportBody(WorkbenchModel):
    mode: Literal["request", "rectify"] = "request"
    scope: Literal["all", "vendor", "product_group"] = "all"
    vendor_id: Id | None = None
    product_group: str | None = Field(default=None, max_length=120)
    expected_intake_revision: int | None = Field(default=None, ge=0)
    operation_key: Id | None = None



class ReviewUploadResult(WorkbenchModel):
    task_id: Id
    source_doc_id: Id
    preview_id: Id | None = None


class DeviationCreateBody(WorkbenchModel):
    expected_deviation_revision: int = Field(ge=0)
    operation_key: Id
    requirement_text: str = Field(min_length=1, max_length=30000)
    section_path: str = Field(default="", max_length=500)
    concise_item_name: str = Field(default="", max_length=500)
    owner: Literal["vendor", "bidder", "business"] = "bidder"
    importance_level: Literal["star_disqualify", "triangle_key", "scoring", "normal"] = "normal"
    response_text: str = Field(default="", max_length=30000)
    deviation_note: str = Field(default="", max_length=30000)
    deviation_flag: Literal["none", "positive", "negative", "pending_evidence"] | None = None
    readiness_color: Literal["red_pending", "black_ready", "needs_vendor_confirm"] = "red_pending"
    verdict: str | None = None
    domain: Literal["technical", "commercial"] = "technical"
    bid_section_ref: str | None = Field(default=None, max_length=500)
    evidence_ids: list[Id] = Field(default_factory=list, max_length=200)


class DeviationDeleteBody(WorkbenchModel):
    expected_deviation_revision: int = Field(ge=0)
    operation_key: Id
    row_ids: list[Id] = Field(min_length=1, max_length=200)
    reason: str | None = Field(default=None, max_length=500)
    domain: Literal["technical", "commercial"] | None = None


class DeviationRestoreBody(WorkbenchModel):
    expected_deviation_revision: int = Field(ge=0)
    operation_key: Id
    deleted_batch_id: Id
    domain: Literal["technical", "commercial"] | None = None


class DeviationMergeSide(WorkbenchModel):
    row_id: Id
    expected_revision: int = Field(ge=1)


class DeviationMergeBody(WorkbenchModel):
    expected_deviation_revision: int = Field(ge=0)
    operation_key: Id
    left: DeviationMergeSide
    right: DeviationMergeSide
    merged_fields: dict[str, Any] = Field(default_factory=dict)
    domain: Literal["technical", "commercial"] | None = None


class ChapterImportBody(WorkbenchModel):
    mode: Literal["create", "replace"] = "create"
    title: str | None = Field(default=None, max_length=200)
    parent_id: Id | None = None
    after_module_id: Id | None = None
    module_id: Id | None = None
    expected_baseline_revision: int = Field(ge=0)
    expected_outline_revision: int = Field(ge=0)
    expected_module_revision: int | None = Field(default=None, ge=1)
    expected_document_revision: int | None = Field(default=None, ge=0)
    operation_key: Id
    confirmation: Any = None
