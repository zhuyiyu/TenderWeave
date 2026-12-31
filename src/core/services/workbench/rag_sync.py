"""Workbench RAG index synchronization and lazy backfill (V1.3 REQ-05)."""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from typing import Any

from core.errors import InvalidStateError
from core.rag.indexer import ScopedIndexBuilder
from core.rag.types import DEFAULT_CHUNK_OVERLAP_PERCENT, DEFAULT_CHUNK_TARGET_CHARS
from core.models import ActorContext, Scope
from core.services.context_assembly import embedded_ocr_lane_store, rebuild_scoped_index
from core.storage.business import open_scoped_repository
from core.storage.rag_store import RetrievalStore

logger = logging.getLogger(__name__)

_RAG_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_RAG_LOCKS_GUARD = threading.Lock()


def _scope_lock(scope: Scope) -> threading.Lock:
    key = (scope.project_id, scope.lot_id)
    with _RAG_LOCKS_GUARD:
        return _RAG_LOCKS.setdefault(key, threading.Lock())


def resolve_inline_chunker_settings(settings: Any) -> tuple[int, int]:
    """Read chunker settings without decrypting keys; fall back to defaults."""
    try:
        runtime = settings.retrieval_runtime(load_keys=False) if settings is not None else {}
        if isinstance(runtime, dict):
            return (
                int(runtime.get("chunk_target_chars") or DEFAULT_CHUNK_TARGET_CHARS),
                int(runtime.get("chunk_overlap_percent") or DEFAULT_CHUNK_OVERLAP_PERCENT),
            )
    except Exception as exc:
        logger.warning("workbench_rag_inline_settings_failed %s", type(exc).__name__)
    return DEFAULT_CHUNK_TARGET_CHARS, DEFAULT_CHUNK_OVERLAP_PERCENT


def sync_workbench_rag_index_inline(
    conn: Any,
    scope: Scope,
    *,
    chunk_target_chars: int,
    chunk_overlap_percent: int,
    operation_id: str,
) -> bool:
    """Build/publish the lexical generation inside the caller's transaction.

    Uses a SAVEPOINT so any failure is fully recoverable on SQLite and
    PostgreSQL, never opens a network client and never takes the process
    scope lock (no AB-BA with business writes).
    """
    conn.execute("SAVEPOINT workbench_rag_inline")
    try:
        store = embedded_ocr_lane_store(RetrievalStore(conn, scope))
        if not store.snapshot_index_sources():
            conn.execute("RELEASE SAVEPOINT workbench_rag_inline")
            return True
        builder = ScopedIndexBuilder(
            chunk_target_chars=chunk_target_chars,
            chunk_overlap_percent=chunk_overlap_percent,
        )
        builder.rebuild_from_store(
            store,
            originals_loader=None,
            client=None,
            embedding_config=None,
            operation_id=operation_id,
            manage_transactions=False,
        )
        conn.execute("RELEASE SAVEPOINT workbench_rag_inline")
        return True
    except Exception as exc:
        try:
            conn.execute("ROLLBACK TO SAVEPOINT workbench_rag_inline")
            conn.execute("RELEASE SAVEPOINT workbench_rag_inline")
        except Exception as cleanup_exc:
            logger.warning("workbench_rag_inline_cleanup_failed %s", type(cleanup_exc).__name__)
        logger.warning("workbench_rag_inline_failed %s", type(exc).__name__)
        return False


def _active_fingerprint(sources: list[dict[str, Any]]) -> str:
    rows = sorted(
        (str(item["source_doc_id"]), int(item["version"]), str(item["sha256"]))
        for item in sources
    )
    return hashlib.sha256(
        json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _generation_sources(conn: Any, scope: Scope, generation_id: str) -> list[tuple[str, int, str]]:
    rows = conn.execute(
        "SELECT DISTINCT source_doc_id,source_version,source_sha256 FROM source_chunks "
        "WHERE project_id=? AND lot_id=? AND generation_id=?",
        (scope.project_id, scope.lot_id, generation_id),
    ).fetchall()
    return sorted(
        (str(row["source_doc_id"]), int(row["source_version"]), str(row["source_sha256"]))
        for row in rows
    )


def _is_covered(conn: Any, scope: Scope, active: list[dict[str, Any]],
                generation: dict[str, Any] | None) -> bool:
    if generation is None:
        return False
    covered = _generation_sources(conn, scope, str(generation["generation_id"]))
    return covered == sorted(
        (str(item["source_doc_id"]), int(item["version"]), str(item["sha256"]))
        for item in active
    )


def sync_workbench_rag_index(
    repo: Any,
    scope: Scope,
    actor: ActorContext,
    *,
    settings: Any,
    operation_id: str,
    units_only: bool = False,
):
    """Rebuild the scoped retrieval generation outside the caller's transaction.

    Failures are logged without document text and never block ingestion.
    """
    try:
        paths, conn, _repo = open_scoped_repository(repo.projects_root, scope, actor)
    except Exception as exc:
        logger.warning("workbench_rag_sync_open_failed %s", type(exc).__name__)
        return None
    try:
        with _scope_lock(scope):
            return rebuild_scoped_index(
                conn, paths, scope, settings=settings,
                operation_id=operation_id, units_only=units_only,
            )
    except Exception as exc:
        logger.warning("workbench_rag_sync_failed %s", type(exc).__name__)
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


def ensure_workbench_rag_ready(
    repo: Any,
    scope: Scope,
    actor: ActorContext,
    *,
    settings: Any,
) -> str | None:
    """Lazily backfill a stale/missing lexical generation with (project, lot) locking."""
    try:
        paths, conn, _repo = open_scoped_repository(repo.projects_root, scope, actor)
    except Exception as exc:
        logger.warning("workbench_rag_ready_open_failed %s", type(exc).__name__)
        return None
    try:
        store = RetrievalStore(conn, scope)
        active = store.list_active_sources_for_indexing()
        if not active:
            return None
        if _is_covered(conn, scope, active, store.latest_ready_generation()):
            return None
    except Exception as exc:
        logger.warning("workbench_rag_ready_probe_failed %s", type(exc).__name__)
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass

    lock = _scope_lock(scope)
    with lock:
        try:
            paths, conn, _repo = open_scoped_repository(repo.projects_root, scope, actor)
        except Exception as exc:
            logger.warning("workbench_rag_ready_open_failed %s", type(exc).__name__)
            return None
        try:
            store = RetrievalStore(conn, scope)
            active = store.list_active_sources_for_indexing()
            if not active:
                return None
            generation = store.latest_ready_generation()
            if _is_covered(conn, scope, active, generation):
                return str(generation["generation_id"]) if generation else None
            try:
                receipt = rebuild_scoped_index(
                    conn, paths, scope, settings=settings,
                    operation_id=f"lazy-rag-{hashlib.sha256(_active_fingerprint(active).encode()).hexdigest()[:12]}",
                    units_only=True,
                )
            except InvalidStateError:
                generation = store.latest_ready_generation()
                return str(generation["generation_id"]) if generation else None
            return receipt.generation_id if receipt is not None else None
        except Exception as exc:
            logger.warning("workbench_rag_ready_build_failed %s", type(exc).__name__)
            return None
        finally:
            try:
                conn.close()
            except Exception:
                pass
