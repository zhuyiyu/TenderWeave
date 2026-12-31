"""Scoped v7 retrieval index builder with out-of-transaction batch embeddings."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from core.errors import InvalidStateError
from core.models import Scope
from core.rag.chunker import BiddingChunker
from core.rag.embedding_client import (
    MAX_EMBED_BATCH_BYTES,
    MAX_EMBED_BATCH_ITEMS,
    EmbeddingEndpointConfig,
    GuardedRetrievalClient,
    RetrievalClientError,
    canonical_embedding_fingerprint,
)
from core.rag.types import (
    CHUNKER_VERSION,
    DEFAULT_CHUNK_OVERLAP_PERCENT,
    DEFAULT_CHUNK_TARGET_CHARS,
    ChunkRecord,
)
from core.services.parser import SourceParser
from core.services.parser_projection import StructuredBlock, blocks_from_legacy_units
from core.storage.db import transaction
from core.storage.rag_store import IndexSourceSnapshot, RetrievalStore


@dataclass(frozen=True)
class IndexSourceInput:
    source_doc_id: str
    source_version: int
    source_kind: str
    source_sha256: str
    blocks: Sequence[StructuredBlock]
    is_ocr_confirmed: bool = False
    ocr_revision: int | None = None


@dataclass(frozen=True)
class IndexBuildReceipt:
    generation_id: str
    chunker_version: str
    chunk_target_chars: int
    chunk_overlap_percent: int
    source_count: int
    chunk_count: int
    embedded_count: int
    embedding_fingerprint: str
    degraded_reason: str | None = None


@dataclass(frozen=True)
class _PreparedGeneration:
    chunks: list[ChunkRecord]
    terms: dict[str, dict[str, int]]
    source_count: int
    embeddings: list[dict[str, Any]]
    fingerprint: str
    degraded_reason: str | None


def _clip_utf8(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def _iter_embed_batches(chunks: Sequence[ChunkRecord]) -> list[list[ChunkRecord]]:
    batches: list[list[ChunkRecord]] = []
    current: list[ChunkRecord] = []
    current_bytes = 0
    for chunk in chunks:
        text = _clip_utf8(chunk.search_text or chunk.raw_text, MAX_EMBED_BATCH_BYTES)
        size = len(text.encode("utf-8"))
        if current and (len(current) >= MAX_EMBED_BATCH_ITEMS or current_bytes + size > MAX_EMBED_BATCH_BYTES):
            batches.append(current)
            current = []
            current_bytes = 0
        current.append(chunk)
        current_bytes += size
    if current:
        batches.append(current)
    return batches


class ScopedIndexBuilder:
    """Build and atomically publish v7 scoped retrieval generations."""

    def __init__(
        self,
        *,
        chunk_target_chars: int = DEFAULT_CHUNK_TARGET_CHARS,
        chunk_overlap_percent: int = DEFAULT_CHUNK_OVERLAP_PERCENT,
        chunker_version: str = CHUNKER_VERSION,
    ) -> None:
        self.chunker = BiddingChunker(
            chunk_target_chars=chunk_target_chars,
            chunk_overlap_percent=chunk_overlap_percent,
            chunker_version=chunker_version,
        )

    def _compute_embeddings(
        self,
        chunks: Sequence[ChunkRecord],
        *,
        client: GuardedRetrievalClient | None,
        embedding_config: EmbeddingEndpointConfig | None,
        operation_id: str,
        deadline: float | None,
        before_send: Callable[[], None] | None,
    ) -> tuple[list[dict[str, Any]], str, str | None]:
        if embedding_config is None or client is None or not chunks:
            return [], "", None
        if not embedding_config.authorized:
            return [], "", "embedding_unauthorized"
        rows: list[dict[str, Any]] = []
        dims: int | None = None
        target = embedding_config.canonical_target
        for batch_idx, batch in enumerate(_iter_embed_batches(chunks), start=1):
            texts = [
                _clip_utf8(chunk.search_text or chunk.raw_text, MAX_EMBED_BATCH_BYTES)
                for chunk in batch
            ]
            try:
                vectors = client.embed_texts(
                    embedding_config,
                    texts,
                    operation_id=f"{operation_id}-b{batch_idx}",
                    deadline=deadline,
                    before_send=before_send,
                )
            except RetrievalClientError as exc:
                return [], "", exc.code
            for chunk, (blob, vec_dims, l2_norm) in zip(batch, vectors):
                if dims is None:
                    dims = vec_dims
                elif vec_dims != dims:
                    return [], "", "embedding_dimension_mismatch"
                rows.append({
                    "chunk_id": chunk.chunk_id,
                    "provider_id": embedding_config.provider_id,
                    "target": target,
                    "model_id": embedding_config.model_id,
                    "dimensions": vec_dims,
                    "preprocess_version": embedding_config.preprocess_version,
                    "vector_blob": blob,
                    "l2_norm": l2_norm,
                })
        if dims is None:
            return [], "", None
        fingerprint = canonical_embedding_fingerprint(
            provider_id=embedding_config.provider_id,
            target=target,
            model_id=embedding_config.model_id,
            dimensions=dims,
            preprocess_version=embedding_config.preprocess_version,
        )
        for row in rows:
            row["model_fingerprint"] = fingerprint
        return rows, fingerprint, None

    def _prepare_generation(
        self,
        scope: Scope,
        generation_id: str,
        sources: Sequence[IndexSourceInput],
        *,
        client: GuardedRetrievalClient | None,
        embedding_config: EmbeddingEndpointConfig | None,
        operation_id: str | None,
        deadline: float | None,
        before_send: Callable[[], None] | None,
    ) -> _PreparedGeneration:
        all_chunks: list[ChunkRecord] = []
        all_terms: dict[str, dict[str, int]] = {}
        seen_docs: set[str] = set()
        for src in sources:
            chunks, terms_map = self.chunker.chunk_blocks(
                project_id=scope.project_id,
                lot_id=scope.lot_id,
                source_doc_id=src.source_doc_id,
                source_version=src.source_version,
                source_kind=src.source_kind,
                source_sha256=src.source_sha256,
                blocks=src.blocks,
                is_ocr_confirmed=src.is_ocr_confirmed,
                ocr_revision=src.ocr_revision,
                generation_id=generation_id,
            )
            seen_docs.add(src.source_doc_id)
            all_chunks.extend(chunks)
            all_terms.update(terms_map)

        embedding_rows, fingerprint, degraded_reason = self._compute_embeddings(
            all_chunks,
            client=client,
            embedding_config=embedding_config,
            operation_id=operation_id or f"idx-{uuid4().hex[:16]}",
            deadline=deadline,
            before_send=before_send,
        )

        return _PreparedGeneration(
            all_chunks, all_terms, len(seen_docs), embedding_rows, fingerprint, degraded_reason,
        )

    def _publish_generation(
        self, store: RetrievalStore, generation_id: str, prepared: _PreparedGeneration,
    ) -> IndexBuildReceipt:
        store.write_chunks(
            generation_id, [chunk.to_storage_row() for chunk in prepared.chunks], prepared.terms,
        )
        embedded_count = store.write_embeddings(generation_id, prepared.embeddings)
        store.publish_generation(
            generation_id,
            source_count=prepared.source_count,
            chunk_count=len(prepared.chunks),
            embedding_fingerprint=prepared.fingerprint,
        )
        return IndexBuildReceipt(
            generation_id=generation_id,
            chunker_version=self.chunker.chunker_version,
            chunk_target_chars=self.chunker.chunk_target_chars,
            chunk_overlap_percent=self.chunker.chunk_overlap_percent,
            source_count=prepared.source_count,
            chunk_count=len(prepared.chunks),
            embedded_count=embedded_count,
            embedding_fingerprint=prepared.fingerprint,
            degraded_reason=prepared.degraded_reason,
        )

    def _chunker_settings(self) -> dict[str, Any]:
        return {
            "chunker_version": self.chunker.chunker_version,
            "chunk_target_chars": self.chunker.chunk_target_chars,
            "chunk_overlap_percent": self.chunker.chunk_overlap_percent,
        }

    def build_generation(
        self,
        store: RetrievalStore,
        sources: Sequence[IndexSourceInput],
        *,
        client: GuardedRetrievalClient | None = None,
        embedding_config: EmbeddingEndpointConfig | None = None,
        operation_id: str | None = None,
        deadline: float | None = None,
        before_send: Callable[[], None] | None = None,
    ) -> IndexBuildReceipt:
        """Build from explicit sources using the caller's transaction boundary."""
        generation_id = f"GEN-{uuid4().hex[:16]}"
        prepared = self._prepare_generation(
            store.scope, generation_id, sources, client=client, embedding_config=embedding_config,
            operation_id=operation_id, deadline=deadline, before_send=before_send,
        )
        store.begin_generation(
            generation_id=generation_id, embedding_fingerprint=prepared.fingerprint, **self._chunker_settings(),
        )
        try:
            return self._publish_generation(store, generation_id, prepared)
        except Exception:
            store.fail_generation(generation_id)
            raise

    def _project_sources(
        self,
        snapshot: Sequence[IndexSourceSnapshot],
        originals_loader: Callable[[dict[str, Any]], tuple[str, bytes] | None] | None,
        parser: SourceParser | None,
        isolate_parser: bool,
    ) -> list[IndexSourceInput]:
        source_inputs: list[IndexSourceInput] = []
        active_parser = parser or SourceParser()
        for entry in snapshot:
            src = entry.source
            doc_id = str(src["source_doc_id"])
            blocks: list[StructuredBlock] = []
            if originals_loader is not None:
                loaded = originals_loader(src)
                if loaded is not None:
                    filename, data = loaded
                    blocks, _ = active_parser.project_blocks(filename, data, isolate=isolate_parser)
            if not blocks:
                blocks = blocks_from_legacy_units(entry.units)
            if blocks:
                source_inputs.append(
                    IndexSourceInput(
                        source_doc_id=doc_id,
                        source_version=int(src["version"]),
                        source_kind=str(src["source_kind"]),
                        source_sha256=str(src["sha256"]),
                        blocks=blocks,
                        is_ocr_confirmed=False,
                        ocr_revision=None,
                    )
                )
            for idx, ocr in enumerate(entry.confirmed_ocr, start=1):
                text = str(ocr.get("text") or "").strip()
                if not text:
                    continue
                ocr_block = StructuredBlock(
                    kind="page",
                    ordinal=idx,
                    locator=f"第{int(ocr['physical_page_no'])}页(OCR)",
                    text=text,
                )
                source_inputs.append(
                    IndexSourceInput(
                        source_doc_id=doc_id,
                        source_version=int(src["version"]),
                        source_kind=str(src["source_kind"]),
                        source_sha256=str(src["sha256"]),
                        blocks=[ocr_block],
                        is_ocr_confirmed=True,
                        ocr_revision=int(ocr["revision"]),
                    )
                )
        return source_inputs

    def rebuild_from_store(
        self,
        store: RetrievalStore,
        *,
        originals_loader: Callable[[dict[str, Any]], tuple[str, bytes] | None] | None = None,
        parser: SourceParser | None = None,
        isolate_parser: bool = True,
        client: GuardedRetrievalClient | None = None,
        embedding_config: EmbeddingEndpointConfig | None = None,
        operation_id: str | None = None,
        deadline: float | None = None,
        before_send: Callable[[], None] | None = None,
        manage_transactions: bool = False,
    ) -> IndexBuildReceipt:
        """Rebuild from active originals, legacy units and human-confirmed OCR.

        Service callers opt into a short reservation transaction and a fenced publication
        transaction, with projection and embedding between them.
        """
        if not manage_transactions:
            sources = self._project_sources(
                store.snapshot_index_sources(), originals_loader, parser, isolate_parser,
            )
            return self.build_generation(
                store, sources, client=client, embedding_config=embedding_config,
                operation_id=operation_id, deadline=deadline, before_send=before_send,
            )

        with transaction(store.conn):
            generation_id = store.reserve_generation(**self._chunker_settings())
            snapshot = store.snapshot_index_sources()
        try:
            sources = self._project_sources(snapshot, originals_loader, parser, isolate_parser)
            prepared = self._prepare_generation(
                store.scope, generation_id, sources, client=client, embedding_config=embedding_config,
                operation_id=operation_id, deadline=deadline, before_send=before_send,
            )
            with transaction(store.conn):
                store.require_building_generation(generation_id)
                if store.snapshot_index_sources() != snapshot:
                    raise InvalidStateError("检索索引源已变化")
                return self._publish_generation(store, generation_id, prepared)
        except BaseException:
            # A failed PostgreSQL write must roll back before marking the reservation.
            with suppress(Exception), transaction(store.conn):
                store.fail_generation(generation_id)
            raise
