"""Shared Core R4 context assembly, deterministic chapter batching, and scoped index sync."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import replace
from pathlib import PurePosixPath
from typing import Any

from core.models import ActorContext, Scope
from core.rag import (
    ContextAssembler,
    ContextAssemblyRequest,
    ContextBundle,
    GuardedRetrievalClient,
    HybridRetriever,
    IndexBuildReceipt,
    RetrievalBudget,
    ScopedIndexBuilder,
)
from core.rag.types import DEFAULT_CHUNK_OVERLAP_PERCENT, DEFAULT_CHUNK_TARGET_CHARS, DEFAULT_TOP_K
from core.security.prompt_guard import sanitize_untrusted_field, wrap_untrusted
from core.services.parser import SourceParser
from core.storage.db import ProjectPaths
from core.storage.originals import OriginalsStore
from core.storage.rag_store import IndexSourceSnapshot, RetrievalStore
from core.storage.worldirs import read_work_bytes, read_work_nested_bytes

logger = logging.getLogger(__name__)

_STRUCTURED_SUFFIXES = frozenset({".docx", ".xlsx", ".pdf", ".txt", ".md"})

# Derived embedded-image OCR units are persisted as ``source_units`` rows with
# this exact prefix.  They belong to the confirmed-OCR lane, never to the
# authoritative source-text lane, and can be recognised even on schema versions
# where ``source_units.meta_json`` does not exist yet.
EMBEDDED_OCR_TEXT_PREFIX = "[内嵌图片 OCR]"
_EMBEDDED_OCR_SHA_RE = re.compile(r"sha=([0-9a-fA-F]{12,64})")
_OPEN_UNTRUSTED_WRAP_RE = re.compile(r"^<untrusted_document_content\b[^>]*>\s*")
_CLOSE_UNTRUSTED_WRAP_RE = re.compile(r"\s*</untrusted_document_content>\s*$")


def is_embedded_ocr_text(text: Any) -> bool:
    value = _CLOSE_UNTRUSTED_WRAP_RE.sub(
        "", _OPEN_UNTRUSTED_WRAP_RE.sub("", str(text or "")))
    stripped = value.lstrip()
    return stripped.startswith(EMBEDDED_OCR_TEXT_PREFIX) and "sha=" in stripped[:240]


def embedded_ocr_sha(text: Any) -> str:
    matched = _EMBEDDED_OCR_SHA_RE.search(str(text or ""))
    return matched[1].lower() if matched else ""


class _EmbeddedOcrLaneStore(RetrievalStore):
    """Delegate to RetrievalStore while moving embedded OCR units to confirmed_ocr."""

    def __init__(self, store: RetrievalStore) -> None:
        self._store = store

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)

    def snapshot_index_sources(self) -> list[IndexSourceSnapshot]:
        snapshots: list[IndexSourceSnapshot] = []
        for entry in self._store.snapshot_index_sources():
            units: list[dict[str, Any]] = []
            confirmed = list(entry.confirmed_ocr)
            seen = {embedded_ocr_sha(item.get("text")) for item in confirmed}
            seen.discard("")
            for unit in entry.units:
                text = str(unit.get("raw_text") or "")
                if not is_embedded_ocr_text(text):
                    units.append(unit)
                    continue
                sha = embedded_ocr_sha(text)
                key = sha or f"unit-{unit.get('unit_id')}"
                if key in seen:
                    continue
                seen.add(key)
                ordinal = int(unit.get("ordinal") or len(confirmed) + 1)
                confirmed.append({
                    "ocr_unit_id": f"IMG-{key}",
                    "revision": 1,
                    "physical_page_no": max(1, ordinal),
                    "reading_order": ordinal,
                    "text": text,
                })
            snapshots.append(IndexSourceSnapshot(entry.source, units, confirmed))
        return snapshots


def embedded_ocr_lane_store(store: RetrievalStore) -> _EmbeddedOcrLaneStore:
    return _EmbeddedOcrLaneStore(store)


def _promote_embedded_ocr_lanes(bundle: ContextBundle) -> ContextBundle:
    """Move embedded-image OCR blocks into the confirmed-OCR lane.

    ``ContextAssembler`` puts reference sources before the OCR check, so bid
    OCR chunks would otherwise be rendered as style reference.  Promotion is
    explicit and preserves every anchor and locator.
    """
    moved = [
        block for block in (*bundle.authoritative_blocks, *bundle.reference_blocks)
        if is_embedded_ocr_text(block.untrusted_text)
    ]
    if not moved:
        return bundle
    moved_ids = {block.anchor_id for block in moved}
    promoted_blocks = [
        replace(block, authority_lane="confirmed_ocr", ocr_review_state="confirmed",
                ocr_revision=block.ocr_revision if block.ocr_revision is not None else 1)
        for block in moved
    ]
    anchors = [
        replace(anchor, authority_lane="confirmed_ocr", is_ocr_confirmed=True,
                ocr_revision=anchor.ocr_revision if anchor.ocr_revision is not None else 1)
        if anchor.anchor_id in moved_ids else anchor
        for anchor in bundle.anchor_index
    ]
    return ContextBundle(
        purpose=bundle.purpose,
        authoritative_blocks=[block for block in bundle.authoritative_blocks
                              if not is_embedded_ocr_text(block.untrusted_text)],
        confirmed_ocr_blocks=[*bundle.confirmed_ocr_blocks, *promoted_blocks],
        reference_blocks=[block for block in bundle.reference_blocks
                          if not is_embedded_ocr_text(block.untrusted_text)],
        anchor_index=anchors,
        receipt=bundle.receipt,
    )


def _drop_plain_reference_lane(bundle: ContextBundle) -> ContextBundle:
    """Hide plain style-reference text from generic source search.

    Generic ``/rag/search`` never opted into reference style text; only derived
    embedded-image OCR (already promoted to confirmed_ocr) may surface.
    """
    if not bundle.reference_blocks:
        return bundle
    anchors = [anchor for anchor in bundle.anchor_index
               if anchor.authority_lane != "reference"]
    return ContextBundle(
        purpose=bundle.purpose,
        authoritative_blocks=bundle.authoritative_blocks,
        confirmed_ocr_blocks=bundle.confirmed_ocr_blocks,
        reference_blocks=[],
        anchor_index=anchors,
        receipt=replace(bundle.receipt, selected_count=len(anchors)),
    )


def _escape_lane_text(text: Any) -> str:
    """Escape document/model text before it enters a prompt lane wrapper."""
    inner = _CLOSE_UNTRUSTED_WRAP_RE.sub(
        "", _OPEN_UNTRUSTED_WRAP_RE.sub("", str(text or "")))
    return (inner.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace("\x00", ""))


def resolve_retrieval_settings(settings_or_router: Any | None) -> dict[str, Any]:
    """Read D050 retrieval runtime settings safely; defaults to zero-outbound local lexical."""
    defaults: dict[str, Any] = {
        "embedding_config": None,
        "rerank_config": None,
        "chunk_target_chars": DEFAULT_CHUNK_TARGET_CHARS,
        "chunk_overlap_percent": DEFAULT_CHUNK_OVERLAP_PERCENT,
        "top_k": DEFAULT_TOP_K,
        "outbound_policy": None,
    }
    from core.services.outbound_http import active_engine

    if active_engine() == "agent":
        # Zero-API engine: retrieval and index rebuild are strictly local lexical,
        # never remote embedding or rerank even when settings/env configure them.
        return defaults
    if settings_or_router is None:
        return defaults
    fn = getattr(settings_or_router, "retrieval_runtime", None)
    if not callable(fn):
        return defaults
    try:
        raw_runtime = fn(load_keys=True)
        rt: dict[str, Any] = raw_runtime if isinstance(raw_runtime, dict) else {}
    except Exception:
        return defaults
    defaults.update(
        {
            "embedding_config": rt.get("embedding_config"),
            "rerank_config": rt.get("rerank_config"),
            "chunk_target_chars": int(rt.get("chunk_target_chars") or DEFAULT_CHUNK_TARGET_CHARS),
            "chunk_overlap_percent": int(rt.get("chunk_overlap_percent") or DEFAULT_CHUNK_OVERLAP_PERCENT),
            "top_k": int(rt.get("top_k") or DEFAULT_TOP_K),
            "outbound_policy": getattr(settings_or_router, "policy", None),
        }
    )
    return defaults


def load_registered_source_bytes(
    paths: ProjectPaths,
    scope: Scope,
    src: dict[str, Any],
) -> tuple[str, bytes] | None:
    """Safely read registered original or staged upload bytes via fd-anchored stores."""
    rel = str(src.get("relative_path") or "").strip()
    if not rel:
        return None
    parts = PurePosixPath(rel).parts
    filename = str(src.get("origin_label") or (parts[-1] if parts else "")).strip()
    if not filename or PurePosixPath(filename).suffix.lower() not in _STRUCTURED_SUFFIXES:
        return None
    data: bytes | None = None
    try:
        if len(parts) >= 3 and parts[0] == "01_originals" and parts[1] == scope.lot_id:
            data = OriginalsStore(paths).read_original(scope.lot_id, rel).data
        elif len(parts) >= 3 and parts[0] == "02_work" and parts[1] == scope.lot_id:
            inner = list(parts[2:])
            data = (
                read_work_bytes(paths, scope.lot_id, inner[0])
                if len(inner) == 1
                else read_work_nested_bytes(paths, scope.lot_id, inner)
            )
    except Exception:
        return None
    if data is None:
        return None
    expected_sha = str(src.get("sha256") or "")
    if expected_sha and hashlib.sha256(data).hexdigest() != expected_sha:
        return None
    return filename, data


def rebuild_scoped_index(
    conn: Any,
    paths: ProjectPaths,
    scope: Scope,
    *,
    settings: Any | None = None,
    operation_id: str | None = None,
    isolate_parser: bool = True,
    parser: SourceParser | None = None,
    units_only: bool = False,
) -> IndexBuildReceipt | None:
    """Idempotently rebuild scoped v7 retrieval generation (zero outbound by default)."""
    rt = resolve_retrieval_settings(settings)
    store = RetrievalStore(conn, scope)
    lane_store = embedded_ocr_lane_store(store)
    builder = ScopedIndexBuilder(
        chunk_target_chars=rt["chunk_target_chars"],
        chunk_overlap_percent=rt["chunk_overlap_percent"],
    )
    embedding_config = rt["embedding_config"]
    client = (
        GuardedRetrievalClient(policy=rt["outbound_policy"])
        if embedding_config is not None
        else None
    )

    def _loader(src: dict[str, Any]) -> tuple[str, bytes] | None:
        return load_registered_source_bytes(paths, scope, src)

    try:
        return builder.rebuild_from_store(
            lane_store,
            originals_loader=None if units_only else _loader,
            parser=parser,
            isolate_parser=isolate_parser,
            client=client,
            embedding_config=embedding_config,
            operation_id=operation_id,
            manage_transactions=True,
        )
    except Exception as exc:
        logger.warning("Scoped v7 index rebuild skipped safely (%s)", type(exc).__name__)
        return None


def assemble_context_bundle(
    conn: Any,
    scope: Scope,
    actor: ActorContext,
    *,
    purpose: str,
    query: str,
    source_roles: tuple[str, ...] = ("procurement", "addendum", "response"),
    settings: Any | None = None,
    active_version_only: bool = True,
    top_k: int | None = None,
    max_chars: int = 24000,
    include_reference: bool = False,
    include_unverified_ocr: bool = False,
    source_doc_id: str | None = None,
    operation_id: str | None = None,
) -> ContextBundle:
    """Assemble scoped retrieval candidates via the frozen R3 ContextAssembler."""
    rt = resolve_retrieval_settings(settings)
    store = RetrievalStore(conn, scope)
    client = (
        GuardedRetrievalClient(policy=rt["outbound_policy"])
        if (rt["embedding_config"] is not None or rt["rerank_config"] is not None)
        else None
    )
    retriever = HybridRetriever(
        store,
        client=client,
        embedding_config=rt["embedding_config"],
        rerank_config=rt["rerank_config"],
    )
    assembler = ContextAssembler(retriever)
    effective_top_k = top_k if top_k is not None else rt["top_k"]
    # Generic project-wide source search (the /rag/search endpoint and its CLI
    # twin) must also reach embedded-image OCR stored on reference bid sources.
    # Explicit role callers (copilot tender/vendor/bid) keep their strict lanes.
    generic_source_search = (
        purpose == "source_search"
        and not include_reference
        and tuple(source_roles) == ("procurement", "addendum", "response")
    )
    effective_roles = (
        tuple(dict.fromkeys((*source_roles, "reference")))
        if generic_source_search else source_roles
    )
    bundle = assembler.assemble(
        ContextAssemblyRequest(
            scope=scope,
            actor=actor,
            purpose=purpose,
            query=query,
            source_roles=effective_roles,
            active_version_only=active_version_only,
            budget=RetrievalBudget(top_k=effective_top_k, max_chars=max_chars),
            include_reference=include_reference or generic_source_search,
            include_unverified_ocr=include_unverified_ocr,
            source_doc_id=source_doc_id,
        ),
        operation_id=operation_id,
    )
    bundle = _promote_embedded_ocr_lanes(bundle)
    if generic_source_search:
        bundle = _drop_plain_reference_lane(bundle)
    return bundle


def _render_lanes_with_unit_tags(bundle: ContextBundle) -> str:
    """Render lanes with exact locators and injection-safe untrusted wrappers."""
    sections: list[str] = []
    lane_specs = (
        (bundle.authoritative_blocks, "[AUTHORITATIVE_CANDIDATES: 仅作检索候选上下文，不授予证据放行或签核权]",
         False, "authoritative_document"),
        (bundle.confirmed_ocr_blocks, "[CONFIRMED_OCR_CANDIDATES: 已人工确认 OCR，保留 OCR 来源与核验版本]",
         True, "embedded_image_ocr"),
        (bundle.reference_blocks, "[STYLE_REFERENCE_ONLY: 仅供参考语体，严禁作为项目事实、资质或合规依据]",
         False, "style_reference"),
    )
    for blocks, title, is_ocr, role in lane_specs:
        if not blocks:
            continue
        lines = [title]
        for blk in blocks:
            doc = sanitize_untrusted_field(blk.source_doc_id, max_length=64)
            loc = sanitize_untrusted_field(blk.page_or_section, max_length=160)
            hdr = f"({blk.anchor_id}) {doc} | {loc}"
            if blk.heading_path:
                hdr = f"{hdr} | {sanitize_untrusted_field(blk.heading_path, max_length=240)}"
            if is_ocr:
                hdr = f"{hdr} | ocr_rev={blk.ocr_revision}" if blk.ocr_revision is not None else f"{hdr} | ocr_confirmed"
            safe_anchor = sanitize_untrusted_field(blk.anchor_id, max_length=64)
            body = _escape_lane_text(blk.untrusted_text)
            lines.extend([
                hdr,
                f"[[UNIT doc={doc} page={loc}]]",
                f'<UNTRUSTED_DOC role="{role}" doc_id="{doc}" anchor="{safe_anchor}">\n'
                f"{body}\n</UNTRUSTED_DOC>",
            ])
        sections.append("\n".join(lines))
    return "\n\n".join(sections)


def bundle_to_prompt_payload(
    bundle: ContextBundle, *, allowed_doc_ids: set[str] | None = None, strip_reference: bool = False,
) -> dict[str, Any]:
    """Serialize ContextBundle into the Pack-safe payload with grants_evidence_authority=False."""
    effective = bundle
    if allowed_doc_ids is not None or strip_reference:
        def keep(doc_id: str) -> bool:
            return allowed_doc_ids is None or doc_id in allowed_doc_ids
        auth = [b for b in bundle.authoritative_blocks if keep(b.source_doc_id)]
        ocr = [b for b in bundle.confirmed_ocr_blocks if keep(b.source_doc_id)]
        refs = [] if strip_reference else [b for b in bundle.reference_blocks if keep(b.source_doc_id)]
        kept_ids = {b.anchor_id for b in (*auth, *ocr, *refs)}
        effective = ContextBundle(
            purpose=bundle.purpose, authoritative_blocks=auth, confirmed_ocr_blocks=ocr,
            reference_blocks=refs, anchor_index=[a for a in bundle.anchor_index if a.anchor_id in kept_ids],
            receipt=bundle.receipt,
        )
    all_blks = (*effective.authoritative_blocks, *effective.confirmed_ocr_blocks, *effective.reference_blocks)
    return {
        "purpose": effective.purpose,
        "rendered_lanes": _render_lanes_with_unit_tags(effective),
        "receipt": {
            "mode": effective.receipt.mode, "degraded_reason": effective.receipt.degraded_reason,
            "generation_id": effective.receipt.generation_id,
            "lexical_candidates": effective.receipt.lexical_candidates,
            "vector_candidates": effective.receipt.vector_candidates,
            "reranked_candidates": effective.receipt.reranked_candidates,
            "selected_count": len(effective.anchor_index),
            "char_count": sum(len(b.untrusted_text) for b in all_blks),
            "grants_evidence_authority": False,
        },
        "anchors": [
            {
                "anchor_id": a.anchor_id, "chunk_id": a.chunk_id, "source_doc_id": a.source_doc_id,
                "source_version": a.source_version, "source_kind": a.source_kind,
                "page_or_section": a.page_or_section, "heading_path": a.heading_path,
                "unit_ids": list(a.unit_ids), "authority_lane": a.authority_lane,
                "is_ocr_confirmed": a.is_ocr_confirmed, "ocr_revision": a.ocr_revision,
            }
            for a in effective.anchor_index
        ],
    }


def _wrap_batch_block(scope: Scope, item: dict[str, Any], anchor_id: str) -> str:
    safe_loc = sanitize_untrusted_field(item["page_or_section"], max_length=160)
    safe_head = sanitize_untrusted_field(item["heading_path"], max_length=240)
    wrapped = wrap_untrusted(
        item["raw_text"],
        doc_id=item["source_doc_id"],
        project_id=scope.project_id,
        lot_id=scope.lot_id,
        doc_role=item["source_kind"],
        version=item["version_label"],
        page_or_section=item["page_or_section"],
        sha256=item["source_sha256"],
    ).text
    header = f"({anchor_id}) {item['source_doc_id']} | {safe_loc}"
    if safe_head:
        header = f"{header} | {safe_head}"
    if item["is_ocr_confirmed"]:
        rev = f"ocr_rev={item['ocr_revision']}" if item["ocr_revision"] is not None else "ocr_confirmed"
        header = f"{header} | {rev}"
    unit_tag = f"[[UNIT doc={sanitize_untrusted_field(item['source_doc_id'], max_length=64)} page={safe_loc}]]"
    return f"{header}\n{unit_tag}\n{wrapped}"


def build_deterministic_chapter_batches(
    conn: Any,
    scope: Scope,
    *,
    source_roles: tuple[str, ...] = ("procurement", "addendum"),
    max_batch_chars: int = 24000,
    prioritize_doc_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Deterministically partition ALL active procurement+addendum chapters with zero drops."""
    store = RetrievalStore(conn, scope)
    active_sources = [
        src for src in store.list_active_sources_for_indexing()
        if str(src["source_kind"]) in source_roles
    ]
    if prioritize_doc_ids:
        active_sources.sort(
            key=lambda s: (0 if s["source_doc_id"] in prioritize_doc_ids else 1, str(s["source_doc_id"]))
        )
    if not active_sources:
        return []

    source_meta = {str(s["source_doc_id"]): s for s in active_sources}
    gen = store.latest_ready_generation()
    ordered_items: list[dict[str, Any]] = []
    coverage_source = "v7_chunks"

    if gen is not None:
        doc_ids = [str(s["source_doc_id"]) for s in active_sources]
        placeholders = ",".join("?" for _ in doc_ids)
        rows = conn.execute(
            f"""SELECT chunk_id, source_doc_id, source_version, source_kind, source_sha256,
                       ordinal, chunk_kind, heading_path, page_or_section, raw_text,
                       unit_ids_json, is_ocr_confirmed, ocr_revision
                FROM source_chunks
                WHERE project_id=? AND lot_id=? AND generation_id=?
                  AND source_doc_id IN ({placeholders})
                ORDER BY source_doc_id ASC, is_ocr_confirmed ASC, ordinal ASC""",
            (scope.project_id, scope.lot_id, gen["generation_id"], *doc_ids),
        ).fetchall()
        doc_order = {doc_id: idx for idx, doc_id in enumerate(doc_ids)}
        sorted_rows = sorted(
            (dict(r) for r in rows),
            key=lambda r: (doc_order.get(str(r["source_doc_id"]), 9999), int(r["is_ocr_confirmed"]), int(r["ordinal"])),
        )
        for row in sorted_rows:
            meta = source_meta[str(row["source_doc_id"])]
            ordered_items.append(
                {
                    "chunk_id": str(row["chunk_id"]),
                    "source_doc_id": str(row["source_doc_id"]),
                    "source_kind": str(row["source_kind"]),
                    "source_sha256": str(row["source_sha256"]),
                    "version_label": str(meta.get("version_label") or f"v{meta['version']}"),
                    "heading_path": str(row["heading_path"] or ""),
                    "page_or_section": str(row["page_or_section"] or ""),
                    "raw_text": str(row["raw_text"] or ""),
                    "unit_ids": json.loads(row["unit_ids_json"] or "[]"),
                    "is_ocr_confirmed": bool(row["is_ocr_confirmed"]),
                    "ocr_revision": int(row["ocr_revision"]) if row["ocr_revision"] is not None else None,
                }
            )

    indexed_docs = {item["source_doc_id"] for item in ordered_items}
    missing_sources = [src for src in active_sources if str(src["source_doc_id"]) not in indexed_docs]
    if missing_sources:
        coverage_source = "legacy_units" if not ordered_items else "v7_chunks+legacy_units"
        for src in missing_sources:
            doc_id = str(src["source_doc_id"])
            for unit in store.list_source_units_for_doc(doc_id):
                ordered_items.append(
                    {
                        "chunk_id": f"LEGACY-{doc_id}-{unit['unit_id']}",
                        "source_doc_id": doc_id,
                        "source_kind": str(src["source_kind"]),
                        "source_sha256": str(src["sha256"]),
                        "version_label": str(src.get("version_label") or f"v{src['version']}"),
                        "heading_path": str(unit["page_or_section"] or ""),
                        "page_or_section": str(unit["page_or_section"] or ""),
                        "raw_text": str(unit["raw_text"] or ""),
                        "unit_ids": [int(unit["unit_id"])],
                        "is_ocr_confirmed": False,
                        "ocr_revision": None,
                    }
                )
            for _idx, ocr in enumerate(store.list_confirmed_ocr_for_doc(doc_id), start=1):
                text = str(ocr.get("text") or "").strip()
                if not text:
                    continue
                ordered_items.append(
                    {
                        "chunk_id": f"OCR-{doc_id}-{ocr['ocr_unit_id']}-r{ocr['revision']}",
                        "source_doc_id": doc_id,
                        "source_kind": str(src["source_kind"]),
                        "source_sha256": str(src["sha256"]),
                        "version_label": str(src.get("version_label") or f"v{src['version']}"),
                        "heading_path": f"第{int(ocr['physical_page_no'])}页(OCR)",
                        "page_or_section": f"第{int(ocr['physical_page_no'])}页(OCR)",
                        "raw_text": text,
                        "unit_ids": [],
                        "is_ocr_confirmed": True,
                        "ocr_revision": int(ocr["revision"]),
                    }
                )
        doc_rank = {str(s["source_doc_id"]): idx for idx, s in enumerate(active_sources)}
        ordered_items.sort(key=lambda item: doc_rank.get(item["source_doc_id"], 9999))

    budget = max(1000, int(max_batch_chars))
    batches: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    current_chars = 0
    for item in ordered_items:
        item_len = len(item["raw_text"])
        if current and current_chars + item_len > budget:
            batches.append(current)
            current = []
            current_chars = 0
        current.append(item)
        current_chars += item_len
    if current:
        batches.append(current)

    total_batches = len(batches)
    result: list[dict[str, Any]] = []
    global_idx = 0
    for b_idx, group in enumerate(batches, start=1):
        rendered_blocks: list[str] = []
        headings: list[str] = []
        doc_ids_in_batch: list[str] = []
        chunk_ids: list[str] = []
        for item in group:
            global_idx += 1
            prefix = "O" if item["is_ocr_confirmed"] else "C"
            rendered_blocks.append(_wrap_batch_block(scope, item, f"{prefix}{global_idx}"))
            if item["heading_path"] and item["heading_path"] not in headings:
                headings.append(item["heading_path"])
            if item["source_doc_id"] not in doc_ids_in_batch:
                doc_ids_in_batch.append(item["source_doc_id"])
            chunk_ids.append(item["chunk_id"])
        result.append(
            {
                "batch_index": b_idx,
                "batch_count": total_batches,
                "coverage_mode": "deterministic_full_chapters",
                "coverage_source": coverage_source,
                "generation_id": gen["generation_id"] if gen is not None else None,
                "dropped_chapters": 0,
                "grants_evidence_authority": False,
                "source_doc_ids": doc_ids_in_batch,
                "heading_paths": headings,
                "chunk_ids": chunk_ids,
                "char_count": sum(len(item["raw_text"]) for item in group),
                "rendered_text": "\n\n".join(rendered_blocks),
            }
        )
    return result
