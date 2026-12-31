"""Phase 2b media composition: A4 content-box image scaling in Word."""

from __future__ import annotations

import io
from typing import Any

from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Emu, Pt

from core.security import media_sandbox

EMU_PER_CM = 360_000
MAX_WIDTH_EMU = 5_616_000   # 15.6 cm
MAX_HEIGHT_EMU = 7_920_000  # 22.0 cm
EMU_PER_PIXEL = 914_400 // 96


class MediaLayoutError(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def image_scale_emu(width_px: int, height_px: int) -> tuple[int, int, float]:
    ratio = width_px / height_px
    natural_width = width_px * EMU_PER_PIXEL
    natural_height = height_px * EMU_PER_PIXEL
    scale = min(1.0, MAX_WIDTH_EMU / natural_width, MAX_HEIGHT_EMU / natural_height)
    width = max(1, round(natural_width * scale))
    height = max(1, round(natural_height * scale))
    actual_ratio = width / height
    delta = abs(actual_ratio - ratio) / ratio
    return width, height, delta


def add_image_with_caption(
    document,
    image_bytes: bytes,
    caption: str,
    *,
    page_break_before: bool = False,
) -> dict[str, Any]:
    try:
        image = (image_bytes if isinstance(image_bytes, media_sandbox.SandboxedPng)
                 else media_sandbox.normalize_image(image_bytes))
    except media_sandbox.PdfRasterError as exc:
        raise MediaLayoutError(exc.code) from None
    width_px, height_px = image.size
    width_emu, height_emu, delta = image_scale_emu(width_px, height_px)
    paragraph = document.add_paragraph()
    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    paragraph.paragraph_format.keep_with_next = True
    if page_break_before:
        paragraph.paragraph_format.page_break_before = True
    run = paragraph.add_run()
    run.add_picture(io.BytesIO(image), width=Emu(width_emu), height=Emu(height_emu))
    caption_para = document.add_paragraph()
    caption_para.alignment = WD_ALIGN_PARAGRAPH.CENTER
    caption_run = caption_para.add_run(caption)
    caption_run.font.size = Pt(10.5)
    caption_para.paragraph_format.keep_with_next = True
    return {
        "width_emu": width_emu,
        "height_emu": height_emu,
        "width_cm": round(width_emu / EMU_PER_CM, 2),
        "height_cm": round(height_emu / EMU_PER_CM, 2),
        "aspect_ratio_delta": round(delta, 6),
        "upscale_skipped": width_emu == width_px * EMU_PER_PIXEL and height_emu == height_px * EMU_PER_PIXEL,
        "keep_with_next": True,
        "page_break_before": page_break_before,
    }


def compose_media_sections(document, media: list[dict[str, Any]], *, start_level: int = 2) -> dict[str, Any]:
    """Add each media item as its own page-broken section with a centered caption."""
    receipts: list[dict[str, Any]] = []
    for index, item in enumerate(media):
        heading = document.add_heading(str(item.get("title") or f"彩页 {index + 1}"), level=start_level)
        heading.paragraph_format.page_break_before = index > 0
        heading.paragraph_format.keep_with_next = True
        receipt = add_image_with_caption(
            document,
            item["content"],
            str(item.get("caption") or ""),
        )
        receipts.append(receipt)
    return {
        "image_count": len(receipts),
        "images": receipts,
        "max_width_cm": max((item["width_cm"] for item in receipts), default=0),
        "max_aspect_ratio_delta": max((item["aspect_ratio_delta"] for item in receipts), default=0),
    }
