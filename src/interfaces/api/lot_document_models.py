"""HTTP-only Phase 2b DTO re-exports (strict `extra='forbid'`)."""

from core.contracts.lot_documents import (
    ExternalReviewBody,
    FindingDispositionBody,
    LotPolicyBody,
    MaterialReviewConfirmBody,
    MediaRenderBody,
    MediaAttachmentCreateBody,
    MediaAttachmentActionBody,
    MediaReorderBody,
    OcrUnitConfirmBody,
    OcrExtractBody,
    DeviationXlsxBody,
    QuotationXlsxBody,
    VendorBatchCreateBody,
    VendorFileAddBody,
    VendorReconcileBody,
    WholeBidQaBody,
)

__all__ = [
    "MaterialReviewConfirmBody",
    "VendorBatchCreateBody",
    "VendorFileAddBody",
    "VendorReconcileBody",
    "ExternalReviewBody",
    "WholeBidQaBody",
    "FindingDispositionBody",
    "LotPolicyBody",
    "MediaRenderBody",
    "MediaAttachmentCreateBody",
    "MediaAttachmentActionBody",
    "MediaReorderBody",
    "OcrUnitConfirmBody",
    "OcrExtractBody",
    "DeviationXlsxBody",
    "QuotationXlsxBody",
]
