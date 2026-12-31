"""Cross-project writing style profile store (SQLite 0700/0600 + PG gaw_assets)."""
from __future__ import annotations

import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

from core.storage.settings import _check_sidecars, _file_at, _private_temp, _publish
from core.storage.platform import windows_settings, windows_sqlite
from core.storage.platform.sqlite_guard import (
    require_private_store_sqlite_guard,
    require_sqlite_guard,
)

_STYLE_SCHEMA = r"""
CREATE TABLE IF NOT EXISTS style_profiles (
    profile_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL DEFAULT 'default',
    workspace_id TEXT NOT NULL DEFAULT 'default',
    layer TEXT NOT NULL CHECK (layer IN ('personal_base','industry_pack')),
    industry_tag TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('draft','active','archived')),
    is_default INTEGER NOT NULL DEFAULT 0 CHECK (is_default IN (0,1)),
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS style_profiles_org_layer
    ON style_profiles(org_id, workspace_id, layer, status);
CREATE TABLE IF NOT EXISTS style_rules (
    rule_id TEXT PRIMARY KEY,
    profile_id TEXT NOT NULL,
    org_id TEXT NOT NULL DEFAULT 'default',
    workspace_id TEXT NOT NULL DEFAULT 'default',
    dimension TEXT NOT NULL CHECK (dimension IN ('de_ai_tone','writing_structure','deviation_phrasings')),
    rule_text TEXT NOT NULL,
    anti_pattern TEXT NOT NULL DEFAULT '',
    sanitized_example TEXT NOT NULL DEFAULT '',
    source_kind TEXT NOT NULL CHECK (source_kind IN ('historical_bids','project_harvest','manual')),
    source_ref_hash TEXT,
    status TEXT NOT NULL DEFAULT 'pending_confirm' CHECK (status IN ('pending_confirm','confirmed','rejected')),
    desensitize_checked INTEGER NOT NULL DEFAULT 0 CHECK (desensitize_checked IN (0,1)),
    confirmed_by TEXT,
    confirmed_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (profile_id) REFERENCES style_profiles(profile_id)
);
CREATE INDEX IF NOT EXISTS style_rules_profile_status
    ON style_rules(org_id, profile_id, status, dimension);
"""


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


class StyleProfileRepository:
    def __init__(self, projects_root: Path, *, workspace_id: str = "default") -> None:
        self.projects_root = Path(projects_root).absolute()
        self.workspace_id = workspace_id or "default"
        override = os.environ.get("GAW_STYLE_DB_PATH")
        self.db_path = (Path(override).expanduser() if override
                        else self.projects_root / ".assets" / "style_profiles.db")
        self.directory = self.db_path.parent
        self.name = self.db_path.name

    @contextmanager
    def private_dir(self, *, create: bool = False) -> Iterator[int]:
        require_sqlite_guard()
        if create:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        flags = getattr(os, "O_RDONLY", 0) | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        directory = os.open(self.directory, flags)
        try:
            import stat
            info = os.fstat(directory)
            euid = getattr(os, "geteuid", lambda: -1)()
            if info.st_uid != euid or stat.S_IMODE(info.st_mode) != 0o700:
                raise PermissionError("unsafe style directory")
            yield directory
        finally:
            os.close(directory)

    @contextmanager
    def _windows_dir(self, *, create: bool) -> Iterator[Any]:
        require_private_store_sqlite_guard()
        directory = self.directory.absolute()
        with windows_settings.private_dir(
            directory.parent, create=create, directory_name=directory.name, label="风格"
        ) as private:
            yield private

    @staticmethod
    def _windows_schema_current(conn: sqlite3.Connection) -> bool:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if not {"style_profiles", "style_rules"} <= tables:
            return False
        for table in ("style_profiles", "style_rules"):
            cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if "org_id" not in cols:
                return False
        return True

    def _initialize_windows(self) -> None:
        with self._windows_dir(create=True) as directory:
            if directory.probe_file(self.name) is None:
                directory.check_sidecars(self.name)
                with directory.create_temp() as temp:
                    with temp.open_sqlite() as conn:
                        conn.executescript(_STYLE_SCHEMA)
                    temp.flush()
                    temp.publish(self.name)
            with directory.open_sqlite(self.name, write=False) as conn:
                if self._windows_schema_current(conn):
                    return
            with directory.open_sqlite(self.name, write=True) as conn:
                conn.executescript(_STYLE_SCHEMA)
                for table in ("style_profiles", "style_rules"):
                    cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
                    if "org_id" not in cols:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default'")

    @contextmanager
    def _connection(self, *, write: bool) -> Iterator[sqlite3.Connection]:
        if windows_sqlite.is_windows():
            with self._windows_dir(create=write) as directory, directory.open_sqlite(self.name, write=write) as conn:
                yield conn
            return
        with self.private_dir(create=write) as directory:
            database = _file_at(directory, self.name)
            _check_sidecars(directory, self.name)
            mode = "rw" if write else "ro"
            path = f"file:/proc/self/fd/{directory}/{self.name}?mode={mode}"
            with closing(sqlite3.connect(path, timeout=5, isolation_level=None, uri=True)) as conn:
                opened = _file_at(directory, self.name)
                if (database.st_dev, database.st_ino) != (opened.st_dev, opened.st_ino):
                    raise PermissionError("style database identity changed")
                _check_sidecars(directory, self.name)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys = ON")
                conn.execute("PRAGMA synchronous = FULL")
                conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                try:
                    yield conn
                    _check_sidecars(directory, self.name)
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise

    def initialize(self) -> None:
        if windows_sqlite.is_windows():
            self._initialize_windows()
            return
        with self.private_dir(create=True) as directory:
            try:
                _file_at(directory, self.name)
            except FileNotFoundError:
                with _private_temp(directory) as (temp_name, fd):
                    conn_path = f"file:/proc/self/fd/{directory}/{temp_name}?mode=rw"
                    with closing(sqlite3.connect(conn_path, isolation_level=None, uri=True)) as conn:
                        conn.executescript(_STYLE_SCHEMA)
                    os.fsync(fd)
                    _publish(directory, temp_name, self.name)
            with self._connection(write=True) as conn:
                conn.executescript(_STYLE_SCHEMA)
                for table in ("style_profiles", "style_rules"):
                    cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
                    if "org_id" not in cols:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default'")

    @staticmethod
    def _row(row: Any) -> dict[str, Any]:
        return dict(row) if row is not None else {}

    def upsert_profile(self, record: dict[str, Any]) -> dict[str, Any]:
        self.initialize()
        profile_id = str(record.get("profile_id") or f"STY-{uuid4().hex[:12]}")
        now = _now()
        with self._connection(write=True) as conn:
            existing = conn.execute(
                "SELECT * FROM style_profiles WHERE profile_id=?", (profile_id,)).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO style_profiles(profile_id,org_id,workspace_id,layer,industry_tag,"
                    "name,description,status,is_default,created_by,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (profile_id, str(record.get("org_id") or "default"),
                     str(record.get("workspace_id") or self.workspace_id),
                     str(record.get("layer") or "personal_base"),
                     str(record.get("industry_tag") or ""), str(record.get("name") or profile_id),
                     str(record.get("description") or ""), str(record.get("status") or "active"),
                     int(bool(record.get("is_default"))),
                     str(record.get("created_by") or "system"), now, now),
                )
            else:
                record_org = str(record.get("org_id") or existing["org_id"] or "default")
                existing_org = str(existing["org_id"] or "default")
                if record_org != existing_org:
                    from core.errors import InvalidInputError
                    raise InvalidInputError("风格档案不存在", code="NOT_FOUND", field="profile_id")
                conn.execute(
                    "UPDATE style_profiles SET layer=?,industry_tag=?,name=?,description=?,status=?,"
                    "is_default=?,updated_at=? WHERE profile_id=?",
                    (str(record.get("layer") or existing["layer"]),
                     str(record.get("industry_tag") if record.get("industry_tag") is not None else existing["industry_tag"]),
                     str(record.get("name") or existing["name"]),
                     str(record.get("description") if record.get("description") is not None else existing["description"]),
                     str(record.get("status") or existing["status"]),
                     int(record.get("is_default", existing["is_default"])), now, profile_id),
                )
            return self._row(conn.execute(
                "SELECT * FROM style_profiles WHERE profile_id=?", (profile_id,)).fetchone())

    def add_rule(self, record: dict[str, Any]) -> dict[str, Any]:
        self.initialize()
        rule_id = str(record.get("rule_id") or f"RUL-{uuid4().hex[:12]}")
        now = _now()
        with self._connection(write=True) as conn:
            conn.execute(
                "INSERT INTO style_rules(rule_id,profile_id,org_id,workspace_id,dimension,rule_text,"
                "anti_pattern,sanitized_example,source_kind,source_ref_hash,status,desensitize_checked,"
                "confirmed_by,confirmed_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (rule_id, str(record.get("profile_id")), str(record.get("org_id") or "default"),
                 str(record.get("workspace_id") or self.workspace_id),
                 str(record.get("dimension") or "writing_structure"),
                 str(record.get("rule_text") or ""), str(record.get("anti_pattern") or ""),
                 str(record.get("sanitized_example") or ""),
                 str(record.get("source_kind") or "manual"), record.get("source_ref_hash"),
                 str(record.get("status") or "pending_confirm"),
                 int(bool(record.get("desensitize_checked"))), record.get("confirmed_by"),
                 record.get("confirmed_at"), now, now),
            )
            return self._row(conn.execute("SELECT * FROM style_rules WHERE rule_id=?", (rule_id,)).fetchone())

    def get_profile(self, profile_id: str, *, org_id: str | None = None) -> dict[str, Any] | None:
        if not self.db_path.exists():
            return None
        self.initialize()
        with self._connection(write=False) as conn:
            row = conn.execute("SELECT * FROM style_profiles WHERE profile_id=?", (profile_id,)).fetchone()
            if row is None:
                return None
            data = self._row(row)
            if org_id is not None and str(data.get("org_id") or "default") != str(org_id):
                return None
            data["rules"] = [self._row(item) for item in conn.execute(
                "SELECT * FROM style_rules WHERE profile_id=? ORDER BY created_at,rule_id",
                (profile_id,)).fetchall()]
            return data

    def list_profiles(self, *, org_id: str | None = None, layer: str | None = None,
                      status: str | None = None) -> list[dict[str, Any]]:
        if not self.db_path.exists():
            return []
        self.initialize()
        clauses: list[str] = []
        params: list[Any] = []
        if org_id:
            clauses.append("org_id=?")
            params.append(org_id)
        if layer:
            clauses.append("layer=?")
            params.append(layer)
        if status and status != "all":
            clauses.append("status=?")
            params.append(status)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._connection(write=False) as conn:
            profiles = [self._row(row) for row in conn.execute(
                f"SELECT * FROM style_profiles{where} ORDER BY updated_at DESC,profile_id", tuple(params)).fetchall()]
            for profile in profiles:
                profile["rules"] = [self._row(item) for item in conn.execute(
                    "SELECT * FROM style_rules WHERE profile_id=? ORDER BY created_at,rule_id",
                    (profile["profile_id"],)).fetchall()]
            return profiles

    def list_rules(self, profile_id: str, *, status: str | None = None,
                   org_id: str | None = None) -> list[dict[str, Any]]:
        if not self.db_path.exists():
            return []
        self.initialize()
        clauses = ["profile_id=?"]
        params: list[Any] = [profile_id]
        if status:
            clauses.append("status=?")
            params.append(status)
        if org_id is not None:
            clauses.append("org_id=?")
            params.append(str(org_id))
        with self._connection(write=False) as conn:
            return [self._row(row) for row in conn.execute(
                f"SELECT * FROM style_rules WHERE {' AND '.join(clauses)} ORDER BY created_at,rule_id",
                tuple(params)).fetchall()]

    def update_rules_status(self, updates: list[dict[str, Any]], *, org_id: str) -> list[dict[str, Any]]:
        """Atomically update multiple style rules within one SQLite transaction."""
        self.initialize()
        now = _now()
        updated_ids: list[str] = []
        with self._connection(write=True) as conn:
            for update in updates:
                rule_id = str(update.get("rule_id") or "")
                if not rule_id:
                    raise ValueError("rule_id is required")
                status = str(update.get("status") or "pending_confirm")
                desensitize = 1 if update.get("desensitize_checked", True) else 0
                confirmed_by = update.get("confirmed_by")
                confirmed_at = update.get("confirmed_at")
                if confirmed_at is None and status == "confirmed":
                    confirmed_at = now
                updated_at = update.get("updated_at") or now
                conn.execute(
                    "UPDATE style_rules SET status=?,desensitize_checked=?,confirmed_by=?,"
                    "confirmed_at=?,updated_at=? WHERE rule_id=? AND org_id=?",
                    (status, desensitize, confirmed_by, confirmed_at, updated_at, rule_id,
                     str(org_id)))
                updated_ids.append(rule_id)
            rows = [self._row(conn.execute(
                "SELECT * FROM style_rules WHERE rule_id=? AND org_id=?",
                (rule_id, str(org_id))).fetchone()) for rule_id in updated_ids]
        return [row for row in rows if row is not None]

    def restore_rule_snapshots(self, snapshots: list[dict[str, Any]], *, org_id: str) -> None:
        """Atomically restore pre-confirm rule snapshots inside one transaction."""
        self.initialize()
        with self._connection(write=True) as conn:
            for snap in snapshots:
                rule_id = str(snap.get("rule_id") or "")
                if not rule_id:
                    continue
                conn.execute(
                    "UPDATE style_rules SET status=?,desensitize_checked=?,confirmed_by=?,"
                    "confirmed_at=?,updated_at=? WHERE rule_id=? AND org_id=?",
                    (str(snap.get("status") or "pending_confirm"),
                     int(bool(snap.get("desensitize_checked"))),
                     snap.get("confirmed_by"), snap.get("confirmed_at"),
                     snap.get("updated_at") or _now(), rule_id, str(org_id)))

    def update_rule_status(self, rule_id: str, *, status: str, desensitize_checked: bool = True,
                           confirmed_by: str | None = None,
                           org_id: str | None = None) -> dict[str, Any] | None:
        self.initialize()
        now = _now()
        where = "rule_id=?"
        params: list[Any] = [status, 1 if desensitize_checked else 0, confirmed_by,
                             now if status == "confirmed" else None, now, rule_id]
        if org_id is not None:
            where += " AND org_id=?"
            params.append(str(org_id))
        with self._connection(write=True) as conn:
            conn.execute(
                "UPDATE style_rules SET status=?,desensitize_checked=?,confirmed_by=?,confirmed_at=?,"
                f"updated_at=? WHERE {where}", tuple(params))
            row = conn.execute(
                "SELECT * FROM style_rules WHERE rule_id=? AND org_id=?" if org_id is not None
                else "SELECT * FROM style_rules WHERE rule_id=?",
                (rule_id, str(org_id)) if org_id is not None else (rule_id,)).fetchone()
            return self._row(row) if row is not None else None

    def get_rule(self, rule_id: str, *, org_id: str | None = None) -> dict[str, Any] | None:
        if not self.db_path.exists():
            return None
        self.initialize()
        with self._connection(write=False) as conn:
            if org_id is None:
                row = conn.execute("SELECT * FROM style_rules WHERE rule_id=?", (rule_id,)).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM style_rules WHERE rule_id=? AND org_id=?",
                    (rule_id, str(org_id))).fetchone()
            return self._row(row) if row is not None else None

    def update_profile(self, profile_id: str, *, org_id: str, changes: dict[str, Any]) -> dict[str, Any] | None:
        self.initialize()
        with self._connection(write=True) as conn:
            existing = conn.execute(
                "SELECT * FROM style_profiles WHERE profile_id=? AND org_id=?",
                (profile_id, str(org_id))).fetchone()
            if existing is None:
                return None
            now = _now()
            allowed = ("layer", "industry_tag", "name", "description", "status", "is_default")
            fields: list[str] = []
            params: list[Any] = []
            for key in allowed:
                if key not in changes or changes[key] is None:
                    continue
                value = int(bool(changes[key])) if key == "is_default" else str(changes[key])
                fields.append(f"{key}=?")
                params.append(value)
            if fields:
                fields.append("updated_at=?")
                params.extend([now, profile_id, str(org_id)])
                conn.execute(
                    f"UPDATE style_profiles SET {','.join(fields)} WHERE profile_id=? AND org_id=?",
                    tuple(params))
            return self._row(conn.execute(
                "SELECT * FROM style_profiles WHERE profile_id=? AND org_id=?",
                (profile_id, str(org_id))).fetchone())

    def delete_profile(self, profile_id: str, *, org_id: str) -> bool:
        self.initialize()
        with self._connection(write=True) as conn:
            existing = conn.execute(
                "SELECT profile_id FROM style_profiles WHERE profile_id=? AND org_id=?",
                (profile_id, str(org_id))).fetchone()
            if existing is None:
                return False
            conn.execute("DELETE FROM style_rules WHERE profile_id=? AND org_id=?",
                         (profile_id, str(org_id)))
            conn.execute("DELETE FROM style_profiles WHERE profile_id=? AND org_id=?",
                         (profile_id, str(org_id)))
            return True

    def update_rule(self, rule_id: str, *, org_id: str, changes: dict[str, Any]) -> dict[str, Any] | None:
        self.initialize()
        with self._connection(write=True) as conn:
            existing = conn.execute(
                "SELECT * FROM style_rules WHERE rule_id=? AND org_id=?",
                (rule_id, str(org_id))).fetchone()
            if existing is None:
                return None
            now = _now()
            allowed = ("dimension", "rule_text", "anti_pattern", "sanitized_example",
                       "source_kind", "status", "desensitize_checked", "confirmed_by", "confirmed_at")
            fields: list[str] = []
            params: list[Any] = []
            for key in allowed:
                if key not in changes or changes[key] is None:
                    continue
                value = changes[key]
                if key in {"desensitize_checked"}:
                    value = int(bool(value))
                else:
                    value = str(value)
                fields.append(f"{key}=?")
                params.append(value)
            if fields:
                fields.append("updated_at=?")
                params.extend([now, rule_id, str(org_id)])
                conn.execute(
                    f"UPDATE style_rules SET {','.join(fields)} WHERE rule_id=? AND org_id=?",
                    tuple(params))
            return self._row(conn.execute(
                "SELECT * FROM style_rules WHERE rule_id=? AND org_id=?",
                (rule_id, str(org_id))).fetchone())

    def delete_rule(self, profile_id: str, rule_id: str, *, org_id: str) -> bool:
        self.initialize()
        with self._connection(write=True) as conn:
            existing = conn.execute(
                "SELECT rule_id FROM style_rules WHERE rule_id=? AND profile_id=? AND org_id=?",
                (rule_id, profile_id, str(org_id))).fetchone()
            if existing is None:
                return False
            conn.execute(
                "DELETE FROM style_rules WHERE rule_id=? AND profile_id=? AND org_id=?",
                (rule_id, profile_id, str(org_id)))
            return True
