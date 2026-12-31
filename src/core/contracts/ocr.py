"""Wire-compatible OCR page provenance."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class OcrPageSliceMeta(BaseModel):
    """OCR page origin and human review provenance."""

    model_config = ConfigDict(extra="forbid")

    doc_id: str = Field(..., pattern=r"^DOC-[A-Z0-9_-]+$")
    physical_page_no: int = Field(..., ge=1)
    extraction_method: Literal["native_text", "ocr_vision", "manual_entry"] = "native_text"
    ocr_provider: Literal["disabled", "vision_model", "docling_http"] = "disabled"
    ocr_unverified: bool = False
    review_state: Literal["pending", "human_confirmed_ocr", "discarded"] = "pending"
    region_anchor: str | None = Field(default=None, max_length=120)
    needs_human_confirmation: bool = False
    reviewed_by: str | None = None
    reviewed_at: str | None = None

    @model_validator(mode="after")
    def enforce_ocr_unverified_invariant(self) -> OcrPageSliceMeta:
        if self.extraction_method == "ocr_vision":
            if not self.ocr_unverified:
                raise ValueError("OCR 视觉提取切片的 ocr_unverified=True 为永久来源属性")
            if self.review_state == "pending" and not self.needs_human_confirmation:
                raise ValueError("未人工确认的 OCR 切片必须保持 needs_human_confirmation=True")
            if self.review_state == "human_confirmed_ocr" and not self.reviewed_by:
                raise ValueError("human_confirmed_ocr 必须绑定具名审核人 reviewed_by")
        return self

