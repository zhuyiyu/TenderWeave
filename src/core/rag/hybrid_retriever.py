"""Zero-container local dual-path HybridRetriever (scoped BM25 + local float32 cosine + RRF + optional rerank)."""

from __future__ import annotations

import array
import heapq
import math
import sys
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from core.errors import ScopeDeniedError
from core.rag.embedding_client import (
    MAX_RERANK_BYTES,
    EmbeddingEndpointConfig,
    GuardedRetrievalClient,
    RerankEndpointConfig,
    RetrievalClientError,
    canonical_embedding_fingerprint,
)
from core.rag.lexical import query_terms
from core.rag.types import (
    ALLOWED_PURPOSES,
    RRF_K,
    SOURCE_ROLE_PRIORITY,
    RetrievalQuery,
    RetrievalReceipt,
    RetrievalResult,
    RetrievedChunk,
)
from core.storage.rag_store import RetrievalStore

_NEEDS_BYTESWAP = sys.byteorder != "little"


class _RevStr:
    """Reverse string ordering so min-heap evicts lexicographically larger IDs on score ties."""

    __slots__ = ("value",)

    def __init__(self, value: str) -> None:
        self.value = value

    def __lt__(self, other: _RevStr) -> bool:
        return self.value > other.value

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _RevStr) and self.value == other.value


def _unpack_float32(blob: bytes, dimensions: int) -> array.array:
    vec = array.array("f")
    vec.frombytes(blob)
    if _NEEDS_BYTESWAP:
        vec.byteswap()
    if len(vec) != dimensions:
        raise ValueError("vector dimension mismatch")
    return vec


def _dot_product(lhs: array.array, rhs: array.array) -> float:
    total = math.fsum(a * b for a, b in zip(lhs, rhs))
    return total if math.isfinite(total) else -1.0


def _fingerprint_matches_config(gen_fp: str, config: EmbeddingEndpointConfig) -> bool:
    parts = gen_fp.split(":")
    if len(parts) != 3 or parts[0] != "emb-v1" or not parts[1].isdigit():
        return False
    dims = int(parts[1])
    if dims <= 0:
        return False
    try:
        expected = canonical_embedding_fingerprint(
            provider_id=config.provider_id,
            target=config.canonical_target,
            model_id=config.model_id,
            dimensions=dims,
            preprocess_version=config.preprocess_version,
        )
    except Exception:
        return False
    return expected == gen_fp


def _row_to_retrieved(
    row: dict[str, Any],
    *,
    score: float,
    lexical_rank: int | None = None,
    vector_rank: int | None = None,
    rerank_score: float | None = None,
) -> RetrievedChunk:
    return RetrievedChunk(
        chunk_id=str(row["chunk_id"]),
        source_doc_id=str(row["source_doc_id"]),
        source_version=int(row["source_version"]),
        source_kind=str(row["source_kind"]),
        source_sha256=str(row["source_sha256"]),
        version_label=str(row.get("version_label") or f"v{row['source_version']}"),
        origin_label=str(row.get("origin_label") or row["source_doc_id"]),
        chunk_kind=str(row["chunk_kind"]),
        heading_path=str(row.get("heading_path") or ""),
        page_or_section=str(row["page_or_section"]),
        raw_text=str(row["raw_text"]),
        header_anchor=dict(row.get("header_anchor") or {}),
        row_anchor=dict(row.get("row_anchor") or {}),
        unit_ids=[int(uid) for uid in row.get("unit_ids") or []],
        is_ocr_confirmed=bool(row.get("is_ocr_confirmed")),
        ocr_revision=int(row["ocr_revision"]) if row.get("ocr_revision") is not None else None,
        score=float(score),
        lexical_rank=lexical_rank,
        vector_rank=vector_rank,
        rerank_score=rerank_score,
    )


def _trim_for_rerank(query_text: str, texts: list[str]) -> list[str]:
    q_bytes = len(query_text.encode("utf-8"))
    remaining = max(1024, MAX_RERANK_BYTES - q_bytes - 512)
    per_doc = max(256, remaining // max(1, len(texts)))
    trimmed: list[str] = []
    for text in texts:
        encoded = text.encode("utf-8")
        if len(encoded) > per_doc:
            text = encoded[:per_doc].decode("utf-8", errors="ignore")
        trimmed.append(text)
    return trimmed


class HybridRetriever:
    """Scoped local hybrid retriever with zero-config lexical BM25 and safe degradation."""

    def __init__(
        self,
        store: RetrievalStore,
        *,
        client: GuardedRetrievalClient | None = None,
        embedding_config: EmbeddingEndpointConfig | None = None,
        rerank_config: RerankEndpointConfig | None = None,
    ) -> None:
        self.store = store
        self.client = client
        self.embedding_config = embedding_config
        self.rerank_config = rerank_config

    def _validate_query(self, req: RetrievalQuery) -> tuple[str, ...]:
        if req.scope.project_id != self.store.scope.project_id or req.scope.lot_id != self.store.scope.lot_id:
            raise ScopeDeniedError("检索作用域不匹配")
        if not req.actor or not req.actor.operator:
            raise ScopeDeniedError("检索主体未授权")
        if req.purpose not in ALLOWED_PURPOSES:
            raise ScopeDeniedError(f"不允许的检索用途: {req.purpose}")
        if req.include_unverified_ocr and req.purpose != "ocr_review":
            raise ScopeDeniedError("待核 OCR 仅限人工核验用途访问")
        roles = [role for role in req.source_roles if role in SOURCE_ROLE_PRIORITY]
        if not req.include_reference:
            roles = [role for role in roles if role != "reference"]
        if not roles:
            roles = ["procurement", "addendum", "response"]
        return tuple(dict.fromkeys(roles))

    def _vector_candidates(
        self,
        *,
        generation: dict[str, Any],
        req: RetrievalQuery,
        roles: tuple[str, ...],
        limit: int,
        operation_id: str,
        deadline: float | None,
        before_send: Callable[[], None] | None,
    ) -> tuple[list[tuple[float, dict[str, Any]]], str | None]:
        cfg = self.embedding_config
        if cfg is None or self.client is None:
            return [], None
        if not cfg.authorized:
            return [], "embedding_unauthorized"
        gen_id = str(generation["generation_id"])
        gen_fp = str(generation.get("embedding_fingerprint") or "")
        if not gen_fp:
            return [], "vector_index_missing"
        if not _fingerprint_matches_config(gen_fp, cfg):
            return [], "model_fingerprint_mismatch"
        embedded_chunks, total_chunks = self.store.count_scoped_embeddings(
            gen_id,
            gen_fp,
            source_roles=roles,
            active_version_only=req.active_version_only,
            include_reference=req.include_reference,
            source_doc_id=req.source_doc_id,
        )
        if total_chunks == 0:
            return [], "vector_index_missing"
        if embedded_chunks < total_chunks:
            return [], "vector_index_incomplete"
        try:
            packed = self.client.embed_texts(
                cfg,
                [req.query],
                operation_id=operation_id,
                deadline=deadline,
                before_send=before_send,
            )
        except RetrievalClientError as exc:
            return [], exc.code
        q_blob, q_dims, _ = packed[0]
        actual_fp = canonical_embedding_fingerprint(
            provider_id=cfg.provider_id,
            target=cfg.canonical_target,
            model_id=cfg.model_id,
            dimensions=q_dims,
            preprocess_version=cfg.preprocess_version,
        )
        if actual_fp != gen_fp:
            return [], "model_fingerprint_mismatch"
        q_vec = _unpack_float32(q_blob, q_dims)
        heap: list[tuple[float, _RevStr, dict[str, Any]]] = []
        for batch in self.store.iter_scoped_embeddings(
            gen_id,
            gen_fp,
            source_roles=roles,
            active_version_only=req.active_version_only,
            include_reference=req.include_reference,
            source_doc_id=req.source_doc_id,
            batch_size=512,
        ):
            for row, blob, dims in batch:
                if dims != q_dims or len(blob) != dims * 4:
                    continue
                score = _dot_product(q_vec, _unpack_float32(blob, dims))
                entry = (score, _RevStr(str(row["chunk_id"])), row)
                if len(heap) < limit:
                    heapq.heappush(heap, entry)
                elif (entry[0], entry[1]) > (heap[0][0], heap[0][1]):
                    heapq.heapreplace(heap, entry)
        ranked = [(score, row) for score, _, row in heap]
        ranked.sort(key=lambda item: (-item[0], str(item[1]["chunk_id"])))
        return ranked[:limit], None

    def retrieve(
        self,
        req: RetrievalQuery,
        *,
        operation_id: str | None = None,
        deadline: float | None = None,
        before_send: Callable[[], None] | None = None,
    ) -> RetrievalResult:
        roles = self._validate_query(req)
        budget = req.budget.normalized()
        terms, raw_terms = query_terms(req.query)
        op_id = operation_id or f"q-{uuid4().hex[:16]}"
        generation = self.store.latest_ready_generation()
        if generation is None:
            legacy = self.store.legacy_unit_candidates(
                raw_terms,
                source_roles=roles,
                active_version_only=req.active_version_only,
                include_reference=req.include_reference,
                source_doc_id=req.source_doc_id,
                limit=budget.lexical_limit,
            )
            selected, char_count = self._select_with_budget(
                [
                    _row_to_retrieved(row, score=score, lexical_rank=rank)
                    for rank, (score, row) in enumerate(legacy, start=1)
                ],
                top_k=budget.top_k,
                max_chars=budget.max_chars,
            )
            return RetrievalResult(
                items=selected,
                receipt=RetrievalReceipt(
                    mode="legacy_fallback",
                    degraded_reason="index_not_ready",
                    generation_id=None,
                    lexical_candidates=len(legacy),
                    vector_candidates=0,
                    reranked_candidates=0,
                    selected_count=len(selected),
                    char_count=char_count,
                    grants_evidence_authority=False,
                ),
            )

        gen_id = str(generation["generation_id"])
        lex_rows = self.store.scoped_lexical_candidates(
            gen_id,
            terms,
            raw_terms=raw_terms,
            source_roles=roles,
            active_version_only=req.active_version_only,
            include_reference=req.include_reference,
            source_doc_id=req.source_doc_id,
            limit=budget.lexical_limit,
        )
        vec_rows, vec_degraded = self._vector_candidates(
            generation=generation,
            req=req,
            roles=roles,
            limit=budget.vector_limit,
            operation_id=op_id,
            deadline=deadline,
            before_send=before_send,
        )
        fused = self._rrf_fuse(lex_rows, vec_rows)
        mode = "hybrid" if vec_rows else "lexical_only"
        degraded_reason = vec_degraded
        reranked_count = 0

        if (
            vec_degraded != "vector_index_incomplete"
            and self.rerank_config is not None and self.client is not None and fused
        ):
            if not self.rerank_config.authorized:
                degraded_reason = degraded_reason or "rerank_unauthorized"
            else:
                pool = fused[: budget.rerank_limit]
                docs = _trim_for_rerank(req.query, [item.raw_text for item in pool])
                try:
                    reranked = self.client.rerank(
                        self.rerank_config,
                        req.query,
                        docs,
                        operation_id=f"{op_id}-rr",
                        top_n=min(budget.top_k, len(pool)),
                        deadline=deadline,
                        before_send=before_send,
                    )
                except RetrievalClientError as exc:
                    degraded_reason = degraded_reason or exc.code
                else:
                    reranked_count = len(pool)
                    score_by_idx = dict(reranked)
                    reordered = [
                        RetrievedChunk(
                            **{
                                **item.__dict__,
                                "score": score_by_idx[idx],
                                "rerank_score": score_by_idx[idx],
                            }
                        )
                        for idx, item in enumerate(pool)
                        if idx in score_by_idx
                    ]
                    reordered.sort(
                        key=lambda item: (
                            -round(float(item.rerank_score or 0.0), 12),
                            SOURCE_ROLE_PRIORITY.get(item.source_kind, 9),
                            item.chunk_id,
                        )
                    )
                    used_ids = {item.chunk_id for item in reordered}
                    tail = [item for item in fused if item.chunk_id not in used_ids]
                    fused = reordered + tail
                    mode = "hybrid_reranked" if vec_rows else "lexical_reranked"

        selected, char_count = self._select_with_budget(
            fused,
            top_k=budget.top_k,
            max_chars=budget.max_chars,
        )
        return RetrievalResult(
            items=selected,
            receipt=RetrievalReceipt(
                mode=mode,
                degraded_reason=degraded_reason,
                generation_id=gen_id,
                lexical_candidates=len(lex_rows),
                vector_candidates=len(vec_rows),
                reranked_candidates=reranked_count,
                selected_count=len(selected),
                char_count=char_count,
                grants_evidence_authority=False,
            ),
        )

    @staticmethod
    def _rrf_fuse(
        lex_rows: list[tuple[float, dict[str, Any]]],
        vec_rows: list[tuple[float, dict[str, Any]]],
    ) -> list[RetrievedChunk]:
        by_id: dict[str, dict[str, Any]] = {}
        lex_rank_by_id: dict[str, int] = {}
        vec_rank_by_id: dict[str, int] = {}
        for rank, (_, row) in enumerate(lex_rows, start=1):
            cid = str(row["chunk_id"])
            by_id[cid] = row
            lex_rank_by_id[cid] = rank
        for rank, (_, row) in enumerate(vec_rows, start=1):
            cid = str(row["chunk_id"])
            by_id.setdefault(cid, row)
            vec_rank_by_id[cid] = rank
        merged: list[RetrievedChunk] = []
        for cid, row in by_id.items():
            l_rank = lex_rank_by_id.get(cid)
            v_rank = vec_rank_by_id.get(cid)
            score = (1.0 / (RRF_K + l_rank) if l_rank is not None else 0.0) + (
                1.0 / (RRF_K + v_rank) if v_rank is not None else 0.0
            )
            merged.append(
                _row_to_retrieved(row, score=score, lexical_rank=l_rank, vector_rank=v_rank)
            )
        merged.sort(
            key=lambda item: (
                -round(item.score, 12),
                SOURCE_ROLE_PRIORITY.get(item.source_kind, 9),
                item.chunk_id,
            )
        )
        return merged

    @staticmethod
    def _select_with_budget(
        candidates: list[RetrievedChunk], *, top_k: int, max_chars: int
    ) -> tuple[list[RetrievedChunk], int]:
        selected: list[RetrievedChunk] = []
        total_chars = 0
        for item in candidates:
            if len(selected) >= top_k:
                break
            length = len(item.raw_text)
            if selected and total_chars + length > max_chars:
                continue
            selected.append(item)
            total_chars += length
        return selected, total_chars
