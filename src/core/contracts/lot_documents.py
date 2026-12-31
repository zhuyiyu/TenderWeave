"""Strict Phase 2b request/response DTOs (scope always comes from the route)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MaterialReviewConfirmBody(Strict):
    item_id: str = Field(pattern=r"^REQ-\d{3,}$")
    item_revision: int = Field(ge=1)
    material_owner: Literal["vendor", "bidder", "shared", "commercial_team"]
    deliverable_kind: Literal[
        "brochure", "qualification_cert", "bom_config", "deviation_table",
        "manufacturer_auth", "vendor_service_commitment", "technical_proposal",
        "after_sales", "quotation_support",
    ] | None = None
    is_quote_stage_vendor_item: bool = False
    vendor_label: str | None = Field(default=None, max_length=80)
    reason: str = Field(default="", max_length=500)
    operation_key: str = Field(min_length=4, max_length=120)


class MaterialReviewConfirmResult(Strict):
    item_id: str
    item_revision: int
    state: Literal["confirmed"]
    reviewed_by: str
    reviewed_at: str
    audit_id: str


class MaterialPreview(Strict):
    item_id: str
    item_revision: int
    title: str
    material_owner: str | None = None
    deliverable_kind: str | None = None
    is_quote_stage_vendor_item: bool = False
    vendor_label: str | None = None
    state: Literal["unassigned", "proposed", "confirmed", "stale_needs_recheck"]
    included: bool = False
    exclusion_reason: str | None = None


class VendorBatchCreateBody(Strict):
    vendor_label: str | None = Field(default=None, max_length=80)
    received_on: str = Field(min_length=8, max_length=10)
    channel: str = Field(default="", max_length=120)
    note: str = Field(default="", max_length=1000)
    operation_key: str = Field(min_length=4, max_length=120)


class VendorFileAddBody(Strict):
    batch_id: str = Field(pattern=r"^VB-[A-Z0-9_-]{2,48}$")
    source_doc_id: str = Field(pattern=r"^DOC-[A-Z0-9_-]+$")
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    media_type: str = Field(min_length=3, max_length=120)
    material_kind: Literal[
        "brochure", "qualification_cert", "bom_config", "deviation_table",
        "manufacturer_auth", "vendor_service_commitment", "technical_proposal",
        "after_sales", "quotation_support",
    ]
    req_ids: list[str] = Field(default_factory=list, max_length=200)
    replaces_file_ref: str | None = Field(default=None, max_length=120)
    operation_key: str = Field(min_length=4, max_length=120)


class VendorReconcileBody(Strict):
    batch_ids: list[str] = Field(default_factory=list, max_length=100)
    expected_intake_revision: int = Field(ge=1)
    operation_key: str = Field(min_length=4, max_length=120)


class ExternalReviewBody(Strict):
    source_doc_id: str = Field(pattern=r"^DOC-[A-Z0-9_-]+$")
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    operation_key: str = Field(min_length=4, max_length=120)


class WholeBidQaBody(Strict):
    source_docs: list[dict[str, str]] = Field(default_factory=list, max_length=4)
    artifact_id: str | None = Field(default=None, max_length=80)
    report_text: str = Field(default="", max_length=20000)
    require_strict: bool = False
    operation_key: str = Field(min_length=4, max_length=120)


class FindingDispositionBody(Strict):
    report_revision: int = Field(ge=1)
    state: Literal["addressed", "ignored_with_reason", "referred"]
    reason: str = Field(default="", max_length=2000)
    operation_key: str = Field(min_length=4, max_length=120)


class LotPolicyBody(Strict):
    require_assembly_review: bool
    operation_key: str = Field(min_length=4, max_length=120)


class ReviewFindingView(Strict):
    finding_id: str
    rule_id: str
    finding_type: str
    severity: Literal["blocker", "human_decision_required", "improvement"]
    req_id: str | None = None
    message: str
    redacted_excerpt: str = ""
    suggested_fix: str = ""


class ReviewReportView(Strict):
    review_run_id: str
    review_kind: str
    report_revision: int
    state: str
    findings: list[ReviewFindingView] = Field(default_factory=list)
    counts: dict[str, int] = Field(default_factory=dict)
    unverified_scopes: list[str] = Field(default_factory=list)
    receipt: dict[str, Any] = Field(default_factory=dict)


class MediaRenderBody(Strict):
    source_doc_id: str = Field(pattern=r"^DOC-[A-Z0-9_-]+$")
    page_range: str = Field(min_length=1, max_length=200)
    dpi: int = Field(default=200, ge=200, le=300)
    operation_key: str = Field(min_length=4, max_length=120)


class OcrUnitConfirmBody(Strict):
    review_state: Literal["human_confirmed_ocr", "discarded"]
    reviewed_text: str = Field(default="", max_length=20000)
    reason: str = Field(default="", max_length=1000)
    operation_key: str = Field(min_length=4, max_length=120)


class DeviationXlsxBody(Strict):
    mode: Literal["strict", "working"] = "strict"
    operation_key: str = Field(min_length=4, max_length=120)


class QuotationXlsxBody(Strict):
    data_rows: int = Field(default=12, ge=1, le=500)
    operation_key: str = Field(min_length=4, max_length=120)


class MediaAttachmentCreateBody(Strict):
    section_id: str = Field(pattern=r"^SEC-[A-Z0-9_-]{2,48}$")
    source_doc_id: str = Field(pattern=r"^DOC-[A-Z0-9_-]+$")
    page_no: int | None = Field(default=None, ge=1)
    expected_outline_revision: int = Field(ge=1)
    caption: str = Field(default="", max_length=200)
    position: int = Field(default=0, ge=0, le=1000)
    operation_key: str = Field(min_length=4, max_length=120)


class MediaAttachmentActionBody(Strict):
    action: Literal["confirm", "reject"]
    expected_revision: int = Field(ge=1)
    reason: str = Field(default="", max_length=500)
    operation_key: str = Field(min_length=4, max_length=120)


class MediaReorderBody(Strict):
    section_id: str = Field(pattern=r"^SEC-[A-Z0-9_-]{2,48}$")
    attachment_ids: list[str] = Field(min_length=1, max_length=100)
    expected_outline_revision: int = Field(ge=1)
    operation_key: str = Field(min_length=4, max_length=120)


class OcrExtractBody(Strict):
    source_doc_id: str = Field(pattern=r"^DOC-[A-Z0-9_-]+$")
    page_range: str = Field(min_length=1, max_length=200)
    dpi: int = Field(default=200, ge=200, le=300)
    operation_key: str = Field(min_length=4, max_length=120)
