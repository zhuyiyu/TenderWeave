"""Vendor parties, batches, dispositions and returns (R-05)."""

from __future__ import annotations

from typing import Any

from core.models import Scope
from core.services.core import CoreService
from core.services.workbench.artifacts import V11Artifacts
from core.services.workbench.repository import WorkbenchRepository

from core.services.workbench.vendor_parts.assignments import (
    VendorAssignmentsMixin as VendorAssignmentsMixin,
    effective_vendor_assignments as effective_vendor_assignments,
)
from core.services.workbench.vendor_parts.batch import VendorBatchMixin
from core.services.workbench.vendor_parts.checklist import VendorChecklistMixin
from core.services.workbench.vendor_parts.letter_metadata import (
    LetterField as LetterField,
    TenderLetterMeta as TenderLetterMeta,
    VendorLetterMetadataMixin,
)
from core.services.workbench.vendor_parts.ocr_budget import (
    MAX_VISUAL_OCR_CHARS as MAX_VISUAL_OCR_CHARS,
    _allocate_visual_page_budgets as _allocate_visual_page_budgets,
    _escaped_len as _escaped_len,
    _fit_optional_snippets as _fit_optional_snippets,
    _min_escaped_char_len as _min_escaped_char_len,
    _truncate_to_escaped_budget as _truncate_to_escaped_budget,
    _vendor_verify_deadline_seconds as _vendor_verify_deadline_seconds,
    _visual_ocr_evidence as _visual_ocr_evidence,
    _visual_ocr_evidence_long as _visual_ocr_evidence_long,
)
from core.services.workbench.vendor_parts.parties import (
    VendorPartiesMixin as VendorPartiesMixin,
)
from core.services.workbench.vendor_parts.preview import VendorPreviewMixin
from core.services.workbench.vendor_parts.segment_metrics import (
    _persist_vendor_segments_metrics as _persist_vendor_segments_metrics,
)
from core.services.workbench.vendor_parts.verification_state import VendorVerificationStateMixin
from core.services.workbench.vendor_parts.verification import VendorVerificationMixin
from core.services.workbench.vendor_parts.verification_commit import VendorVerificationCommitMixin
from core.services.workbench.vendor_parts.verification_early import VendorVerificationEarlyMixin
from core.services.workbench.vendor_parts.verification_result import VendorVerificationResultMixin
from core.services.workbench.vendor_parts.visual_review import VendorVisualReviewMixin


class VendorService(
    VendorAssignmentsMixin,
    VendorPartiesMixin,
    VendorPreviewMixin,
    VendorBatchMixin,
    VendorVerificationStateMixin,
    VendorLetterMetadataMixin,
    VendorChecklistMixin,
    VendorVisualReviewMixin,
    VendorVerificationMixin,
    VendorVerificationEarlyMixin,
    VendorVerificationResultMixin,
    VendorVerificationCommitMixin,
):
    def __init__(self, core: CoreService) -> None:
        self.core = core
        self.repo = WorkbenchRepository(core.projects_root, getattr(core, "storage_backend", None))
        self.artifacts = V11Artifacts(core)

    @staticmethod
    def _checklist_docx(
        vendor_name: str,
        rows: list[Any],
        purchaser: str = "",
        project_name: str = "",
        project_code: str = "",
        validity: int | None = None,
        delivery: int | None = None,
        sample_table=None,
    ) -> bytes:
        return VendorChecklistMixin._checklist_docx(
            vendor_name, rows, purchaser, project_name, project_code, validity, delivery, sample_table
        )

    @staticmethod
    def _detect_kind(filename: str, text: str) -> str:
        return VendorPreviewMixin._detect_kind(filename, text)

    @staticmethod
    def _checklist_missing_fields(rows: list[Any]) -> list[dict[str, Any]]:
        return VendorChecklistMixin._checklist_missing_fields(rows)

    @staticmethod
    def _checklist_metadata(conn, paths, scope: Scope, *, baseline_revision: int) -> TenderLetterMeta:
        return VendorLetterMetadataMixin._checklist_metadata(conn, paths, scope, baseline_revision=baseline_revision)

    @staticmethod
    def _tender_page_for_requirement(body_json: Any) -> int | None:
        return VendorChecklistMixin._tender_page_for_requirement(body_json)
