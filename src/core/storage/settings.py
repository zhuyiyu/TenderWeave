"""Transactional workspace settings and credentials for SQLite and PostgreSQL."""

from __future__ import annotations

import ctypes
import errno
import json
import os
import re
import sqlite3
import stat
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from operator import eq
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from core.errors import ScopeDeniedError, UpstreamUnavailableError
from core.plugins import DOCLING_ENABLED
from core.storage.platform import windows_settings, windows_sqlite
from core.storage.platform.sqlite_guard import require_sqlite_guard
from core.storage.settings_schema import (
    CREDENTIAL_METADATA,
    PG_MODE,
    PG_SCHEMA,
    PG_WORKSPACE,
    SCHEMA_VERSION,
    postgres_settings_policy,
    settings_tables,
)

if TYPE_CHECKING:
    from core.storage.postgres.backend import PostgresBackend

_DB = "settings.db"
_KEY = "master.key"
_MASTER_ENV = "GAW_SETTINGS_MASTER_KEY_FILE"
_KEY_ID = "v1"
_ENVELOPE_VERSION = 1
_BUILTIN = "builtin_gateway"
_PROVIDER_ID = re.compile(r"PRV-[0-9a-f]{32}\Z")
_CAPABILITIES = {"chat", "reasoning", "vision", "long_context"}
_PROVIDER_FIELDS = {"name", "base_url", "enabled", "allow_no_key", "catalog_policy"}
_SELECTION_KEYS = {
    "models.general",
    "models.fast",
    "models.extract",
    "models.draft",
    "models.review",
    "models.main",
    "models.tender_parse",
    "models.vendor_verify",
    "models.deviation",
    "models.draft_rewrite",
    "models.bid_review",
    "models.fresh_review_full",
    "models.copilot",
    *(f"models.stage.{i}" for i in range(1, 6)),
    "ocr.vision",
    "models.vision",
    "models.embedding",
    "models.rerank",
}
_RETRIEVAL_INT_BOUNDS = {
    "retrieval.chunk_target_chars": (200, 2600),
    "retrieval.chunk_overlap_percent": (0, 25),
    "retrieval.top_k": (1, 20),
}
_OVERRIDE_KEYS = _SELECTION_KEYS | {
    "models.timeout_secs",
    "models.max_retries",
    "models.client_ua",
    "ocr.mode",
    "ocr.docling.base_url",
    "ocr.docling.protocol",
    "ocr.allow_external_send",
    "ocr.dpi",
    "ocr.max_pages",
    "ocr.language",
    "ocr.page_timeout_secs",
    "documents.upload_mb",
    "documents.large_upload_mb",
    "documents.expanded_mb",
    "workbench.theme",
    "workbench.show_onboarding",
    "workbench.collapse_error_details",
    "workbench.deviation_export_default",
    "workbench.word_export_default",
    DOCLING_ENABLED,
    "workbench.repeat_table_header",
    "workbench.editor_default_view",
    "retrieval.enabled",
    "parsing.engine_policy",
    "parsing.vision.concurrency",
    "plugins.mineru.enabled",
    "parsing.mineru.protocol",
    "parsing.mineru.base_url",
    "rag.rerank.enabled",
    "rag.synonyms.custom_json",
    *_RETRIEVAL_INT_BOUNDS.keys(),
    "models.main",
    "models.tender_parse",
    "models.vendor_verify",
    "models.deviation",
    "models.draft_rewrite",
    "models.bid_review",
    "models.fresh_review_full",
    "models.copilot",
    "writing_prompts.chapter_draft",
    "writing_prompts.commercial_draft",
    "writing_prompts.inline_rewrite",
    "writing_prompts.outline_gen",
    "writing_prompts.deviation_draft",
}


def _psycopg_errors() -> tuple[type[BaseException], ...]:
    try:
        import psycopg
    except ImportError:
        return ()
    return (psycopg.Error,)


_STORAGE_FAILURES = (
    OSError,
    sqlite3.Error,
    ScopeDeniedError,
    UpstreamUnavailableError,
    *_psycopg_errors(),
)
_STORAGE_READ_FAILURES = (sqlite3.OperationalError, *_psycopg_errors())


def _writing_prompt_max_chars() -> int:
    """Single source of truth without a module-level import cycle."""
    from core.services.writing_prompts import MAX_CHARS as _MAX_CHARS

    return _MAX_CHARS


class SettingsError(Exception):
    def __init__(self, code: str, status: int = 422, details: dict | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.details = details


@dataclass
class SettingsSnapshot:
    workspace_id: str
    revision: int = 0
    last_mutation_at: str | None = None
    overrides: dict[str, Any] = field(default_factory=dict)
    providers: dict[str, dict] = field(default_factory=dict)
    models: dict[tuple[str, str], dict] = field(default_factory=dict)
    credentials: dict[tuple[str, str, str], dict] = field(default_factory=dict, repr=False)
    consent: dict | None = None
    review_consent: dict | None = None
    latest_by_slot: dict[str, dict] = field(default_factory=dict)


Mutator = Callable[[SettingsSnapshot], tuple[Any, list[tuple[str, dict]]]]


def _store_unavailable() -> SettingsError:
    return SettingsError("SETTINGS_STORE_UNAVAILABLE", 503)


def _credential_unavailable() -> SettingsError:
    return SettingsError("SETTINGS_CREDENTIAL_UNAVAILABLE", 503)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)


def _timestamp(value: datetime | str | None) -> str | None:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z") if isinstance(value, datetime) else value


def _file_stat(info: os.stat_result, modes: tuple[int, ...]) -> os.stat_result:
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_nlink != 1
        or stat.S_IMODE(info.st_mode) not in modes
    ):
        raise PermissionError("unsafe settings file")
    return info


def _file_at(directory: int, name: str) -> os.stat_result:
    return _file_stat(os.stat(name, dir_fd=directory, follow_symlinks=False), (0o600,))


def _check_sidecars(directory: int, name: str) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            _file_at(directory, f"{name}{suffix}")
        except FileNotFoundError:
            continue


def _read_master(path: str, directory: int | None = None) -> bytes:
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW"):
        raise PermissionError("private key ownership cannot be verified")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        _file_stat(os.fstat(fd), (0o400, 0o600))
        key = stream.read(33)
    if len(key) != 32:
        raise ValueError("invalid master key length")
    return key


def _publish(directory: int, source: str, destination: str) -> None:
    # A hard-link publication exposes a temporary link count of two and can
    # strand the winning key in that state if the writer crashes. Rename the
    # complete file without replacement instead.
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is None:
        raise OSError(errno.ENOTSUP, "exclusive private-file publication unavailable")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    rename_noreplace = 1
    if rename(directory, os.fsencode(source), directory, os.fsencode(destination), rename_noreplace):
        error = ctypes.get_errno()
        if error != errno.EEXIST:
            raise OSError(error, "private-file publication failed")
    os.fsync(directory)


@contextmanager
def _private_temp(directory: int) -> Iterator[tuple[str, int]]:
    name = f".new-{uuid4().hex}"
    fd = os.open(
        name,
        os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o600,
        dir_fd=directory,
    )
    try:
        _file_stat(os.fstat(fd), (0o600,))
        yield name, fd
    finally:
        os.close(fd)
        try:
            os.unlink(name, dir_fd=directory)
        except FileNotFoundError:
            pass


class SettingsRepository:
    def __init__(
        self,
        projects_root: Path,
        backend: PostgresBackend | None = None,
        *,
        raw_projects_root: Path | None = None,
    ) -> None:
        self.projects_root = Path(projects_root).absolute()
        raw = Path(raw_projects_root if raw_projects_root is not None else projects_root)
        if windows_sqlite.is_windows():
            raw = raw.expanduser()
        self.raw_projects_root = raw if raw.is_absolute() else Path.cwd() / raw
        self.backend = backend
        self._before_mutation: ContextVar[SettingsSnapshot | None] = ContextVar(
            "settings_before_mutation",
            default=None,
        )

    @contextmanager
    def _private_dir(self, *, create: bool = False) -> Iterator[int]:
        require_sqlite_guard()
        if create:
            self.projects_root.mkdir(mode=0o755, parents=True, exist_ok=True)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        root = os.open(self.projects_root, flags)
        try:
            root_stat = os.fstat(root)
            # SQLite canonicalizes its database path before creating a journal.
            # The parent must prevent other users from replacing .settings.
            if root_stat.st_uid != os.geteuid() or (root_stat.st_mode & 0o022 and not self._under_private_directory()):
                raise PermissionError("settings root is writable outside the service owner")
            if create:
                try:
                    os.mkdir(".settings", 0o700, dir_fd=root)
                except FileExistsError:
                    pass
            directory = os.open(".settings", flags, dir_fd=root)
            try:
                info = os.fstat(directory)
                if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
                    raise PermissionError("unsafe settings directory")
                if create:
                    os.fsync(root)
                yield directory
            finally:
                os.close(directory)
        finally:
            os.close(root)

    def _under_private_directory(self) -> bool:
        """A service-owned, non-traversable ancestor can isolate a shared-mode root."""
        euid = os.geteuid()
        parents = [path.lstat() for path in reversed(self.projects_root.parents)]
        private = False
        for info in parents:
            if not stat.S_ISDIR(info.st_mode) or info.st_uid not in {0, euid}:
                return False
            if not private and info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX:
                return False
            private |= info.st_uid == euid and not info.st_mode & 0o011
        return private

    @staticmethod
    @contextmanager
    def _sqlite(directory: int, name: str, *, write: bool) -> Iterator[sqlite3.Connection]:
        database = _file_at(directory, name)
        _check_sidecars(directory, name)
        mode = "rw" if write else "ro"
        path = f"file:/proc/self/fd/{directory}/{name}?mode={mode}"
        with closing(sqlite3.connect(path, timeout=5, isolation_level=None, uri=True)) as connection:
            opened = _file_at(directory, name)
            if (database.st_dev, database.st_ino) != (opened.st_dev, opened.st_ino):
                raise PermissionError("settings database identity changed")
            _check_sidecars(directory, name)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            if write:
                connection.execute("PRAGMA synchronous = FULL")
            else:
                connection.execute("PRAGMA query_only = ON")
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield connection
                _check_sidecars(directory, name)
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    def initialize(self) -> None:
        try:
            if self.backend is not None:
                self._initialize_postgres()
            elif windows_sqlite.is_windows():
                self._initialize_windows_sqlite()
            else:
                self._initialize_sqlite()
        except _STORAGE_FAILURES:
            raise _store_unavailable() from None

    def _prepare_sqlite_schema(self, connection) -> None:
        # V3 adds probe audit/projection tables.  CREATE IF NOT EXISTS
        # keeps v1/v2 workspaces and their encrypted key envelopes intact.
        for statement in settings_tables(postgres=False):
            connection.execute(statement)
        self._ensure_sqlite_cache_columns(connection)
        self._ensure_model_limit_columns(connection)
        version = connection.execute("SELECT schema_version FROM settings_state WHERE id = 1").fetchone()
        if version is not None and version[0] < SCHEMA_VERSION:
            connection.execute(
                "UPDATE settings_state SET schema_version = ? WHERE id = 1",
                (SCHEMA_VERSION,),
            )
        self._snapshot(connection, "read")

    def _initialize_sqlite(self) -> None:
        with self._private_dir(create=True) as directory:
            try:
                _file_at(directory, _DB)
            except FileNotFoundError:
                _check_sidecars(directory, _DB)
                with _private_temp(directory) as (name, fd):
                    with self._sqlite(directory, name, write=True) as connection:
                        for statement in settings_tables(postgres=False):
                            connection.execute(statement)
                        self._execute(
                            connection,
                            "INSERT INTO settings_state VALUES (1, ?, ?, 0, NULL)",
                            (
                                uuid4().hex,
                                SCHEMA_VERSION,
                            ),
                        )
                    os.fsync(fd)
                    _publish(directory, name, _DB)
            # A write-capable open can recover a hot journal left by a crash.
            with self._sqlite(directory, _DB, write=True) as connection:
                self._prepare_sqlite_schema(connection)

    def _initialize_windows_sqlite(self) -> None:
        with windows_settings.private_dir(self.raw_projects_root, create=True) as directory:
            if directory.probe_file(_DB) is None:
                directory.check_sidecars(_DB)
                with directory.create_temp() as temp:
                    with temp.open_sqlite() as connection:
                        for statement in settings_tables(postgres=False):
                            connection.execute(statement)
                        self._execute(
                            connection,
                            "INSERT INTO settings_state VALUES (1, ?, ?, 0, NULL)",
                            (
                                uuid4().hex,
                                SCHEMA_VERSION,
                            ),
                        )
                    temp.flush()
                    temp.publish(_DB)
            # A write-capable open can recover a hot journal left by a crash.
            with directory.open_sqlite(_DB, write=True) as connection:
                self._prepare_sqlite_schema(connection)

    @staticmethod
    def _ensure_sqlite_cache_columns(connection) -> None:
        columns = {
            "llm_invocation_logs": (
                ("cached_input_tokens", "INTEGER"),
                ("cache_write_tokens", "INTEGER"),
                ("cache_hit", "INTEGER NOT NULL DEFAULT 0"),
                ("reasoning_tokens", "INTEGER"),
            ),
            "llm_latest_by_slot": (
                ("cached_input_tokens", "INTEGER"),
                ("cache_write_tokens", "INTEGER"),
                ("cache_hit", "INTEGER DEFAULT 0"),
                ("reasoning_tokens", "INTEGER"),
            ),
        }
        for table, required in columns.items():
            existing = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            for name, ddl in required:
                if name not in existing:
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS llm_invocation_logs_time_slot ON llm_invocation_logs(created_at,slot,model_id)"
        )

    @staticmethod
    def _ensure_model_limit_columns(connection) -> None:
        """Add nullable positive limit columns to an existing SQLite store."""
        existing = {row[1] for row in connection.execute("PRAGMA table_info(settings_models)")}
        for name, ddl in (
            ("context_window", "INTEGER CHECK (context_window IS NULL OR context_window > 0)"),
            ("max_output_tokens", "INTEGER CHECK (max_output_tokens IS NULL OR max_output_tokens > 0)"),
        ):
            if name not in existing:
                connection.execute(f"ALTER TABLE settings_models ADD COLUMN {name} {ddl}")

    @staticmethod
    def _ensure_postgres_model_limit_columns(connection) -> None:
        for name in ("context_window", "max_output_tokens"):
            connection.execute(f"ALTER TABLE {PG_SCHEMA}.settings_models ADD COLUMN IF NOT EXISTS {name} integer")
            connection.execute(
                f"ALTER TABLE {PG_SCHEMA}.settings_models DROP CONSTRAINT IF EXISTS settings_models_{name}_check"
            )
            connection.execute(
                f"ALTER TABLE {PG_SCHEMA}.settings_models ADD CONSTRAINT "
                f"settings_models_{name}_check CHECK ({name} IS NULL OR {name} > 0)"
            )

    @staticmethod
    def _ensure_postgres_cache_columns(connection) -> None:
        for table in ("llm_invocation_logs", "llm_latest_by_slot"):
            connection.execute(f"ALTER TABLE {PG_SCHEMA}.{table} ADD COLUMN IF NOT EXISTS cached_input_tokens bigint")
            connection.execute(f"ALTER TABLE {PG_SCHEMA}.{table} ADD COLUMN IF NOT EXISTS cache_write_tokens bigint")
            connection.execute(
                f"ALTER TABLE {PG_SCHEMA}.{table} ADD COLUMN IF NOT EXISTS cache_hit boolean DEFAULT false"
            )
            connection.execute(f"ALTER TABLE {PG_SCHEMA}.{table} ADD COLUMN IF NOT EXISTS reasoning_tokens bigint")
        connection.execute(
            f"CREATE INDEX IF NOT EXISTS llm_invocation_logs_time_slot "
            f"ON {PG_SCHEMA}.llm_invocation_logs(created_at,slot,model_id)"
        )

    def _initialize_postgres(self) -> None:
        assert self.backend is not None
        with closing(self.backend.connect()) as raw_connection:
            connection = cast(Any, raw_connection)
            role = connection.execute(
                "SELECT current_user AS name, pg_catalog.quote_ident(current_user) AS quoted, "
                "rolsuper, rolbypassrls FROM pg_catalog.pg_roles WHERE rolname = current_user",
            ).fetchone()
            connection.commit()
            if role["name"] == "gaw_app":
                if role["rolsuper"] or role["rolbypassrls"]:
                    raise _store_unavailable()
                with connection.transaction():
                    connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                    self._pg_context(connection, "read")
                    self._snapshot(connection, "read")
                return
            with connection.transaction():
                connection.execute("SELECT pg_advisory_xact_lock(hashtext('gaw_settings:schema'))")
                relations = {
                    row["relname"]
                    for row in connection.execute(
                        "SELECT c.relname FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n "
                        "ON n.oid = c.relnamespace WHERE n.nspname = %s",
                        (PG_SCHEMA,),
                    )
                }
                if relations and "settings_state" not in relations:
                    raise _store_unavailable()
                connection.execute(f"CREATE SCHEMA IF NOT EXISTS {PG_SCHEMA}")
                for statement in settings_tables(postgres=True):
                    connection.execute(statement)
                self._ensure_postgres_cache_columns(connection)
                self._ensure_postgres_model_limit_columns(connection)
                app_exists = connection.execute(
                    "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'gaw_app') AS present",
                ).fetchone()["present"]
                for statement in postgres_settings_policy(role["quoted"], app_exists=app_exists):
                    connection.execute(statement)
                self._pg_context(connection, "initialize")
                connection.execute(
                    f"UPDATE {PG_SCHEMA}.settings_state SET schema_version = %s WHERE id = 1 AND schema_version < %s",
                    (SCHEMA_VERSION, SCHEMA_VERSION),
                )
                if not relations:
                    self._execute(
                        connection,
                        f"INSERT INTO {PG_SCHEMA}.settings_state VALUES (1, ?, ?, 0, NULL)",
                        (
                            uuid4().hex,
                            SCHEMA_VERSION,
                        ),
                    )
                self._state(connection)

    @staticmethod
    def _pg_context(connection: Any, mode: str) -> None:
        connection.execute(f"SELECT pg_catalog.set_config('{PG_MODE}', %s, true)", (mode,))

    @contextmanager
    def _transaction(self, mode: str, *, allow_uninitialized: bool = False) -> Iterator[Any]:
        try:
            if self.backend is None:
                with ExitStack() as stack:
                    try:
                        directory: Any = stack.enter_context(
                            windows_settings.private_dir(self.raw_projects_root, create=False)
                            if windows_sqlite.is_windows()
                            else self._private_dir()
                        )
                    except FileNotFoundError:
                        if not allow_uninitialized:
                            raise
                        yield None
                        return
                    connection_ctx = (
                        directory.open_sqlite(_DB, write=mode == "mutate")
                        if windows_sqlite.is_windows()
                        else self._sqlite(directory, _DB, write=mode == "mutate")
                    )
                    yield stack.enter_context(connection_ctx)
                return
            with closing(self.backend.connect()) as connection, connection.transaction():
                if mode != "mutate":
                    connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                self._pg_context(connection, mode)
                yield connection
        except _STORAGE_FAILURES:
            raise _store_unavailable() from None

    def _table(self, table: str) -> str:
        return f"{PG_SCHEMA}.{table}" if self.backend is not None else table

    def _execute(self, connection, query: str, parameters: tuple = ()):
        if self.backend is not None:
            query = query.replace("?", "%s")
        return connection.execute(query, parameters)

    def _state(self, connection, *, lock: bool = False):
        suffix = " FOR UPDATE" if lock and self.backend is not None else ""
        row = connection.execute(f"SELECT * FROM {self._table('settings_state')} WHERE id = 1{suffix}").fetchone()
        if row is None or row["schema_version"] != SCHEMA_VERSION:
            raise _store_unavailable()
        return row

    def _decode_json(self, value: Any) -> Any:
        return json.loads(value) if self.backend is None else value

    def _encode_json(self, value: Any) -> Any:
        if self.backend is None:
            return _json(value)
        try:
            from psycopg.types.json import Jsonb
        except ImportError:
            raise _store_unavailable() from None
        return Jsonb(value, dumps=_json)

    def _snapshot(self, connection, mode: str) -> SettingsSnapshot:
        state = self._state(connection)
        if self.backend is not None:
            connection.execute(f"SELECT pg_catalog.set_config('{PG_WORKSPACE}', %s, true)", (state["workspace_id"],))
            if mode == "mutate":
                state = self._state(connection, lock=True)
        snapshot = SettingsSnapshot(
            state["workspace_id"],
            state["config_revision"],
            _timestamp(state["last_mutation_at"]),
        )
        for row in connection.execute(f"SELECT key, value_json FROM {self._table('settings_overrides')}"):
            snapshot.overrides[row["key"]] = self._decode_json(row["value_json"])
        for row in connection.execute(f"SELECT provider_id, preset FROM {self._table('settings_providers')}"):
            snapshot.providers[row["provider_id"]] = {"preset": row["preset"]}
        for row in connection.execute(f"SELECT * FROM {self._table('settings_models')}"):
            snapshot.models[row["provider_id"], row["model_id"]] = {
                "model_id": row["model_id"],
                "alias": row["alias"],
                "enabled": bool(row["enabled"]),
                "capabilities": self._decode_json(row["capabilities_json"]),
                "origin": row["origin"],
                "context_window": row["context_window"],
                "max_output_tokens": row["max_output_tokens"],
            }
        table = "settings_credentials"
        if mode == "read" and self.backend is not None:
            table = "settings_credential_metadata"
        columns = CREDENTIAL_METADATA if mode == "read" else f"{CREDENTIAL_METADATA}, nonce, ciphertext"
        for row in connection.execute(f"SELECT {columns} FROM {self._table(table)}"):
            envelope = dict(row)
            owner = tuple(envelope.pop(key) for key in ("owner_kind", "owner_id", "credential_name"))
            snapshot.credentials[owner] = envelope
        row = connection.execute(f"SELECT * FROM {self._table('settings_vision_consent')} WHERE id = 1").fetchone()
        if row is not None:
            snapshot.consent = dict(row)
            snapshot.consent.pop("id")
            snapshot.consent["granted_at"] = _timestamp(snapshot.consent["granted_at"])
        row = connection.execute(
            f"SELECT * FROM {self._table('settings_review_visual_consent')} WHERE id = 1"
        ).fetchone()
        if row is not None:
            snapshot.review_consent = dict(row)
            snapshot.review_consent.pop("id")
            snapshot.review_consent["granted_at"] = _timestamp(snapshot.review_consent["granted_at"])
        try:
            for row in connection.execute(f"SELECT * FROM {self._table('llm_latest_by_slot')}"):
                snapshot.latest_by_slot[row["slot"]] = dict(row)
        except _STORAGE_READ_FAILURES:
            # Old/uninitialized settings stores may not have the v3 projection
            # table until initialize(); the view simply omits it.
            snapshot.latest_by_slot = {}
        snapshot.overrides = dict(sorted(snapshot.overrides.items()))
        snapshot.providers = dict(sorted(snapshot.providers.items()))
        snapshot.models = dict(sorted(snapshot.models.items()))
        snapshot.credentials = dict(sorted(snapshot.credentials.items()))
        return snapshot

    def record_probe(self, log: dict[str, Any]) -> None:
        """Persist one actual settings probe attempt and its latest projection."""
        slot = str(log.get("slot") or "main")
        if slot not in {
            "main",
            "fast",
            "tender_parse",
            "vendor_verify",
            "deviation",
            "draft_rewrite",
            "bid_review",
            "copilot",
        }:
            slot = "main"
        created_at = log.get("created_at") or _timestamp(datetime.now(UTC))
        values = (
            str(log["log_id"]),
            log.get("project_id"),
            log.get("lot_id"),
            slot,
            log.get("provider_id"),
            log.get("model_id"),
            str(log.get("status") or "error"),
            log.get("error_code"),
            log.get("input_tokens"),
            log.get("output_tokens"),
            log.get("latency_ms"),
            log.get("cached_input_tokens"),
            log.get("cache_write_tokens"),
            (bool(log.get("cache_hit")) if self.backend is not None else int(bool(log.get("cache_hit")))),
            log.get("reasoning_tokens"),
            created_at,
        )
        with self._transaction("mutate") as connection:
            if self.backend is None:
                connection.execute(
                    "INSERT OR REPLACE INTO llm_invocation_logs(log_id,project_id,lot_id,slot,provider_id,model_id,status,error_code,input_tokens,output_tokens,latency_ms,cached_input_tokens,cache_write_tokens,cache_hit,reasoning_tokens,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    values,
                )
                connection.execute(
                    "INSERT INTO llm_latest_by_slot(slot,log_id,provider_id,model_id,status,error_code,input_tokens,output_tokens,latency_ms,cached_input_tokens,cache_write_tokens,cache_hit,reasoning_tokens,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(slot) DO UPDATE SET "
                    "log_id=excluded.log_id,provider_id=excluded.provider_id,model_id=excluded.model_id,status=excluded.status,error_code=excluded.error_code,"
                    "input_tokens=excluded.input_tokens,output_tokens=excluded.output_tokens,latency_ms=excluded.latency_ms,created_at=excluded.created_at,"
                    "cached_input_tokens=excluded.cached_input_tokens,cache_write_tokens=excluded.cache_write_tokens,"
                    "cache_hit=excluded.cache_hit,reasoning_tokens=excluded.reasoning_tokens "
                    "WHERE excluded.created_at >= llm_latest_by_slot.created_at",
                    (slot, *values[:1], *values[4:]),
                )
            else:
                connection.execute(
                    f"INSERT INTO {PG_SCHEMA}.llm_invocation_logs(log_id,project_id,lot_id,slot,provider_id,model_id,status,error_code,input_tokens,output_tokens,latency_ms,cached_input_tokens,cache_write_tokens,cache_hit,reasoning_tokens,created_at) "
                    "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (log_id) DO NOTHING",
                    values,
                )
                connection.execute(
                    f"INSERT INTO {PG_SCHEMA}.llm_latest_by_slot(slot,log_id,provider_id,model_id,status,error_code,input_tokens,output_tokens,latency_ms,cached_input_tokens,cache_write_tokens,cache_hit,reasoning_tokens,created_at) "
                    "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (slot) DO UPDATE SET "
                    "log_id=EXCLUDED.log_id,provider_id=EXCLUDED.provider_id,model_id=EXCLUDED.model_id,status=EXCLUDED.status,error_code=EXCLUDED.error_code,"
                    "input_tokens=EXCLUDED.input_tokens,output_tokens=EXCLUDED.output_tokens,latency_ms=EXCLUDED.latency_ms,created_at=EXCLUDED.created_at,"
                    "cached_input_tokens=EXCLUDED.cached_input_tokens,cache_write_tokens=EXCLUDED.cache_write_tokens,"
                    "cache_hit=EXCLUDED.cache_hit,reasoning_tokens=EXCLUDED.reasoning_tokens "
                    "WHERE EXCLUDED.created_at >= llm_latest_by_slot.created_at",
                    (slot, *values[:1], *values[4:]),
                )

    def upsert_model_limits(self, provider_id: str, limits_by_model: dict[str, dict[str, int]]) -> int:
        """Backfill provider-discovered limits without bumping config_revision."""
        if not isinstance(provider_id, str) or not provider_id or not isinstance(limits_by_model, dict):
            return 0
        updates: list[tuple[int | None, int | None, str, str]] = []
        for model_id, limits in limits_by_model.items():
            if not isinstance(model_id, str) or not model_id or not isinstance(limits, dict):
                continue
            context = limits.get("context_window")
            maximum = limits.get("max_output_tokens")
            if context is not None and (type(context) is not int or not 1024 <= context <= 100_000_000):
                context = None
            if maximum is not None and (type(maximum) is not int or not 1 <= maximum <= 10_000_000):
                maximum = None
            if context is None and maximum is None:
                continue
            updates.append((context, maximum, provider_id, model_id))
        if not updates:
            return 0
        changed = 0
        with self._transaction("mutate") as connection:
            if self.backend is not None:
                state = self._state(connection)
                connection.execute(
                    "SELECT pg_catalog.set_config('gaw.settings_workspace_id', %s, true)",
                    (state["workspace_id"],),
                )
            for context, maximum, owner, model_id in updates:
                cursor = self._execute(
                    connection,
                    f"UPDATE {self._table('settings_models')} SET "
                    "context_window=COALESCE(?, context_window), "
                    "max_output_tokens=COALESCE(?, max_output_tokens) "
                    "WHERE provider_id=? AND model_id=?",
                    (context, maximum, owner, model_id),
                )
                changed += max(0, int(getattr(cursor, "rowcount", 0) or 0))
        return changed

    def query_cache_stats(self, days: int = 7) -> dict[str, Any]:
        """Aggregate 7-day cache/token telemetry with zero keys, ids or text."""
        days = max(1, min(int(days), 30))
        cutoff = datetime.now(UTC) - timedelta(days=days)
        cutoff_value: Any = (
            cutoff.isoformat(timespec="milliseconds").replace("+00:00", "Z") if self.backend is None else cutoff
        )
        placeholder = "?" if self.backend is None else "%s"
        with self._transaction("read") as connection:
            rows = connection.execute(
                f"SELECT slot,model_id,COUNT(*) AS total_calls,"
                "SUM(CASE WHEN cache_hit THEN 1 ELSE 0 END) AS local_cache_hits,"
                "COALESCE(SUM(input_tokens),0) AS sum_input_tokens,"
                "COALESCE(SUM(cached_input_tokens),0) AS sum_cached_input_tokens,"
                "COALESCE(SUM(cache_write_tokens),0) AS sum_cache_write_tokens,"
                "COALESCE(SUM(output_tokens),0) AS sum_output_tokens,"
                "COALESCE(SUM(reasoning_tokens),0) AS sum_reasoning_tokens "
                f"FROM {self._table('llm_invocation_logs')} WHERE created_at >= {placeholder} "
                "GROUP BY slot,model_id ORDER BY slot,model_id",
                (cutoff_value,),
            ).fetchall()
        items: list[dict[str, Any]] = []
        totals: dict[str, Any] = {
            "total_calls": 0,
            "local_cache_hits": 0,
            "sum_input_tokens": 0,
            "sum_cached_input_tokens": 0,
            "sum_cache_write_tokens": 0,
            "sum_output_tokens": 0,
            "sum_reasoning_tokens": 0,
        }
        for row in rows:
            data = dict(row)
            input_total = int(data.get("sum_input_tokens") or 0)
            cached_total = int(data.get("sum_cached_input_tokens") or 0)
            data = {
                "slot": str(data.get("slot") or "main"),
                "model_id": data.get("model_id"),
                "total_calls": int(data.get("total_calls") or 0),
                "local_cache_hits": int(data.get("local_cache_hits") or 0),
                "sum_input_tokens": input_total,
                "sum_cached_input_tokens": cached_total,
                "sum_cache_write_tokens": int(data.get("sum_cache_write_tokens") or 0),
                "cache_hit_ratio": (cached_total / input_total) if input_total > 0 else 0.0,
                "sum_output_tokens": int(data.get("sum_output_tokens") or 0),
                "sum_reasoning_tokens": int(data.get("sum_reasoning_tokens") or 0),
            }
            items.append(data)
            for key in totals:
                totals[key] += int(data[key])
        total_input = int(totals["sum_input_tokens"])
        totals["cache_hit_ratio"] = int(totals["sum_cached_input_tokens"]) / total_input if total_input > 0 else 0.0
        return {"days": days, "rows": items, "items": items, "totals": totals}

    def read(self, *, mode: str = "runtime", allow_uninitialized: bool = False) -> SettingsSnapshot:
        if mode not in {"read", "runtime", "probe"}:
            raise SettingsError("SETTINGS_INVALID_INPUT")
        # SQLite workspaces without a settings directory still inherit deployment defaults.
        # An existing directory with a damaged or missing database must fail closed.
        with self._transaction(mode, allow_uninitialized=allow_uninitialized) as connection:
            return self._snapshot(connection, mode) if connection is not None else SettingsSnapshot("")

    def update(self, expected_revision: int, actor_id: str, mutator: Mutator) -> tuple[SettingsSnapshot, Any]:
        if type(expected_revision) is not int or expected_revision < 0:
            raise SettingsError("SETTINGS_INVALID_INPUT")
        with self._transaction("mutate") as connection:
            before = self._snapshot(connection, "mutate")
            if expected_revision != before.revision:
                raise SettingsError("SETTINGS_REVISION_CONFLICT", 409, {"current_revision": before.revision})
            candidate = deepcopy(before)
            token = self._before_mutation.set(before)
            try:
                result, events = mutator(candidate)
            finally:
                self._before_mutation.reset(token)
            if not self._changed(before, candidate):
                return before, result
            if not events or not isinstance(actor_id, str) or not actor_id:
                raise SettingsError("SETTINGS_INVALID_INPUT")
            self._validate(candidate)
            revision = before.revision + 1
            now = _timestamp(datetime.now(UTC))
            self._persist(connection, before, candidate, revision, actor_id, now)
            request_id = uuid4().hex
            audit = self._table("settings_audit")
            for event_type, details in events:
                try:
                    if not isinstance(details, dict):
                        raise TypeError
                    encoded_details = self._encode_json(details)
                    if self.backend is not None:
                        _json(details)
                except (TypeError, ValueError):
                    raise SettingsError("SETTINGS_INVALID_INPUT") from None
                self._execute(
                    connection,
                    f"INSERT INTO {audit} (event_type, actor_id, occurred_at, config_revision, "
                    "request_id, details_json) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        event_type,
                        actor_id,
                        now,
                        revision,
                        request_id,
                        encoded_details,
                    ),
                )
            state = self._table("settings_state")
            changed = self._execute(
                connection,
                f"UPDATE {state} SET config_revision = ?, last_mutation_at = ? WHERE id = 1 AND config_revision = ?",
                (revision, now, expected_revision),
            )
            if changed.rowcount != 1:
                raise _store_unavailable()
            return self._snapshot(connection, "mutate"), result

    @staticmethod
    def _changed(before: SettingsSnapshot, candidate: SettingsSnapshot) -> bool:
        if (candidate.workspace_id, candidate.revision, candidate.last_mutation_at) != (
            before.workspace_id,
            before.revision,
            before.last_mutation_at,
        ):
            raise SettingsError("SETTINGS_INVALID_INPUT")
        try:
            return before != candidate or _json(before.overrides) != _json(candidate.overrides)
        except (TypeError, ValueError):
            raise SettingsError("SETTINGS_INVALID_INPUT") from None

    @staticmethod
    def _validate(candidate: SettingsSnapshot) -> None:
        invalid = SettingsError("SETTINGS_INVALID_INPUT")
        if len(candidate.providers) > 32:
            raise invalid
        providers = set(candidate.providers) | {_BUILTIN}
        for provider_id, row in candidate.providers.items():
            if not _PROVIDER_ID.fullmatch(provider_id) or not isinstance(row.get("preset"), str) or not row["preset"]:
                raise invalid
        for key, value in candidate.overrides.items():
            if key == DOCLING_ENABLED and type(value) is not bool:
                raise invalid
            if key.startswith("writing_prompts.") and (
                not isinstance(value, str) or len(value) > _writing_prompt_max_chars()
            ):
                raise invalid
            if key in _RETRIEVAL_INT_BOUNDS:
                low, high = _RETRIEVAL_INT_BOUNDS[key]
                if type(value) is not int or not (low <= value <= high):
                    raise invalid
            if key not in _OVERRIDE_KEYS:
                prefix, _, name = key.rpartition(".")
                if not prefix.startswith("provider.") or prefix[9:] not in providers or name not in _PROVIDER_FIELDS:
                    raise invalid
            if (
                key in _SELECTION_KEYS
                and isinstance(value, dict)
                and value.get("mode") == "selected"
                and (value.get("provider_id"), value.get("model_id")) not in candidate.models
            ):
                raise invalid
        if any(count > 512 for count in Counter(owner for owner, _ in candidate.models).values()):
            raise invalid
        for (provider_id, model_id), row in candidate.models.items():
            capabilities = row.get("capabilities")
            alias = row.get("alias")
            if (
                provider_id not in providers
                or row.get("model_id") != model_id
                or not 1 <= len(model_id) <= 128
                or any(c.isspace() or not c.isprintable() for c in model_id)
                or alias is not None
                and (not isinstance(alias, str) or len(alias) > 64)
                or type(row.get("enabled")) is not bool
                or row.get("origin") not in {"manual", "fetched"}
                or not isinstance(capabilities, (list, tuple))
                or any(not isinstance(c, str) or c not in _CAPABILITIES for c in capabilities)
            ):
                raise invalid
            context_window = row.get("context_window")
            max_output_tokens = row.get("max_output_tokens")
            if context_window is not None and (
                type(context_window) is not int or not 1024 <= context_window <= 100_000_000
            ):
                raise invalid
            if max_output_tokens is not None and (
                type(max_output_tokens) is not int or not 1 <= max_output_tokens <= 10_000_000
            ):
                raise invalid
        for (kind, owner_id, name), envelope in candidate.credentials.items():
            if (
                not name
                or kind not in {"provider", "docling", "mineru"}
                or (kind == "provider" and owner_id not in providers)
                or (kind in {"docling", "mineru"} and owner_id != "local")
                or not envelope.get("target")
            ):
                raise invalid
        consent = candidate.consent
        if consent is not None:
            provider_id, model_id = consent.get("provider_id"), consent.get("model_id")
            if (
                not isinstance(model_id, str)
                or not model_id
                or not consent.get("target")
                or not consent.get("notice_version")
            ):
                raise invalid
            # Existing deployment model IDs may be virtual under the built-in
            # provider. The resolver verifies the current target and authorization.
            if provider_id != _BUILTIN and (provider_id, model_id) not in candidate.models:
                raise invalid
        try:
            _json(candidate.overrides)
        except (TypeError, ValueError):
            raise invalid from None

    def _sync(
        self,
        connection,
        table: str,
        keys: tuple[str, ...],
        before: dict,
        after: dict,
        values: Callable[[Any], dict],
        *,
        same: Callable[[Any, Any], bool] = eq,
    ) -> None:
        table = self._table(table)
        where = " AND ".join(f"{key} = ?" for key in keys)
        for key in before.keys() - after.keys():
            primary = key if isinstance(key, tuple) else (key,)
            self._execute(connection, f"DELETE FROM {table} WHERE {where}", primary)
        for key, value in after.items():
            primary = key if isinstance(key, tuple) else (key,)
            if key in before:
                if same(value, before[key]):
                    continue
                fields = values(value)
                assignments = ", ".join(f"{field} = ?" for field in fields)
                self._execute(
                    connection, f"UPDATE {table} SET {assignments} WHERE {where}", (*fields.values(), *primary)
                )
            else:
                fields = values(value)
                columns = ", ".join((*keys, *fields))
                placeholders = ", ".join("?" for _ in range(len(keys) + len(fields)))
                self._execute(
                    connection, f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", (*primary, *fields.values())
                )

    def _persist(
        self,
        connection,
        before: SettingsSnapshot,
        candidate: SettingsSnapshot,
        revision: int,
        actor: str,
        now: str | None,
    ) -> None:
        updated = {"updated_by": actor, "updated_at": now, "updated_revision": revision}
        created = {"created_by": actor, "created_at": now, "created_revision": revision}
        if any(
            candidate.providers[key] != before.providers[key]
            for key in candidate.providers.keys() & before.providers.keys()
        ):
            raise SettingsError("SETTINGS_INVALID_INPUT")
        self._sync(
            connection,
            "settings_overrides",
            ("key",),
            before.overrides,
            candidate.overrides,
            lambda value: {"value_json": self._encode_json(value), **updated},
            same=lambda left, right: _json(left) == _json(right),
        )
        self._sync(
            connection,
            "settings_providers",
            ("provider_id",),
            before.providers,
            candidate.providers,
            lambda row: {"preset": row["preset"], **created, **updated},
        )
        self._sync(
            connection,
            "settings_models",
            ("provider_id", "model_id"),
            before.models,
            candidate.models,
            lambda row: {
                "alias": row.get("alias"),
                "enabled": row["enabled"],
                "capabilities_json": self._encode_json(row["capabilities"]),
                "origin": row["origin"],
                "context_window": row.get("context_window"),
                "max_output_tokens": row.get("max_output_tokens"),
                "updated_revision": revision,
            },
        )
        self._sync(
            connection,
            "settings_credentials",
            ("owner_kind", "owner_id", "credential_name"),
            before.credentials,
            candidate.credentials,
            lambda row: {
                "envelope_version": row["envelope_version"],
                "key_id": row["key_id"],
                "nonce": row["nonce"],
                "ciphertext": row["ciphertext"],
                "target": row["target"],
                "updated_revision": revision,
            },
        )
        self._sync(
            connection,
            "settings_vision_consent",
            ("id",),
            {1: before.consent} if before.consent is not None else {},
            {1: candidate.consent} if candidate.consent is not None else {},
            lambda row: {
                "provider_id": row["provider_id"],
                "target": row["target"],
                "model_id": row["model_id"],
                "notice_version": row["notice_version"],
                "granted_by": actor,
                "granted_at": now,
                "granted_revision": revision,
            },
        )
        self._sync(
            connection,
            "settings_review_visual_consent",
            ("id",),
            {1: before.review_consent} if before.review_consent is not None else {},
            {1: candidate.review_consent} if candidate.review_consent is not None else {},
            lambda row: {
                "provider_id": row["provider_id"],
                "target": row["target"],
                "model_id": row["model_id"],
                "notice_version": row["notice_version"],
                "granted_by": actor,
                "granted_at": now,
                "granted_revision": revision,
            },
        )

    def _windows_local_master(self, directory: Any, *, ciphertext_exists: bool) -> bytes:
        try:
            return directory.read_master_key()
        except FileNotFoundError:
            if ciphertext_exists:
                raise _credential_unavailable() from None
        with directory.create_temp() as temp:
            temp.write(os.urandom(32))
            temp.flush()
            temp.publish(_KEY)
        return directory.read_master_key()

    def _windows_master(self, snapshot: SettingsSnapshot, *, create: bool) -> bytes:
        try:
            configured = os.environ.get(_MASTER_ENV)
            if configured is not None:
                return windows_settings.read_master_key_file(Path(configured))
            with windows_settings.private_dir(self.raw_projects_root, create=False) as directory:
                try:
                    return directory.read_master_key()
                except FileNotFoundError:
                    if not create or snapshot.credentials:
                        raise _credential_unavailable() from None
                before = self._before_mutation.get()
                if before is not None:
                    return self._windows_local_master(directory, ciphertext_exists=bool(before.credentials))
                with self._transaction("mutate") as connection:
                    current = self._snapshot(connection, "mutate")
                    if current.workspace_id != snapshot.workspace_id:
                        raise _credential_unavailable()
                    return self._windows_local_master(directory, ciphertext_exists=bool(current.credentials))
        except (OSError, ValueError, SettingsError, ScopeDeniedError):
            raise _credential_unavailable() from None

    def _local_master(self, directory: int, *, ciphertext_exists: bool) -> bytes:
        try:
            return _read_master(_KEY, directory)
        except FileNotFoundError:
            if ciphertext_exists:
                raise _credential_unavailable() from None
        with _private_temp(directory) as (name, fd):
            key = os.urandom(32)
            if os.write(fd, key) != len(key):
                raise OSError("incomplete private-key write")
            os.fsync(fd)
            _publish(directory, name, _KEY)
        return _read_master(_KEY, directory)

    def _master(self, snapshot: SettingsSnapshot, *, create: bool) -> bytes:
        if self.backend is None and windows_sqlite.is_windows():
            return self._windows_master(snapshot, create=create)
        try:
            configured = os.environ.get(_MASTER_ENV)
            if configured is not None:
                return _read_master(configured)
            if self.backend is not None:
                raise _credential_unavailable()
            with self._private_dir() as directory:
                try:
                    return _read_master(_KEY, directory)
                except FileNotFoundError:
                    if not create or snapshot.credentials:
                        raise _credential_unavailable() from None
                before = self._before_mutation.get()
                if before is not None:
                    return self._local_master(directory, ciphertext_exists=bool(before.credentials))
                with self._transaction("mutate") as connection:
                    current = self._snapshot(connection, "mutate")
                    if current.workspace_id != snapshot.workspace_id:
                        raise _credential_unavailable()
                    return self._local_master(directory, ciphertext_exists=bool(current.credentials))
        except (OSError, ValueError, SettingsError, ScopeDeniedError):
            raise _credential_unavailable() from None

    @staticmethod
    def _cipher(workspace_id: str, master: bytes) -> AESGCM:
        derived = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=workspace_id.encode("utf-8"),
            info=b"gaw/settings/credentials/v1",
        ).derive(master)
        return AESGCM(derived)

    @staticmethod
    def _aad(snapshot: SettingsSnapshot, owner: tuple[str, str, str], target: str) -> bytes:
        return _json([_ENVELOPE_VERSION, snapshot.workspace_id, *owner, target]).encode("utf-8")

    def _open_envelope(
        self, cipher: AESGCM, snapshot: SettingsSnapshot, owner: tuple[str, str, str], envelope: dict
    ) -> str:
        if envelope.get("envelope_version") != _ENVELOPE_VERSION or envelope.get("key_id") != _KEY_ID:
            raise _credential_unavailable()
        try:
            aad = self._aad(snapshot, owner, envelope["target"])
            return cipher.decrypt(envelope["nonce"], envelope["ciphertext"], aad).decode("utf-8")
        except (InvalidTag, KeyError, TypeError, ValueError):
            raise _credential_unavailable() from None

    def encrypt(
        self,
        snapshot: SettingsSnapshot,
        owner_kind: str,
        owner_id: str,
        credential_name: str,
        target: str,
        plaintext: str,
    ) -> dict:
        if (
            not isinstance(plaintext, str)
            or not 1 <= len(plaintext) <= 512
            or not all(" " <= c <= "~" for c in plaintext)
        ):
            raise SettingsError("SETTINGS_INVALID_INPUT")
        before = self._before_mutation.get() or snapshot
        cipher = self._cipher(snapshot.workspace_id, self._master(before, create=True))
        if before.credentials:
            owner, envelope = next(iter(before.credentials.items()))
            self._open_envelope(cipher, before, owner, envelope)
        nonce = os.urandom(12)
        aad = self._aad(snapshot, (owner_kind, owner_id, credential_name), target)
        return {
            "envelope_version": _ENVELOPE_VERSION,
            "key_id": _KEY_ID,
            "nonce": nonce,
            "ciphertext": cipher.encrypt(nonce, plaintext.encode("utf-8"), aad),
            "target": target,
        }

    def decrypt(
        self, snapshot: SettingsSnapshot, owner_kind: str, owner_id: str, credential_name: str, target: str
    ) -> str | None:
        owner = (owner_kind, owner_id, credential_name)
        envelope = snapshot.credentials.get(owner)
        if envelope is None:
            return None
        if envelope.get("target") != target:
            raise SettingsError("SETTINGS_CREDENTIAL_TARGET_CHANGED")
        cipher = self._cipher(snapshot.workspace_id, self._master(snapshot, create=False))
        return self._open_envelope(cipher, snapshot, owner, envelope)
