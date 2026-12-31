"""Thin Unified Document Hub facade (<=350 LOC): all business parsing goes through here."""

from __future__ import annotations

import zipfile
import io
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from core.services.parsing.artifacts import EvidenceIndexWriter, PageReportBuilder
from core.services.parsing.docx_pipeline import media_manifest, parse_docx_document
from core.services.parsing.page_router import HybridDocumentParser
from core.services.parsing.template_audit import audit_cross_bidder_leaks, extract_template_slots
from core.services.parsing.vision_triage import TwoStageVisionTriage
from core.services.parsing.visual_qa import VisualQAEngine, verify_docx_assembly_constraints

__all__ = ["CanonicalDocument", "DocumentHub", "BundleTriageResult", "DocumentAuditReport"]
SUPPORTED_DOCX = {".docx", ".docm"}
SUPPORTED_PDF = {".pdf"}


@dataclass
class CanonicalDocument:
    source_doc_id: str = ""
    source_sha256: str = ""
    page_count: int = 0
    parser_policy: str = "auto_hybrid"
    structured_blocks: list[Any] = field(default_factory=list)
    evidence_index: dict[str, Any] = field(default_factory=dict)
    page_report: dict[str, Any] = field(default_factory=dict)
    media_dedup_manifest: dict[str, Any] = field(default_factory=dict)
    revision_ledger: list[dict[str, Any]] = field(default_factory=list)
    template_slots: list[dict[str, Any]] = field(default_factory=list)
    route_decisions: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    source_bytes: bytes = field(default=b"", repr=False)

    def to_evidence_index(self) -> dict[str, Any]:
        return dict(self.evidence_index)

    @property
    def blocks(self) -> list[Any]:
        return self.structured_blocks

    @property
    def full_text(self) -> str:
        return "\n".join(str(getattr(b, "text", "") or "") for b in self.structured_blocks)


class _DictResult(dict):
    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


@dataclass
class BundleTriageResult:
    pages: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"pages": self.pages, "warnings": self.warnings}


@dataclass
class DocumentAuditReport:
    ok: bool = True
    media_dedup_manifest: dict[str, Any] = field(default_factory=dict)
    cross_bidder: dict[str, Any] = field(default_factory=dict)
    anomalies: list[dict[str, Any]] = field(default_factory=list)
    template_slots: list[dict[str, Any]] = field(default_factory=list)
    revision_ledger: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


class DocumentHub:
    def __init__(
        self,
        *,
        source_parser: Any = None,
        vision_caller: Callable[..., Any] | None = None,
        engine_policy: str = "auto_hybrid",
        vision_concurrency: int = 4,
        visual_qa: VisualQAEngine | None = None,
    ) -> None:
        self.source_parser = source_parser
        self.vision_caller = vision_caller
        self.engine_policy = engine_policy
        self.vision_concurrency = max(1, min(int(vision_concurrency or 4), 6))
        self.visual_qa = visual_qa or VisualQAEngine()

    def parse_document(
        self,
        source: bytes | str | Path | None = None,
        data: bytes | None = None,
        *,
        filename: str = "",
        source_doc_id: str = "",
        parser_policy: str | None = None,
        material_kind: str = "",
        readonly_safe_strip: bool = True,
        vision_caller: Callable[..., Any] | None = None,
        **kwargs: Any,
    ) -> CanonicalDocument:
        raw: bytes | None = (
            data
            if isinstance(data, (bytes, bytearray))
            else (source if isinstance(source, (bytes, bytearray)) else None)
        )
        if raw is None and isinstance(source, (str, Path)) and Path(source).is_file():
            filename = filename or Path(source).name
            raw = Path(source).read_bytes()
        if raw is None:
            raise ValueError("document bytes required")
        raw = bytes(raw)
        name = filename or source_doc_id or "document"
        suffix = Path(name).suffix.lower()
        policy = parser_policy or self.engine_policy
        if suffix in SUPPORTED_DOCX or raw.startswith(b"PK\x03\x04"):
            if not zipfile.is_zipfile(io.BytesIO(raw)):
                raise ValueError("OOXML ZIP 结构无效")
            return parse_docx_document(raw, source_doc_id=source_doc_id or name, parser_policy=policy)
        if suffix in SUPPORTED_PDF or raw.startswith(b"%PDF"):
            parser = HybridDocumentParser(
                source_parser=self.source_parser,
                vision_caller=vision_caller or self.vision_caller,
                engine_policy=policy,
                vision_concurrency=self.vision_concurrency,
                material_kind=material_kind,
            )
            return parser.parse_hybrid(
                raw, filename=name, source_doc_id=source_doc_id or name, material_kind=material_kind, **kwargs
            )
        text = raw.decode("utf-8", "ignore")
        sha = __import__("hashlib").sha256(raw).hexdigest()
        evidence = EvidenceIndexWriter(
            source_doc_id=source_doc_id or name,
            source_sha256=sha,
            page_count=1,
            parser_policy=policy,
            coord_space="docx_block_order",
        )
        evidence.add_element(page_no=1, element_type="paragraph", text=text, parser_engine="source_parser")
        report = PageReportBuilder()
        report.add_page(1, "native_text", "source_parser", char_count=len(text))
        from core.services.parser_projection import StructuredBlock

        blocks = (
            [
                StructuredBlock(
                    kind="paragraph",
                    ordinal=1,
                    locator="段落1",
                    text=text,
                    heading_path="",
                    parser_engine="source_parser",
                    element_type="paragraph",
                )
            ]
            if text
            else []
        )
        return CanonicalDocument(
            source_doc_id=source_doc_id or name,
            source_sha256=sha,
            page_count=1,
            parser_policy=policy,
            structured_blocks=blocks,
            evidence_index=evidence.build(),
            page_report=report.build(),
            template_slots=extract_template_slots(blocks),
            source_bytes=raw,
        )

    def triage_bundle(
        self,
        pages: Iterable[Any],
        *,
        material_kind: str = "",
        vision_caller: Callable[..., Any] | None = None,
        concurrency: int | None = None,
        max_tokens: int = 1500,
    ) -> BundleTriageResult:
        engine = TwoStageVisionTriage(
            vision_caller=vision_caller or self.vision_caller,
            concurrency=concurrency or self.vision_concurrency,
            max_tokens=max_tokens,
        )
        return BundleTriageResult(
            pages=engine.run(pages, material_kind=material_kind),
            warnings=[] if engine.vision_caller else ["vision_caller_missing"],
        )

    def diff_documents(self, before: Any, after: Any, **kwargs: Any) -> Any:
        from core.services.workbench.review_graph.structured_diff import structured_diff

        return structured_diff(before, after, **kwargs)

    def audit_document(
        self,
        document: CanonicalDocument | bytes | str | Path,
        *,
        expected_bidder: str = "",
        reference_entities: Iterable[str] | None = None,
        visual_extracts: Iterable[dict[str, Any]] | None = None,
        required_entity_classes: Iterable[str] | None = None,
    ) -> DocumentAuditReport:
        if not isinstance(document, CanonicalDocument):
            document = self.parse_document(document)
        manifest = dict(document.media_dedup_manifest or {})
        if document.source_bytes and not manifest:
            manifest = media_manifest(document.source_bytes)
        cross = audit_cross_bidder_leaks(document.structured_blocks, expected_bidder, reference_entities or ())
        anomalies = list(cross.get("anomalies") or [])
        required = set(required_entity_classes or ())
        for idx, extract in enumerate(visual_extracts or ()):
            if not isinstance(extract, dict) or not required:
                continue
            klass = str(extract.get("image_entity_class") or extract.get("entity_class") or "other_scan")
            if klass not in required:
                anomalies.append(
                    {
                        "code": "EVIDENCE_CLASS_MISMATCH",
                        "severity": "blocking",
                        "auto_fixable": False,
                        "evidence": f"引用图片实体类型 {klass} 与要求 {sorted(required)} 不符",
                        "target_id": str(extract.get("image_id") or extract.get("element_id") or f"image-{idx + 1}"),
                    }
                )
        return DocumentAuditReport(
            ok=not anomalies,
            media_dedup_manifest=manifest,
            cross_bidder=dict(cross),
            anomalies=anomalies,
            template_slots=list(document.template_slots),
            revision_ledger=list(document.revision_ledger),
        )

    def verify_assembly_package(
        self, package: bytes | str | Path, *, expected_pages: int | None = None, run_visual_qa: bool = False
    ) -> dict[str, Any]:
        constraints = verify_docx_assembly_constraints(package)
        if not run_visual_qa or expected_pages is None:
            return {**constraints, "visual_qa_skipped": True, "warnings": ["visual_qa_skipped"]}
        return self.visual_qa.verify(package, expected_pages=expected_pages)
