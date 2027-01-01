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
    """Human correction request for one tender requirement field or structure action."""

    field: str | None = Field(default=None, min_length=1, max_length=64)
    value: Any = None
    reason: str = Field(min_length=1, max_length=500)
    operation_key: Id | None = None
    expected_baseline_revision: int | None = Field(default=None, ge=0)
    expected_revision: int | None = Field(default=None, ge=1)
    action: str | None = Field(default=None, max_length=16)
    source_quote: str | None = Field(default=None, max_length=4000)
    items: list[Any] | None = None
    req_ids: list[str] | None = None
    title: str | None = Field(default=None, max_length=200)
    domain: str | None = Field(default=None, max_length=32)
    level: str | None = Field(default=None, max_length=32)
    clause_label: str | None = Field(default=None, max_length=200)


__all__ = [
    "TenderFieldPatchBody",
    "TenderPatchView",
    "TenderRequirementPatchBody",
    "TenderView",
]
