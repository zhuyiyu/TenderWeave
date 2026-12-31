"""Dual-DB (SQLite & PostgreSQL) scoped storage repository for v7 retrieval indexes."""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from core.errors import InvalidStateError
from core.models import Scope
from core.storage.contracts import ScopedConnection
from core.storage.db import utc_now
from core.storage.rag_lexical import (
    active_source_where,
    chunk_row_to_dict,
    legacy_unit_candidates as _legacy_unit_candidates,
    normalize_roles,
    scoped_lexical_candidates as _scoped_lexical_candidates,
)


@dataclass(frozen=True)
class IndexSourceSnapshot:
    source: dict[str, Any]
    units: list[dict[str, Any]]
    confirmed_ocr: list[dict[str, Any]]


class RetrievalStore:
    """Strictly scope-bound persistence for v7 chunks, lexical stats, and local embeddings."""

    def __init__(self, conn: ScopedConnection, scope: Scope) -> None:
        self.conn = conn
        self.scope = scope

    def begin_generation(
        self,
        *,
        chunker_version: str,
        chunk_target_chars: int,
        chunk_overlap_percent: int,
        embedding_fingerprint: str = "",
        generation_id: str | None = None,
    ) -> str:
        gen_id = generation_id or f"GEN-{uuid4().hex[:16]}"
        self.conn.execute(
            """INSERT INTO retrieval_index_generations(
                   project_id, lot_id, generation_id, chunker_version,
                   chunk_target_chars, chunk_overlap_percent, embedding_fingerprint,
                   state, source_count, chunk_count, created_at, published_at)
               VALUES(?, ?, ?, ?, ?, ?, ?, 'building', 0, 0, ?, NULL)
               ON CONFLICT(project_id, lot_id, generation_id) DO NOTHING""",
            (
                self.scope.project_id,
                self.scope.lot_id,
                gen_id,
                chunker_version,
                chunk_target_chars,
                chunk_overlap_percent,
                embedding_fingerprint,
                utc_now(),
            ),
        )
        return gen_id

    def write_chunks(
        self,
        generation_id: str,
        chunks: Iterable[Mapping[str, Any]],
        term_counts_by_chunk: Mapping[str, Mapping[str, int]],
    ) -> int:
        now = utc_now()
        written = 0
        for chunk in chunks:
            chunk_id = str(chunk["chunk_id"])
            self.conn.execute(
                """INSERT INTO source_chunks(
                       project_id, lot_id, chunk_id, generation_id, source_doc_id,
                       source_version, source_kind, source_sha256, chunker_version, ordinal,
                       chunk_kind, heading_path, page_or_section, raw_text, search_text,
                       header_anchor_json, row_anchor_json, unit_ids_json,
                       is_ocr_confirmed, ocr_revision, token_count, created_at)
                   VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(project_id, lot_id, chunk_id) DO UPDATE SET
                       generation_id=excluded.generation_id,
                       raw_text=excluded.raw_text,
                       search_text=excluded.search_text,
                       heading_path=excluded.heading_path,
                       header_anchor_json=excluded.header_anchor_json,
                       row_anchor_json=excluded.row_anchor_json,
                       unit_ids_json=excluded.unit_ids_json,
                       token_count=excluded.token_count""",
                (
                    self.scope.project_id,
                    self.scope.lot_id,
                    chunk_id,
                    generation_id,
                    str(chunk["source_doc_id"]),
                    int(chunk["source_version"]),
                    str(chunk["source_kind"]),
                    str(chunk["source_sha256"]),
                    str(chunk["chunker_version"]),
                    int(chunk["ordinal"]),
                    str(chunk["chunk_kind"]),
                    str(chunk.get("heading_path", "")),
                    str(chunk["page_or_section"]),
                    str(chunk["raw_text"]),
                    str(chunk["search_text"]),
                    json.dumps(chunk.get("header_anchor") or {}, ensure_ascii=False, sort_keys=True),
                    json.dumps(chunk.get("row_anchor") or {}, ensure_ascii=False, sort_keys=True),
                    json.dumps(chunk.get("unit_ids") or [], ensure_ascii=False),
                    1 if chunk.get("is_ocr_confirmed") else 0,
                    chunk.get("ocr_revision"),
                    int(chunk.get("token_count", 0)),
                    now,
                ),
            )
            for term, tf in term_counts_by_chunk.get(chunk_id, {}).items():
                if not term or tf <= 0:
                    continue
                self.conn.execute(
                    """INSERT INTO chunk_lex_terms(project_id, lot_id, term, chunk_id, generation_id, tf)
                       VALUES(?, ?, ?, ?, ?, ?)
                       ON CONFLICT(project_id, lot_id, term, chunk_id) DO UPDATE SET
                           generation_id=excluded.generation_id,
                           tf=excluded.tf""",
                    (self.scope.project_id, self.scope.lot_id, term, chunk_id, generation_id, int(tf)),
                )
            written += 1
        return written

    def write_embeddings(self, generation_id: str, embeddings: Iterable[Mapping[str, Any]]) -> int:
        now = utc_now()
        written = 0
        for row in embeddings:
            blob = bytes(row["vector_blob"])
            dims = int(row["dimensions"])
            if dims <= 0 or len(blob) != dims * 4:
                raise ValueError("invalid float32 embedding blob length")
            self.conn.execute(
                """INSERT INTO chunk_embeddings(
                       project_id, lot_id, chunk_id, model_fingerprint, generation_id,
                       provider_id, target, model_id, dimensions, preprocess_version,
                       vector_blob, l2_norm, created_at)
                   VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(project_id, lot_id, chunk_id, model_fingerprint) DO UPDATE SET
                       generation_id=excluded.generation_id,
                       vector_blob=excluded.vector_blob,
                       l2_norm=excluded.l2_norm,
                       created_at=excluded.created_at""",
                (
                    self.scope.project_id,
                    self.scope.lot_id,
                    str(row["chunk_id"]),
                    str(row["model_fingerprint"]),
                    generation_id,
                    str(row["provider_id"]),
                    str(row["target"]),
                    str(row["model_id"]),
                    dims,
                    str(row.get("preprocess_version", "v1")),
                    blob,
                    float(row["l2_norm"]),
                    now,
                ),
            )
            written += 1
        return written

    def _lock_generation_writes(self) -> None:
        if getattr(self.conn, "is_postgres", False):
            self.conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext('gaw-retrieval-index'), hashtext(?))",
                (f"{self.scope.project_id}:{self.scope.lot_id}",),
            )

    def reserve_generation(self, **settings: Any) -> str:
        """Reserve the newest build under the caller's write transaction."""
        self._lock_generation_writes()
        self.conn.execute(
            """UPDATE retrieval_index_generations SET state='superseded'
               WHERE project_id=? AND lot_id=? AND state='building'""",
            (self.scope.project_id, self.scope.lot_id),
        )
        return self.begin_generation(**settings)

    def require_building_generation(self, generation_id: str) -> None:
        self._lock_generation_writes()
        row = self.conn.execute(
            """SELECT state FROM retrieval_index_generations
               WHERE project_id=? AND lot_id=? AND generation_id=?""",
            (self.scope.project_id, self.scope.lot_id, generation_id),
        ).fetchone()
        if row is None or row["state"] != "building":
            raise InvalidStateError("检索索引构建已被替代")

    def publish_generation(
        self,
        generation_id: str,
        *,
        source_count: int,
        chunk_count: int,
        embedding_fingerprint: str | None = None,
    ) -> None:
        self.require_building_generation(generation_id)
        self.conn.execute(
            """UPDATE retrieval_index_generations
               SET state='ready', source_count=?, chunk_count=?, published_at=?,
                   embedding_fingerprint=COALESCE(?, embedding_fingerprint)
               WHERE project_id=? AND lot_id=? AND generation_id=?""",
            (source_count, chunk_count, utc_now(), embedding_fingerprint,
             self.scope.project_id, self.scope.lot_id, generation_id),
        )
        self.conn.execute(
            """UPDATE retrieval_index_generations SET state='superseded'
               WHERE project_id=? AND lot_id=? AND state='ready' AND generation_id<>?""",
            (self.scope.project_id, self.scope.lot_id, generation_id),
        )

    def fail_generation(self, generation_id: str) -> None:
        self.conn.execute(
            """UPDATE retrieval_index_generations SET state='failed'
               WHERE project_id=? AND lot_id=? AND generation_id=? AND state='building'""",
            (self.scope.project_id, self.scope.lot_id, generation_id),
        )

    def latest_ready_generation(self) -> dict[str, Any] | None:
        row = self.conn.execute(
            """SELECT generation_id, chunker_version, chunk_target_chars, chunk_overlap_percent,
                      embedding_fingerprint, state, source_count, chunk_count, created_at, published_at
               FROM retrieval_index_generations
               WHERE project_id=? AND lot_id=? AND state='ready'
               ORDER BY published_at DESC, generation_id DESC LIMIT 1""",
            (self.scope.project_id, self.scope.lot_id),
        ).fetchone()
        return dict(row) if row is not None else None

    def delete_source_chunks(self, source_doc_id: str) -> int:
        return self.conn.execute(
            "DELETE FROM source_chunks WHERE project_id=? AND lot_id=? AND source_doc_id=?",
            (self.scope.project_id, self.scope.lot_id, source_doc_id),
        ).rowcount

    def scoped_lexical_candidates(self, generation_id: str, terms: list[str], **kwargs: Any) -> list[tuple[float, dict[str, Any]]]:
        return _scoped_lexical_candidates(self.conn, self.scope, generation_id, terms, **kwargs)

    def legacy_unit_candidates(self, raw_terms: list[str], **kwargs: Any) -> list[tuple[float, dict[str, Any]]]:
        return _legacy_unit_candidates(self.conn, self.scope, raw_terms, **kwargs)

    def count_scoped_embeddings(
        self,
        generation_id: str,
        model_fingerprint: str,
        *,
        source_roles: Iterable[str],
        active_version_only: bool = True,
        include_reference: bool = False,
        source_doc_id: str | None = None,
    ) -> tuple[int, int]:
        """Return (embedded chunks, total chunks) from the same scoped snapshot."""
        roles = normalize_roles(source_roles, include_reference=include_reference)
        if not roles:
            return 0, 0
        where, params = active_source_where(
            self.scope, roles=roles, active_version_only=active_version_only, source_doc_id=source_doc_id
        )
        where.append("sc.generation_id = ?")
        params.append(generation_id)
        counts = self.conn.execute(
            f"""SELECT COUNT(ce.chunk_id) AS embedded, COUNT(*) AS total
                FROM source_chunks sc
                JOIN sources s ON s.project_id=sc.project_id AND s.lot_id=sc.lot_id
                     AND s.source_doc_id=sc.source_doc_id
                LEFT JOIN chunk_embeddings ce ON ce.project_id=sc.project_id AND ce.lot_id=sc.lot_id
                     AND ce.chunk_id=sc.chunk_id AND ce.generation_id=sc.generation_id
                     AND ce.model_fingerprint=?
                WHERE {' AND '.join(where)}""",
            [model_fingerprint, *params],
        ).fetchone()
        return int(counts["embedded"]), int(counts["total"])

    def iter_scoped_embeddings(
        self,
        generation_id: str,
        model_fingerprint: str,
        *,
        source_roles: Iterable[str],
        active_version_only: bool = True,
        include_reference: bool = False,
        source_doc_id: str | None = None,
        batch_size: int = 512,
    ) -> Iterator[list[tuple[dict[str, Any], bytes, int]]]:
        roles = normalize_roles(source_roles, include_reference=include_reference)
        if not roles:
            return
        where, params = active_source_where(
            self.scope, roles=roles, active_version_only=active_version_only, source_doc_id=source_doc_id
        )
        where.append("sc.generation_id = ?")
        params.append(generation_id)
        size = max(1, min(batch_size, 1024))
        last_chunk_id = ""
        while True:
            rows = self.conn.execute(
                f"""SELECT sc.chunk_id, sc.generation_id, sc.source_doc_id, sc.source_version,
                           sc.source_kind, sc.source_sha256, sc.chunker_version, sc.ordinal,
                           sc.chunk_kind, sc.heading_path, sc.page_or_section, sc.raw_text,
                           sc.search_text, sc.header_anchor_json, sc.row_anchor_json, sc.unit_ids_json,
                           sc.is_ocr_confirmed, sc.ocr_revision, sc.token_count,
                           s.version_label, s.origin_label, ce.vector_blob, ce.dimensions
                    FROM chunk_embeddings ce
                    JOIN source_chunks sc ON sc.project_id=ce.project_id AND sc.lot_id=ce.lot_id
                         AND sc.chunk_id=ce.chunk_id
                    JOIN sources s ON s.project_id=sc.project_id AND s.lot_id=sc.lot_id
                         AND s.source_doc_id=sc.source_doc_id
                    WHERE {' AND '.join(where)} AND ce.generation_id = ?
                          AND ce.model_fingerprint = ? AND sc.chunk_id > ?
                    ORDER BY sc.chunk_id ASC LIMIT ?""",
                [*params, generation_id, model_fingerprint, last_chunk_id, size],
            ).fetchall()
            if not rows:
                break
            batch = [(chunk_row_to_dict(row), bytes(row["vector_blob"]), int(row["dimensions"])) for row in rows]
            last_chunk_id = batch[-1][0]["chunk_id"]
            yield batch
            if len(batch) < size:
                break

    def snapshot_index_sources(self) -> list[IndexSourceSnapshot]:
        return [
            IndexSourceSnapshot(
                source,
                self.list_source_units_for_doc(source["source_doc_id"]),
                self.list_confirmed_ocr_for_doc(source["source_doc_id"]),
            )
            for source in self.list_active_sources_for_indexing()
        ]

    def list_active_sources_for_indexing(self) -> list[dict[str, Any]]:
        """List active (non-superseded) sources in this scope for v7 indexing."""
        rows = self.conn.execute(
            """SELECT s.source_doc_id, s.version, s.source_kind, s.relative_path,
                      s.origin_label, s.sha256, s.version_label
               FROM sources s
               WHERE s.project_id=? AND s.lot_id=?
                 AND substr(s.source_key,1,20) <> ?
                 AND NOT EXISTS (
                     SELECT 1 FROM sources newer
                     WHERE newer.project_id=s.project_id AND newer.lot_id=s.lot_id
                       AND newer.supersedes_source_doc_id=s.source_doc_id
                 )
               ORDER BY s.source_doc_id ASC""",
            (self.scope.project_id, self.scope.lot_id, "wb-tender-companion:"),
        ).fetchall()
        return [dict(row) for row in rows]

    def list_source_units_for_doc(self, source_doc_id: str) -> list[dict[str, Any]]:
        """List legacy source_units for one active source in deterministic ordinal order."""
        rows = self.conn.execute(
            """SELECT unit_id, source_doc_id, page_or_section, ordinal, raw_text, search_text
               FROM source_units
               WHERE project_id=? AND lot_id=? AND source_doc_id=?
               ORDER BY ordinal ASC, unit_id ASC""",
            (self.scope.project_id, self.scope.lot_id, source_doc_id),
        ).fetchall()
        return [dict(row) for row in rows]

    def list_confirmed_ocr_for_doc(self, source_doc_id: str) -> list[dict[str, Any]]:
        """List latest-revision human-confirmed OCR units only (never pending/discarded)."""
        rows = self.conn.execute(
            """SELECT u.ocr_unit_id, u.revision, u.physical_page_no, u.reading_order,
                      COALESCE(u.reviewed_text, u.raw_text) AS text
               FROM phase2b_ocr_units u
               WHERE u.project_id=? AND u.lot_id=? AND u.source_doc_id=?
                 AND u.revision = (
                     SELECT MAX(u2.revision) FROM phase2b_ocr_units u2
                     WHERE u2.project_id=u.project_id AND u2.lot_id=u.lot_id
                       AND u2.ocr_unit_id=u.ocr_unit_id
                 )
                 AND u.review_state = 'human_confirmed_ocr' AND TRIM(COALESCE(u.reviewed_by, '')) != ''
               ORDER BY u.physical_page_no ASC, u.reading_order ASC, u.ocr_unit_id ASC""",
            (self.scope.project_id, self.scope.lot_id, source_doc_id),
        ).fetchall()
        return [dict(row) for row in rows]
