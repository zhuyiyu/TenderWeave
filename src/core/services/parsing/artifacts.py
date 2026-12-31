"""Unified dual artifacts: evidence_index.json and page_report builders."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def _sha(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


@dataclass
class PageReportBuilder:
    pages: list[dict[str, Any]] = field(default_factory=list)

    def add_page(
        self,
        page_no: int,
        classified_kind: str,
        engine_used: str,
        *,
        default_from: str = "native",
        char_count: int = 0,
        table_count: int = 0,
        image_count: int = 0,
        garbled_ratio: float = 0.0,
        latency_ms: int = 0,
        status: str = "ok",
        needs_human_review: bool = False,
        warnings: list[str] | None = None,
    ) -> dict[str, Any]:
        row = {
            "page_no": int(page_no),
            "classified_kind": str(classified_kind),
            "engine_used": str(engine_used),
            "default_from": str(default_from),
            "char_count": int(char_count),
            "table_count": int(table_count),
            "image_count": int(image_count),
            "garbled_ratio": float(garbled_ratio or 0.0),
            "latency_ms": int(latency_ms),
            "status": str(status),
            "needs_human_review": bool(needs_human_review),
            "warnings": list(dict.fromkeys(str(item) for item in (warnings or []) if str(item))),
        }
        self.pages.append(row)
        return row

    def summary(self) -> dict[str, Any]:
        engine_counts: dict[str, int] = {}
        for page in self.pages:
            engine = str(page.get("engine_used") or "unknown")
            engine_counts[engine] = engine_counts.get(engine, 0) + 1
        return {
            "total_pages": len(self.pages),
            "engine_counts": engine_counts,
            "garbled_rescued_pages": [
                int(p["page_no"])
                for p in self.pages
                if p.get("classified_kind") in {"garbled", "garbled_font"} and p.get("status") == "ok"
            ],
            "degraded_pages": [int(p["page_no"]) for p in self.pages if p.get("status") == "degraded"],
            "failed_pages": [int(p["page_no"]) for p in self.pages if p.get("status") == "failed"],
            "human_review_pages": [int(p["page_no"]) for p in self.pages if p.get("needs_human_review")],
            "track_changes_count": sum(int(p.get("track_changes_count") or 0) for p in self.pages),
        }

    def build(self) -> dict[str, Any]:
        return {"pages": list(self.pages), "summary": self.summary()}


@dataclass
class EvidenceIndexWriter:
    source_doc_id: str = ""
    source_sha256: str = ""
    page_count: int = 0
    parser_policy: str = "auto_hybrid"
    coord_space: str = "pdf_pt_top_left"
    elements: list[dict[str, Any]] = field(default_factory=list)

    def add_element(
        self,
        *,
        element_id: str | None = None,
        page_no: int = 1,
        element_type: str = "paragraph",
        bbox: list[float] | tuple[float, float, float, float] | None = None,
        coord_space: str | None = None,
        parser_engine: str = "source_parser",
        heading_path: str = "",
        text: str = "",
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not element_id:
            element_id = f"E-{len(self.elements) + 1:05d}"
        row = {
            "element_id": str(element_id),
            "source_doc_id": self.source_doc_id,
            "page_no": max(1, int(page_no)),
            "element_type": str(element_type),
            "bbox": list(bbox) if bbox is not None else None,
            "coord_space": coord_space or self.coord_space,
            "parser_engine": str(parser_engine),
            "heading_path": str(heading_path or ""),
            "text_sha256": _sha(text),
            "extra": dict(extra or {}),
        }
        self.elements.append(row)
        return row

    def build(self) -> dict[str, Any]:
        return {
            "schema_version": "1.0",
            "source_doc_id": self.source_doc_id,
            "source_sha256": self.source_sha256,
            "page_count": int(self.page_count),
            "parser_policy": self.parser_policy,
            "elements": list(self.elements),
        }

    def write(self, directory: Path | str, *, filename: str = "evidence_index.json") -> Path:
        path = Path(directory) / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.build(), ensure_ascii=False, indent=2), encoding="utf-8")
        return path
