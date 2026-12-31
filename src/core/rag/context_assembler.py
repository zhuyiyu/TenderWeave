"""Unified ContextAssembler with lane isolation, stable anchors, and R4 shadow comparison."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any

from core.errors import ScopeDeniedError
from core.rag.hybrid_retriever import HybridRetriever
from core.rag.types import (
    ALLOWED_PURPOSES,
    AnchorEntry,
    ContextAssemblyRequest,
    ContextBundle,
    ContextLaneBlock,
    RetrievalQuery,
    RetrievalReceipt,
    RetrievalResult,
    RetrievedChunk,
)
from core.security.prompt_guard import sanitize_untrusted_field, wrap_untrusted


def _lane_of(item: RetrievedChunk) -> str:
    if item.source_kind == "reference":
        return "reference"
    if item.is_ocr_confirmed:
        return "confirmed_ocr"
    return "authoritative"


def _anchor_prefix(lane: str) -> str:
    return {"authoritative": "A", "confirmed_ocr": "O", "reference": "R"}[lane]


class ContextAssembler:
    """Assemble scoped retrieval candidates into isolated untrusted lanes and stable anchors."""

    def __init__(self, retriever: HybridRetriever) -> None:
        self.retriever = retriever

    def assemble(
        self,
        req: ContextAssemblyRequest,
        *,
        operation_id: str | None = None,
        deadline: float | None = None,
        before_send: Callable[[], None] | None = None,
    ) -> ContextBundle:
        if req.purpose not in ALLOWED_PURPOSES:
            raise ScopeDeniedError(f"不允许的上下文装配用途: {req.purpose}")
        query = RetrievalQuery(
            scope=req.scope,
            actor=req.actor,
            purpose=req.purpose,
            query=req.query,
            source_roles=req.source_roles,
            active_version_only=req.active_version_only,
            budget=req.budget,
            include_reference=req.include_reference,
            include_unverified_ocr=req.include_unverified_ocr,
            source_doc_id=req.source_doc_id,
        )
        result = self.retriever.retrieve(
            query,
            operation_id=operation_id,
            deadline=deadline,
            before_send=before_send,
        )
        return self.assemble_from_result(req, result)

    @staticmethod
    def assemble_from_result(
        req: ContextAssemblyRequest, result: RetrievalResult
    ) -> ContextBundle:
        if req.purpose not in ALLOWED_PURPOSES:
            raise ScopeDeniedError(f"不允许的上下文装配用途: {req.purpose}")
        authoritative_blocks: list[ContextLaneBlock] = []
        confirmed_ocr_blocks: list[ContextLaneBlock] = []
        reference_blocks: list[ContextLaneBlock] = []
        anchors_by_lane: dict[str, list[AnchorEntry]] = {
            "authoritative": [],
            "confirmed_ocr": [],
            "reference": [],
        }
        counters = {"authoritative": 0, "confirmed_ocr": 0, "reference": 0}

        for item in result.items:
            lane = _lane_of(item)
            if lane == "reference" and not req.include_reference:
                continue
            counters[lane] += 1
            anchor_id = f"{_anchor_prefix(lane)}{counters[lane]}"
            safe_locator = sanitize_untrusted_field(item.page_or_section, max_length=160)
            safe_heading = sanitize_untrusted_field(item.heading_path, max_length=240)
            wrapped = wrap_untrusted(
                item.raw_text,
                doc_id=item.source_doc_id,
                project_id=req.scope.project_id,
                lot_id=req.scope.lot_id,
                doc_role=item.source_kind,
                version=item.version_label,
                page_or_section=item.page_or_section,
                sha256=item.source_sha256,
            ).text
            block = ContextLaneBlock(
                anchor_id=anchor_id,
                authority_lane=lane,
                source_doc_id=item.source_doc_id,
                page_or_section=safe_locator,
                heading_path=safe_heading,
                untrusted_text=wrapped,
                style_reference_only=(lane == "reference"),
                ocr_unverified=False,
                ocr_review_state="confirmed" if lane == "confirmed_ocr" else None,
                ocr_revision=item.ocr_revision if lane == "confirmed_ocr" else None,
            )
            anchor = AnchorEntry(
                anchor_id=anchor_id,
                chunk_id=item.chunk_id,
                source_doc_id=item.source_doc_id,
                source_version=item.source_version,
                source_sha256=item.source_sha256,
                source_kind=item.source_kind,
                page_or_section=item.page_or_section,
                heading_path=item.heading_path,
                unit_ids=list(item.unit_ids),
                header_anchor=dict(item.header_anchor),
                row_anchor=dict(item.row_anchor),
                authority_lane=lane,
                is_ocr_confirmed=(lane == "confirmed_ocr"),
                ocr_revision=item.ocr_revision if lane == "confirmed_ocr" else None,
            )
            anchors_by_lane[lane].append(anchor)
            if lane == "authoritative":
                authoritative_blocks.append(block)
            elif lane == "confirmed_ocr":
                confirmed_ocr_blocks.append(block)
            else:
                reference_blocks.append(block)

        anchor_index = (
            anchors_by_lane["authoritative"]
            + anchors_by_lane["confirmed_ocr"]
            + anchors_by_lane["reference"]
        )
        # Retrieval candidates and scores never grant evidence, pass, or sign-off authority.
        receipt: RetrievalReceipt = replace(
            result.receipt,
            selected_count=len(anchor_index),
            grants_evidence_authority=False,
        )
        return ContextBundle(
            purpose=req.purpose,
            authoritative_blocks=authoritative_blocks,
            confirmed_ocr_blocks=confirmed_ocr_blocks,
            reference_blocks=reference_blocks,
            anchor_index=anchor_index,
            receipt=receipt,
        )

    @staticmethod
    def render_prompt_lanes(bundle: ContextBundle) -> str:
        """Render isolated lanes with explicit authority labels for downstream R4 prompts."""
        sections: list[str] = []
        if bundle.authoritative_blocks:
            lines = ["[AUTHORITATIVE_CANDIDATES: 仅作检索候选上下文，不授予证据放行或签核权]"]
            for blk in bundle.authoritative_blocks:
                header = f"({blk.anchor_id}) {blk.source_doc_id} | {blk.page_or_section}"
                if blk.heading_path:
                    header = f"{header} | {blk.heading_path}"
                lines.append(header)
                lines.append(blk.untrusted_text)
            sections.append("\n".join(lines))
        if bundle.confirmed_ocr_blocks:
            lines = ["[CONFIRMED_OCR_CANDIDATES: 已人工确认 OCR，保留 OCR 来源与核验版本]"]
            for blk in bundle.confirmed_ocr_blocks:
                rev = f"ocr_rev={blk.ocr_revision}" if blk.ocr_revision is not None else "ocr_confirmed"
                lines.append(f"({blk.anchor_id}) {blk.source_doc_id} | {blk.page_or_section} | {rev}")
                lines.append(blk.untrusted_text)
            sections.append("\n".join(lines))
        if bundle.reference_blocks:
            lines = ["[STYLE_REFERENCE_ONLY: 仅供参考语体，严禁作为项目事实、资质或合规依据]"]
            for blk in bundle.reference_blocks:
                lines.append(f"({blk.anchor_id}) {blk.source_doc_id} | {blk.page_or_section}")
                lines.append(blk.untrusted_text)
            sections.append("\n".join(lines))
        return "\n\n".join(sections)


def compare_shadow_contexts(
    legacy_units: Sequence[Mapping[str, Any]],
    bundle: ContextBundle,
) -> dict[str, Any]:
    """Read-only R4 shadow comparison metrics between legacy unit assembly and ContextBundle."""
    legacy_docs = {
        str(unit.get("source_doc_id") or "")
        for unit in legacy_units
        if unit.get("source_doc_id")
    }
    legacy_uids = {
        int(unit["unit_id"])
        for unit in legacy_units
        if unit.get("unit_id") is not None
    }
    legacy_chars = sum(len(str(unit.get("raw_text") or "")) for unit in legacy_units)

    bundle_docs = {anchor.source_doc_id for anchor in bundle.anchor_index}
    bundle_uids = {uid for anchor in bundle.anchor_index for uid in anchor.unit_ids}
    bundle_blocks = (
        len(bundle.authoritative_blocks)
        + len(bundle.confirmed_ocr_blocks)
        + len(bundle.reference_blocks)
    )
    return {
        "purpose": bundle.purpose,
        "mode": bundle.receipt.mode,
        "degraded_reason": bundle.receipt.degraded_reason,
        "grants_evidence_authority": bundle.receipt.grants_evidence_authority,
        "legacy_unit_count": len(legacy_units),
        "legacy_char_count": legacy_chars,
        "bundle_block_count": bundle_blocks,
        "bundle_char_count": bundle.receipt.char_count,
        "authoritative_count": len(bundle.authoritative_blocks),
        "confirmed_ocr_count": len(bundle.confirmed_ocr_blocks),
        "reference_count": len(bundle.reference_blocks),
        "source_doc_overlap": sorted(legacy_docs & bundle_docs),
        "legacy_only_docs": sorted(legacy_docs - bundle_docs),
        "bundle_only_docs": sorted(bundle_docs - legacy_docs),
        "unit_id_overlap_count": len(legacy_uids & bundle_uids),
    }
