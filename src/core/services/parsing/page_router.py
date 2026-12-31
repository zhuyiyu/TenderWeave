"""Page classifier and hybrid PDF parser (physical page order, bounded concurrency)."""

from __future__ import annotations

import io
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from core.services.parsing.artifacts import EvidenceIndexWriter, PageReportBuilder
from core.services.parsing.garbled_probe import detect_garbled_pdf_page

VISION_ENGINE = "deepseek_v4_1_vision"
SOURCE_ENGINE = "source_parser"
_COL_LINE_RE = re.compile(r"\S {2,}\S|\t")


@dataclass(frozen=True)
class PageRouteDecision:
    page_no: int
    classified_kind: str
    route: str
    engine_used: str
    reasons: tuple[str, ...] = ()
    garbled_ratio: float = 0.0
    needs_human_review: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "page_no": self.page_no,
            "classified_kind": self.classified_kind,
            "route": self.route,
            "engine_used": self.engine_used,
            "reasons": list(self.reasons),
            "garbled_ratio": self.garbled_ratio,
            "needs_human_review": self.needs_human_review,
        }


class PageClassifier:
    def __init__(self, *, engine_policy: str = "auto_hybrid") -> None:
        self.engine_policy = engine_policy

    def classify(
        self,
        text: str,
        *,
        page_no: int = 1,
        image_area_ratio: float = 0.0,
        image_count: int = 0,
        vector_count: int = 0,
        stamp_detected: bool = False,
        material_kind: str = "",
        font_stats: dict[str, Any] | None = None,
        image_keys: int = 0,
    ) -> PageRouteDecision:
        raw = str(text or "")
        probe = detect_garbled_pdf_page(raw, font_stats)
        effective_chars = len(re.sub(r"\s+", "", raw))
        reasons: list[str] = []
        kind = "clean_text"
        if probe.garbled:
            kind = "garbled"
            reasons.extend(probe.reasons)
        elif effective_chars < 20 and (image_count > 0 or image_area_ratio >= 0.25 or image_keys > 0):
            kind = "scanned"
            reasons.append("scanned_image_page")
        elif effective_chars < 20 and vector_count >= 40:
            kind = "vector_outline"
            reasons.append("vector_outlined_text")
        elif stamp_detected:
            kind = "stamp"
            reasons.append("stamp_detected")
        else:
            lines = [ln for ln in raw.splitlines() if ln.strip()]
            multi = [ln for ln in lines if len(re.split(r"\s{2,}|\t", ln.strip())) >= 3]
            if len(multi) >= 2 and len(multi) >= max(2, len(lines) // 2):
                kind = "unframed_table"
                reasons.append("unframed_multi_column_table")
        policy = self.engine_policy or "auto_hybrid"
        if policy == "offline_docling":
            route, engine, kind = (
                "plugin.docling",
                "plugin.docling",
                kind if kind != "clean_text" else "offline_docling",
            )
        elif policy == "mineru_http":
            route, engine, kind = "plugin.mineru", "plugin.mineru", kind if kind != "clean_text" else "mineru_http"
        elif policy == "vision_only":
            route, engine = "vision_vlm", VISION_ENGINE
            if kind == "clean_text":
                kind = "vision_only"
                reasons.append("policy_vision_only")
        elif kind != "clean_text":
            route, engine = "vision_vlm", VISION_ENGINE
        else:
            route, engine = "source_parser", SOURCE_ENGINE
        if (
            material_kind in {"qualification_cert", "test_report", "manufacturer_auth", "brochure"}
            and kind != "clean_text"
        ):
            reasons.append(f"material_kind:{material_kind}")
        needs_review = bool(probe.garbled or kind in {"scanned", "vector_outline", "stamp", "unframed_table"})
        return PageRouteDecision(
            int(page_no), kind, route, engine, tuple(dict.fromkeys(reasons)), float(probe.garbled_ratio), needs_review
        )


@dataclass
class HybridDocumentParser:
    source_parser: Any = None
    vision_caller: Callable[..., Any] | None = None
    engine_policy: str = "auto_hybrid"
    vision_concurrency: int = 4
    material_kind: str = ""
    classifier: PageClassifier = field(default_factory=PageClassifier)

    def __post_init__(self) -> None:
        self.vision_concurrency = max(1, min(int(self.vision_concurrency or 4), 6))
        self.classifier = PageClassifier(engine_policy=self.engine_policy)

    def _read_pages(self, data: bytes) -> list[dict[str, Any]]:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        pages = []
        for idx, page in enumerate(reader.pages, start=1):
            try:
                text = page.extract_text() or ""
            except Exception:
                text = ""
            image_count = 0
            image_area = 0.0
            try:
                images = list(page.images)
                image_count = len(images)
                if image_count:
                    image_area = min(1.0, 0.3 * image_count)
            except Exception:
                image_count = 0
            pages.append({"page_no": idx, "text": text, "image_count": image_count, "image_area_ratio": image_area})
        return pages

    def parse_hybrid(
        self,
        source: bytes | str | Path | None = None,
        data: bytes | None = None,
        *,
        filename: str = "",
        source_doc_id: str = "",
        material_kind: str | None = None,
        pages: list[dict[str, Any]] | None = None,
        vision_caller: Callable[..., Any] | None = None,
        font_stats: dict[str, Any] | None = None,
        classification: str | None = None,
    ) -> Any:
        from core.services.parsing.hub import CanonicalDocument

        raw_bytes = (
            data
            if isinstance(data, (bytes, bytearray))
            else (source if isinstance(source, (bytes, bytearray)) else None)
        )
        if raw_bytes is None and isinstance(source, (str, Path)) and Path(source).is_file():
            raw_bytes = Path(source).read_bytes()
            filename = filename or Path(source).name
        if raw_bytes is None:
            raise ValueError("PDF bytes are required")
        raw_bytes = bytes(raw_bytes)
        reader_pages = pages if pages is not None else self._read_pages(raw_bytes)
        caller = vision_caller or self.vision_caller
        from core.security.outbound_privacy import get_outbound_parse_tier, get_parse_classification
        active_tier = get_outbound_parse_tier()
        active_classification = classification if classification is not None else get_parse_classification()
        decisions: dict[int, PageRouteDecision] = {}
        for page in reader_pages:
            no = int(page.get("page_no") or 0)
            decisions[no] = self.classifier.classify(
                str(page.get("text") or ""),
                page_no=no,
                image_area_ratio=float(page.get("image_area_ratio") or 0),
                image_count=int(page.get("image_count") or 0),
                vector_count=int(page.get("vector_count") or 0),
                stamp_detected=bool(page.get("stamp_detected")),
                material_kind=material_kind if material_kind is not None else self.material_kind,
                font_stats=font_stats,
            )

        def process(page: dict[str, Any]) -> dict[str, Any]:
            no = int(page.get("page_no") or 0)
            decision = decisions[no]
            started = time.monotonic()
            text = str(page.get("text") or "")
            if decision.route in {"vision_vlm", "plugin.mineru", "plugin.docling"}:
                from core.security.outbound_privacy import assert_outbound_allowed

                operation = (
                    "vision_vlm" if decision.route == "vision_vlm"
                    else "mineru_cloud_v4" if decision.route == "plugin.mineru"
                    else "plugin.docling"
                )
                assert_outbound_allowed(
                    active_tier,
                    operation=operation,
                    classification=active_classification,
                    public_endpoint=decision.route in {"vision_vlm", "plugin.mineru"},
                )
            if decision.route == "vision_vlm":
                try:
                    if caller is not None:
                        result = caller(page=page, decision=decision)
                    else:
                        result = {"text": text}
                    if isinstance(result, dict):
                        text = str(result.get("text") or result.get("markdown") or text)
                    else:
                        text = str(result or text)
                except Exception:
                    text = ""
            elif decision.route in {"plugin.docling", "plugin.mineru"}:
                text = str(page.get("plugin_text") or page.get("text") or text)
            return {**page, "text": text, "decision": decision, "latency_ms": int((time.monotonic() - started) * 1000)}

        with ThreadPoolExecutor(max_workers=self.vision_concurrency) as pool:
            results = list(pool.map(process, sorted(reader_pages, key=lambda p: int(p.get("page_no") or 0))))
        evidence = EvidenceIndexWriter(
            source_doc_id=source_doc_id or filename or "DOC-PDF",
            source_sha256=__import__("hashlib").sha256(raw_bytes).hexdigest(),
            page_count=len(results),
            parser_policy=self.engine_policy,
            coord_space="pdf_pt_top_left",
        )
        report = PageReportBuilder()
        blocks = []
        from core.services.parser_projection import StructuredBlock

        for result in results:
            decision: PageRouteDecision = result["decision"]
            text = str(result.get("text") or "")
            warnings = list(decision.reasons)
            status = "ok" if (text.strip() or decision.route == "source_parser") else "degraded"
            if decision.route != "source_parser" and not text.strip():
                warnings.append("VISION_EMPTY_RESULT")
            report.add_page(
                decision.page_no,
                decision.classified_kind,
                decision.engine_used,
                default_from=decision.route,
                char_count=len(text.strip()),
                image_count=int(result.get("image_count") or 0),
                garbled_ratio=decision.garbled_ratio,
                latency_ms=int(result.get("latency_ms") or 0),
                status=status,
                needs_human_review=decision.needs_human_review or status != "ok",
                warnings=warnings,
            )
            evidence.add_element(
                page_no=decision.page_no,
                element_type="paragraph",
                parser_engine=decision.engine_used,
                text=text,
                heading_path="",
                extra={
                    "route": decision.route,
                    "classified_kind": decision.classified_kind,
                    "source_doc_id": source_doc_id,
                },
            )
            if text.strip():
                blocks.append(
                    StructuredBlock(
                        kind="paragraph",
                        ordinal=len(blocks) + 1,
                        locator=f"page:{decision.page_no}",
                        text=text.strip(),
                        source_page=decision.page_no,
                        parser_engine=decision.engine_used,
                        element_type="paragraph",
                        heading_path="",
                    )
                )
        doc = CanonicalDocument(
            source_doc_id=source_doc_id or filename or "DOC-PDF",
            source_sha256=evidence.source_sha256,
            page_count=len(results),
            parser_policy=self.engine_policy,
            structured_blocks=blocks,
            evidence_index=evidence.build(),
            page_report=report.build(),
            route_decisions=[decisions[int(r["page_no"])].to_dict() for r in results],
        )
        return doc
