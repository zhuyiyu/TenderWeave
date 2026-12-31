"""Business storage selection and shared project/lot repository operations."""

from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
from typing import Any

from core.models import ActorContext, Scope
from core.storage.contracts import ArtifactPayloadStore, BusinessDialect, ScopedConnection
from core.storage.db import ProjectPaths, open_project, utc_now
from core.storage.outputs import read_lot_bytes
from core.storage.postgres.business import PostgresArtifactPayloads, PostgresBusinessDialect
from core.storage.repository import Repository
from core.storage.sqlite.business import SqliteArtifactPayloads, SqliteBusinessDialect

_SQLITE = SqliteBusinessDialect()
_POSTGRES = PostgresBusinessDialect()


def configured_backend() -> str:
    return os.environ.get("GAW_DB_BACKEND", "sqlite").lower()


def db_bool(conn: Any, value: object) -> bool | int:
    """Serialize a boolean for the current backend's column type.

    PostgreSQL ``boolean`` columns reject integer ``0/1`` with
    ``DatatypeMismatch``; SQLite stores ``True/False`` as ``1/0`` and reads
    both back identically.  Wave 2's ``cache_hit`` must reuse this helper.
    """
    if getattr(conn, "is_postgres", False):
        return bool(value)
    return int(bool(value))


def postgres_backend():
    if configured_backend() == "postgres":
        from core.storage.postgres.backend import PostgresBackend

        return PostgresBackend()
    return None


def task_store(projects_root: Path, backend=None):
    if backend is not None or os.environ.get("GAW_DB_BACKEND", "sqlite") == "postgres":
        from core.storage.postgres.task_store import PostgresTaskStore

        return PostgresTaskStore(backend)
    from core.storage.sqlite.task_store import SqliteTaskStore

    return SqliteTaskStore(projects_root)


def open_scoped_repository(
    projects_root: Path, scope: Scope, actor: ActorContext,
) -> tuple[ProjectPaths, Any, Repository]:
    conn: Any
    backend = postgres_backend()
    if backend is not None:
        from core.storage.postgres.compat import PgCompatConnection
        from core.storage.postgres.repository import PostgresRepository

        paths = ProjectPaths.for_project(projects_root, scope.project_id)
        conn = PgCompatConnection(backend, scope, actor.operator)
        repo = PostgresRepository(paths, conn)
    else:
        paths, conn = open_project(projects_root, scope.project_id)
        repo = Repository(paths, conn)
    try:
        repo.get_lot(scope)
    except BaseException:
        conn.close()
        raise
    return paths, conn, repo


def enable_read_only_connection(conn) -> None:
    """Switch an already-scoped connection to read-only, fail closed."""
    from core.errors import InvalidStateError
    try:
        if getattr(conn, "is_postgres", False):
            conn.execute("SET TRANSACTION READ ONLY")
        else:
            conn.execute("PRAGMA query_only = ON")
            row = conn.execute("PRAGMA query_only").fetchone()
            if row is None or int(row[0]) != 1:
                raise InvalidStateError("无法建立只读连接，已终止本次读取",
                                        code="READONLY_UNAVAILABLE")
    except InvalidStateError:
        raise
    except Exception as exc:
        raise InvalidStateError("无法建立只读连接，已终止本次读取",
                                code="READONLY_UNAVAILABLE") from exc


def begin_transaction(conn) -> None:
    if not getattr(conn, "is_postgres", False):
        conn.execute("BEGIN IMMEDIATE")


def set_short_lock_wait(conn, timeout_ms: int = 2000) -> None:
    """Bound DB lock wait time to <=2s for lease and attempt helper transactions."""
    raw_ms = int(timeout_ms)
    bounded = max(1, min(2000, raw_ms))
    if getattr(conn, "is_postgres", False):
        conn.execute(f"SET LOCAL lock_timeout = '{bounded}ms'")
    else:
        conn.execute(f"PRAGMA busy_timeout = {0 if raw_ms <= 0 else bounded}")


def is_lock_busy_error(exc: BaseException) -> bool:
    """Distinguish transient DB lock contention from 0-row epoch loss."""
    import sqlite3

    if isinstance(exc, sqlite3.OperationalError):
        text = str(exc).lower()
        if "locked" in text or "busy" in text:
            return True
    if getattr(exc, "code", None) == "INVALID_STATE":
        details = getattr(exc, "details", None) or {}
        if details.get("cause") in {"LockNotAvailable", "DeadlockDetected", "OperationalError"}:
            return True
    return type(exc).__name__ in {"LockNotAvailable", "DeadlockDetected"}


def commit_transaction(conn) -> None:
    if getattr(conn, "is_postgres", False):
        conn.commit()
    else:
        conn.execute("COMMIT")


def commit_if_active_transaction(conn) -> None:
    """Commit PostgreSQL or active SQLite transaction before external cleanup."""
    if getattr(conn, "is_postgres", False) or getattr(conn, "in_transaction", False):
        commit_transaction(conn)


@contextmanager
def immediate_transaction_if_idle(conn):
    """Wrap idle SQLite connections in a short BEGIN IMMEDIATE transaction."""
    started_tx = not getattr(conn, "is_postgres", False) and not bool(getattr(conn, "in_transaction", False))
    if started_tx:
        conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if started_tx:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
        raise
    else:
        if started_tx:
            conn.execute("COMMIT")


def rollback_transaction(conn) -> None:
    if getattr(conn, "is_postgres", False):
        conn.rollback()
    else:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass


def lock_workbench_state(conn, scope: Scope) -> None:
    """Serialize PostgreSQL workbench writers on the shared lot state row."""
    if getattr(conn, "is_postgres", False):
        conn.execute(
            "SELECT baseline_revision FROM lot_workbench_state "
            "WHERE project_id=? AND lot_id=? FOR UPDATE",
            (scope.project_id, scope.lot_id),
        ).fetchone()


def read_workbench_task(conn, scope: Scope, task_id: str, *, lock: bool = False):
    suffix = " FOR UPDATE" if lock and getattr(conn, "is_postgres", False) else ""
    return conn.execute(
        "SELECT * FROM workbench_tasks WHERE project_id=? AND lot_id=? AND task_id=?" + suffix,
        (scope.project_id, scope.lot_id, task_id),
    ).fetchone()


def lock_latest_editor_document(conn, scope: Scope, kind: str, target_id: str):
    """Read the latest editor snapshot and lock its row where supported."""
    suffix = " FOR UPDATE" if getattr(conn, "is_postgres", False) else ""
    return conn.execute(
        "SELECT * FROM editor_documents WHERE project_id=? AND lot_id=? AND target_kind=? "
        "AND target_id=? ORDER BY revision DESC LIMIT 1" + suffix,
        (scope.project_id, scope.lot_id, kind, target_id),
    ).fetchone()


def open_worker_scope_connection(projects_root, scope: Scope, backend):
    if backend is not None:
        from core.storage.postgres.compat import PgCompatConnection
        return ProjectPaths.for_project(projects_root, scope.project_id), PgCompatConnection(backend, scope, "worker")
    return open_project(projects_root, scope.project_id)


def commit_scoped_worker_connection(conn) -> None:
    if getattr(conn, "is_postgres", False):
        conn.commit()


def ensure_legacy_editor_columns(conn) -> None:
    if getattr(conn, "is_postgres", False):
        return
    table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='editor_documents'").fetchone()
    if table is not None:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(editor_documents)")}
        if "body_links_json" not in columns:
            conn.execute("ALTER TABLE editor_documents ADD COLUMN body_links_json TEXT NOT NULL DEFAULT '[]'")


def register_workbench_worker_scope(conn, scope: Scope, now: str) -> None:
    if getattr(conn, "is_postgres", False):
        conn.execute("INSERT INTO worker_scopes(project_id,lot_id,next_attempt_at) VALUES(?,?,?) "
                     "ON CONFLICT(project_id,lot_id) DO NOTHING", (scope.project_id, scope.lot_id, now))


def dialect(conn: ScopedConnection) -> BusinessDialect:
    return _POSTGRES if getattr(conn, "is_postgres", False) else _SQLITE


def artifact_payloads(backend) -> ArtifactPayloadStore:
    if backend is not None:
        return PostgresArtifactPayloads(backend)
    return SqliteArtifactPayloads()


def read_assembly_review_payload(payloads: ArtifactPayloadStore, paths: ProjectPaths, scope: Scope,
                                 subject: str, artifact_id: str, key: str) -> bytes:
    if key.startswith("pg:"):
        return payloads.read(paths, scope, subject, artifact_id, key)
    return read_lot_bytes(paths, scope.lot_id, key)


def bind_media_revision(conn, scope, outline_revision, attachment_id, revision):
    conn.execute(
        """INSERT INTO outline_media_revision_members(
               project_id,lot_id,outline_revision,attachment_id,attachment_revision)
           VALUES(?,?,?,?,?) ON CONFLICT(project_id,lot_id,outline_revision,attachment_id)
           DO UPDATE SET attachment_revision=excluded.attachment_revision""",
        (scope.project_id, scope.lot_id, outline_revision, attachment_id, revision),
    )


def insert_placeholder_if_absent(conn, scope, placeholder_id, item_id, field_id, label):
    conn.execute(
        """INSERT INTO placeholders(project_id,lot_id,placeholder_id,item_id,field_id,label,
               value,state,revision,operator,source,updated_at)
           VALUES(?,?,?,?,?,?,NULL,'pending',1,NULL,NULL,?)
           ON CONFLICT(project_id,lot_id,placeholder_id) DO NOTHING""",
        (scope.project_id, scope.lot_id, placeholder_id, item_id, field_id, label, utc_now()),
    )


def project_store(projects_root, packs, *, raw_projects_root=None):
    if configured_backend() == "postgres":
        from core.storage.postgres.projects import PostgresProjects

        return PostgresProjects(projects_root, packs)
    from core.storage.sqlite.projects import SqliteProjects

    return SqliteProjects(projects_root, packs, raw_projects_root=raw_projects_root)


def session_store(projects_root, *, enabled, backend):
    if backend is not None:
        from core.storage.postgres.sessions import PostgresSessions

        return PostgresSessions(backend)
    from core.storage.sqlite.sessions import SqliteSessions

    return SqliteSessions(projects_root, enabled=enabled)


def open_workflow_checkpointer(paths: ProjectPaths, backend=None):
    if backend is not None:
        from core.storage.postgres.saver import open_postgres_saver

        return open_postgres_saver(backend.dsn, backend=backend)
    from core.storage.sqlite.saver import open_sqlite_saver

    return open_sqlite_saver(paths)
