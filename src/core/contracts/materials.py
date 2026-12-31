"""Requirement fields used by the materials checklist renderer."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict


class RequirementQuote(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    source_quote: str


class ChecklistRequirement(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    req_id: str
    anchor: RequirementQuote
    material_owner: str | None
    vendor_label: str | None
    deliverable_kind: str | None
    is_quote_stage_vendor_item: bool


@dataclass(frozen=True)
class MaterialReviewRules:
    confirm_owner: Callable[[list[dict[str, Any]]], list[Any]]
    reconcile_vendor: Callable[[dict[str, Any]], list[Any]]
    review_technical: Callable[[dict[str, Any]], list[Any]]
