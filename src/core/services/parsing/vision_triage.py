"""Two-stage vision triage constants, image normalization and max_tokens guard."""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable
from concurrent.futures import ThreadPoolExecutor

from PIL import Image


def assert_vision_max_tokens(max_tokens: int) -> int:
    value = int(max_tokens or 0)
    if value < 1200:
        raise ValueError("MAX_TOKENS_BELOW_1200")
    return value


def normalize_raster_for_jpeg(source: Any) -> Image.Image:
    """Normalize PIL/PyMuPDF-like raster: drop alpha and convert >3 channels to RGB."""
    if isinstance(source, Image.Image):
        image = source
        if image.mode in {"RGBA", "LA"} or (image.mode == "P" and "transparency" in image.info):
            rgba = image.convert("RGBA")
            background = Image.new("RGB", rgba.size, (255, 255, 255))
            background.paste(rgba, mask=rgba.getchannel("A"))
            return background
        if image.mode not in {"RGB", "L"}:
            return image.convert("RGB")
        return image.convert("RGB")
    n = int(getattr(source, "n", 3) or 3)
    alpha = bool(getattr(source, "alpha", False)) or n > 3
    width, height = int(getattr(source, "width", 0) or 0), int(getattr(source, "height", 0) or 0)
    if width <= 0 or height <= 0 or not hasattr(source, "tobytes"):
        raise ValueError("INVALID_RASTER")
    samples = source.tobytes("rgb" if n > 3 else None) if n > 3 else source.tobytes()
    mode = "RGBA" if alpha and n >= 4 else "RGB"
    if n == 3 and mode == "RGB":
        return Image.frombytes("RGB", (width, height), samples).convert("RGB")
    if n == 4:
        image = Image.frombytes("RGBA", (width, height), samples)
        background = Image.new("RGB", image.size, (255, 255, 255))
        background.paste(image, mask=image.getchannel("A"))
        return background
    return Image.frombytes("RGB" if n >= 3 else "L", (width, height), samples).convert("RGB")


def raster_to_jpeg_bytes(source: Any, *, dpi: int = 72, quality: int = 75) -> bytes:
    image = normalize_raster_for_jpeg(source)
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=int(quality), optimize=True, dpi=(dpi, dpi))
    return buffer.getvalue()


def raster_to_png_bytes(source: Any, *, dpi: int = 160) -> bytes:
    image = normalize_raster_for_jpeg(source)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", dpi=(dpi, dpi))
    return buffer.getvalue()


@dataclass
class TwoStageVisionTriage:
    vision_caller: Callable[..., Any] | None = None
    renderer: Callable[..., Any] | None = None
    concurrency: int = 4
    max_tokens: int = 1500
    stage1_dpi: int = 72
    stage2_dpi: int = 160
    stage1_quality: int = 75
    results: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.concurrency = max(1, min(int(self.concurrency or 4), 6))
        assert_vision_max_tokens(self.max_tokens)

    def _call(self, image: Any, *, stage: int, page_no: int, meta: dict[str, Any]) -> Any:
        payload = (
            raster_to_jpeg_bytes(image, dpi=self.stage1_dpi, quality=self.stage1_quality)
            if stage == 1
            else raster_to_png_bytes(image, dpi=self.stage2_dpi)
        )
        caller = self.vision_caller
        if caller is None:
            return {}
        try:
            return caller(image_bytes=payload, page_no=page_no, stage=stage, max_tokens=int(self.max_tokens), **meta)
        except TypeError:
            return caller(payload, page_no, stage, self.max_tokens)

    def run(
        self, pages: Iterable[Any], *, material_kind: str = "", meta: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        items = list(pages)
        base_meta = {**(meta or {}), "material_kind": material_kind}

        def stage1(item: tuple[int, Any]) -> dict[str, Any]:
            page_no, image = item
            result = self._call(image, stage=1, page_no=page_no, meta=base_meta)
            result = dict(result) if isinstance(result, dict) else {"text": str(result or "")}
            result.setdefault("page_no", page_no)
            result["stage"] = 1
            result.setdefault("max_tokens", int(self.max_tokens))
            return result

        with ThreadPoolExecutor(max_workers=self.concurrency) as pool:
            first = list(pool.map(stage1, list(enumerate(items, start=1))))
        selected = [
            (idx + 1, image)
            for idx, image in enumerate(items)
            if first[idx].get("hit", first[idx].get("relevant", True))
        ]

        def stage2(pair: tuple[int, Any]) -> dict[str, Any]:
            page_no, image = pair
            result = self._call(image, stage=2, page_no=page_no, meta=base_meta)
            result = dict(result) if isinstance(result, dict) else {"text": str(result or "")}
            result.setdefault("page_no", page_no)
            result["stage"] = 2
            result.setdefault("max_tokens", int(self.max_tokens))
            result.setdefault("classified_kind", first[page_no - 1].get("classified_kind", "vision_vlm"))
            return result

        with ThreadPoolExecutor(max_workers=self.concurrency) as pool:
            second = list(pool.map(stage2, selected))
        by_page = {item["page_no"]: {**first[item["page_no"] - 1], **item} for item in second}
        self.results = [by_page.get(idx, first[idx - 1]) for idx in range(1, len(items) + 1)]
        return self.results

    triage = run
