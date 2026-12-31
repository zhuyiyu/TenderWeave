"""Stable domain DTOs for tender views, corrections and coverage summaries.

The HTTP adapter keeps the legacy response models in
``interfaces.api.workbench_models`` while CLI/local callers depend on these
domain request models instead of borrowing API DTOs.
"""

from __future__ import annotations

from typing import Any

from pydantic import Field

from core.contracts.workbench import WorkbenchModel
from core.contracts.workbench_documents import (
    TenderPatchView as TenderPatchView,
    TenderRequirementPatchBody as TenderRequirementPatchBody,
    TenderView as TenderView,
)
from core.models import Id


class TenderFieldPatchBody(WorkbenchModel):
    """Human correction request for one tender requirement field."""

    field: str = Field(min_length=1, max_length=64)
    value: Any
    reason: str = Field(min_length=1, max_length=500)
    operation_key: Id | None = None
    expected_baseline_revision: int | None = Field(default=None, ge=0)
    expected_revision: int | None = Field(default=None, ge=1)


__all__ = [
    "TenderFieldPatchBody",
    "TenderPatchView",
    "TenderRequirementPatchBody",
    "TenderView",
]
