"""Cross-project vendor product asset pool (SQLite 0700/0600 + PG gaw_assets)."""

from __future__ import annotations

import os
import sqlite3
import stat
from contextlib import ExitStack, closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

from core.errors import InvalidInputError
from core.storage.settings import (
    _check_sidecars,
    _file_at,
    _private_temp,
    _publish,
)
from core.storage.platform import windows_settings, windows_sqlite
from core.storage.platform.sqlite_guard import (
    require_private_store_sqlite_guard,
    require_sqlite_guard,
)

PUBLIC_ASSET_TYPES = (
    "brochure", "datasheet", "test_report", "qualification_cert",
    "generic_solution", "price_sheet", "other_public",
)
PROJECT_BOUND_ASSET_TYPES = (
    "manufacturer_auth", "project_commitment", "project_specific_declaration",
)
_ASSET_SCHEMA = r"""
CREATE TABLE IF NOT EXISTS vendor_product_assets (
    asset_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL DEFAULT 'default',
    vendor_name TEXT NOT NULL,
    vendor_name_norm TEXT NOT NULL,
    product_model TEXT NOT NULL,
    product_model_norm TEXT NOT NULL,
    asset_type TEXT NOT NULL CHECK (asset_type IN (
        'brochure','datasheet','test_report','qualification_cert',
        'generic_solution','price_sheet','other_public'
    )),
    title TEXT NOT NULL,
    file_path TEXT NOT NULL,
    file_sha256 TEXT NOT NULL CHECK (length(file_sha256) = 64),
    file_size INTEGER NOT NULL CHECK (file_size >= 0),
    valid_from TEXT,
    valid_until TEXT,
    covered_models_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(covered_models_json)),
    verified_specs_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(verified_specs_json)),
    trace_scan_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(trace_scan_json)),
    third_party_trace_status TEXT NOT NULL DEFAULT 'unscanned'
        CHECK (third_party_trace_status IN ('clean','trace_found','unscanned')),
    source_project_id TEXT,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0,1)),
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS vendor_product_assets_uniq
    ON vendor_product_assets(vendor_name_norm, product_model_norm, asset_type, file_sha256);
CREATE INDEX IF NOT EXISTS vendor_product_assets_lookup
    ON vendor_product_assets(vendor_name_norm, product_model_norm, is_active);
CREATE TABLE IF NOT EXISTS parse_result_cache (
    org_id TEXT NOT NULL DEFAULT 'default',
    file_sha256 TEXT NOT NULL CHECK (length(file_sha256) = 64),
    parser_id TEXT NOT NULL,
    parser_version TEXT NOT NULL,
    ocr_profile TEXT NOT NULL,
    evidence_index_blob_key TEXT NOT NULL,
    page_report_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(page_report_json)),
    page_count INTEGER NOT NULL DEFAULT 0 CHECK (page_count >= 0),
    origin_log_id TEXT NOT NULL,
    hit_count INTEGER NOT NULL DEFAULT 0 CHECK (hit_count >= 0),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY (org_id, file_sha256, parser_id, parser_version, ocr_profile)
);
CREATE INDEX IF NOT EXISTS parse_result_cache_org_expiry
    ON parse_result_cache(org_id, expires_at);
"""


def normalize_name(value: str) -> str:
    return "".join(str(value or "").lower().split())


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


class AssetPoolRepository:
    """Safely guarded SQLite repository for the cross-project asset pool."""

    def __init__(self, projects_root: Path, *, workspace_id: str = "") -> None:
        self.projects_root = Path(projects_root).absolute()
        self.workspace_id = workspace_id or "default"
        override = os.environ.get("GAW_ASSETS_DB_PATH")
        self.db_path = (Path(override).expanduser() if override
                        else self.projects_root / ".assets" / "vendor_product_assets.db")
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
            info = os.fstat(directory)
            euid = getattr(os, "geteuid", lambda: -1)()
            if info.st_uid != euid or stat.S_IMODE(info.st_mode) != 0o700:
                raise PermissionError("unsafe assets directory")
            yield directory
        finally:
            os.close(directory)

    @contextmanager
    def _windows_dir(self, *, create: bool) -> Iterator[Any]:
        require_private_store_sqlite_guard()
        directory = self.directory.absolute()
        with windows_settings.private_dir(
            directory.parent, create=create, directory_name=directory.name, label="资产"
        ) as private:
            yield private

    @staticmethod
    def _windows_schema_current(conn: sqlite3.Connection) -> bool:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if not {"vendor_product_assets", "parse_result_cache"} <= tables:
            return False
        cols = {row[1] for row in conn.execute("PRAGMA table_info(vendor_product_assets)").fetchall()}
        return "org_id" in cols

    def _initialize_windows(self) -> None:
        with self._windows_dir(create=True) as directory:
            if directory.probe_file(self.name) is None:
                directory.check_sidecars(self.name)
                with directory.create_temp() as temp:
                    with temp.open_sqlite() as conn:
                        conn.executescript(_ASSET_SCHEMA)
                    temp.flush()
                    temp.publish(self.name)
            with directory.open_sqlite(self.name, write=False) as conn:
                if self._windows_schema_current(conn):
                    return
            with directory.open_sqlite(self.name, write=True) as conn:
                conn.executescript(_ASSET_SCHEMA)
                cols = {row[1] for row in conn.execute("PRAGMA table_info(vendor_product_assets)").fetchall()}
                if "org_id" not in cols:
                    conn.execute("ALTER TABLE vendor_product_assets ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default'")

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
                    raise PermissionError("assets database identity changed")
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
                _check_sidecars(directory, self.name)
                with _private_temp(directory) as (temp_name, fd):
                    # Create and initialize while the temp file is still private.
                    conn_path = f"file:/proc/self/fd/{directory}/{temp_name}?mode=rw"
                    with closing(sqlite3.connect(conn_path, isolation_level=None, uri=True)) as conn:
                        conn.executescript(_ASSET_SCHEMA)
                    os.fsync(fd)
                    _publish(directory, temp_name, self.name)
            with self._connection(write=True) as conn:
                conn.executescript(_ASSET_SCHEMA)
                cols = {row[1] for row in conn.execute("PRAGMA table_info(vendor_product_assets)").fetchall()}
                if "org_id" not in cols:
                    conn.execute("ALTER TABLE vendor_product_assets ADD COLUMN org_id TEXT NOT NULL DEFAULT 'default'")

    def add_asset(self, record: dict[str, Any]) -> dict[str, Any]:
        from core.storage.settings import _json

        asset_type = str(record.get("asset_type") or "")
        if asset_type in PROJECT_BOUND_ASSET_TYPES:
            raise InvalidInputError(
                "项目绑定类材料（授权函/承诺函/项目专属声明）不得写入公共资产池",
                code="ASSET_TYPE_PROJECT_BOUND_FORBIDDEN", field="asset_type")
        if asset_type not in PUBLIC_ASSET_TYPES:
            raise InvalidInputError("公共资产类型不合法", field="asset_type")
        vendor_name = str(record.get("vendor_name") or "").strip()
        model = str(record.get("product_model") or "").strip()
        title = str(record.get("title") or "").strip()
        file_path = str(record.get("file_path") or "").strip()
        sha = str(record.get("file_sha256") or "").strip().lower()
        if not vendor_name or not model or not title or not file_path or len(sha) != 64:
            raise InvalidInputError("公共资产必填字段不完整", code="ASSET_INVALID")
        asset_id = str(record.get("asset_id") or f"AST-{uuid4().hex[:12]}")
        now = _now()
        covered = list(record.get("covered_models") or [])
        specs = dict(record.get("verified_specs") or {})
        trace = dict(record.get("trace_scan") or {})
        status = str(record.get("third_party_trace_status") or "unscanned")
        if status not in {"clean", "trace_found", "unscanned"}:
            status = "unscanned"
        with self._connection(write=True) as conn:
            conn.execute(
                """INSERT INTO vendor_product_assets(
                       asset_id,org_id,vendor_name,vendor_name_norm,product_model,product_model_norm,
                       asset_type,title,file_path,file_sha256,file_size,valid_from,valid_until,
                       covered_models_json,verified_specs_json,trace_scan_json,
                       third_party_trace_status,source_project_id,is_active,created_by,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (asset_id, str(record.get("org_id") or "default"), vendor_name,
                 normalize_name(vendor_name), model, normalize_name(model), asset_type, title,
                 file_path, sha, int(record.get("file_size") or 0), record.get("valid_from"),
                 record.get("valid_until"), _json(covered), _json(specs), _json(trace), status,
                 record.get("source_project_id"), 1, str(record.get("created_by") or "system"),
                 now, now),
            )
        return self.get_asset(asset_id) or {}

    def get_asset(self, asset_id: str, *, org_id: str | None = None) -> dict[str, Any] | None:
        from core.services.workbench.repository import json_load

        with self._connection(write=False) as conn:
            if org_id is not None:
                row = conn.execute(
                    "SELECT * FROM vendor_product_assets WHERE asset_id=? AND is_active=1 AND org_id=?",
                    (asset_id, str(org_id))).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM vendor_product_assets WHERE asset_id=? AND is_active=1", (asset_id,)
                ).fetchone()
        if row is None:
            return None
        item = dict(row)
        for field, key in (("covered_models_json", "covered_models"),
                           ("verified_specs_json", "verified_specs"),
                           ("trace_scan_json", "trace_scan")):
            item[key] = json_load(item.pop(field, None), [] if key == "covered_models" else {})
        return item

    def list_assets(self, *, vendor: str | None = None, model: str | None = None,
                    asset_type: str | None = None, trace_status: str | None = None,
                    org_id: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        from core.services.workbench.repository import json_load

        clauses = ["is_active=1"]
        params: list[Any] = []
        if org_id is not None:
            clauses.append("org_id=?")
            params.append(str(org_id))
        if vendor:
            clauses.append("instr(vendor_name_norm, ?) > 0")
            params.append(normalize_name(vendor))
        if model:
            clauses.append("instr(product_model_norm, ?) > 0")
            params.append(normalize_name(model))
        if asset_type:
            clauses.append("asset_type=?")
            params.append(asset_type)
        if trace_status:
            clauses.append("third_party_trace_status=?")
            params.append(trace_status)
        capped = max(1, min(int(limit or 200), 200))
        with self._connection(write=False) as conn:
            rows = conn.execute(
                "SELECT * FROM vendor_product_assets WHERE " + " AND ".join(clauses) +
                " ORDER BY created_at DESC, asset_id DESC LIMIT ?", (*params, capped)).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            for field, key in (("covered_models_json", "covered_models"),
                               ("verified_specs_json", "verified_specs"),
                               ("trace_scan_json", "trace_scan")):
                item[key] = json_load(item.pop(field, None), [] if key == "covered_models" else {})
            result.append(item)
        return result

    def update_trace(self, asset_id: str, status: str, trace: dict[str, Any]) -> None:
        from core.storage.settings import _json

        with self._connection(write=True) as conn:
            conn.execute(
                "UPDATE vendor_product_assets SET third_party_trace_status=?,trace_scan_json=?,"
                "updated_at=? WHERE asset_id=?",
                (status, _json(trace), _now(), asset_id),
            )


def connect_assets_db(projects_root: Path, *, workspace_id: str = "") -> sqlite3.Connection:
    """Initialize and return a guarded connection that retains guards until ``close()``."""
    from core.storage.db import _ClosingSqliteConnection

    repo = AssetPoolRepository(projects_root, workspace_id=workspace_id)
    repo.initialize()
    if windows_sqlite.is_windows():
        directory = repo.directory.absolute()
        return windows_settings.connect_private_sqlite(
            directory.parent, repo.name, directory_name=directory.name, write=True, label="资产"
        )
    stack = ExitStack()
    connection: _ClosingSqliteConnection | None = None
    try:
        directory = stack.enter_context(repo.private_dir(create=False))
        database = _file_at(directory, repo.name)
        _check_sidecars(directory, repo.name)
        target = f"file:/proc/self/fd/{directory}/{repo.name}?mode=rw"
        connection = sqlite3.connect(target, timeout=5, uri=True, factory=_ClosingSqliteConnection)
        opened = _file_at(directory, repo.name)
        if (database.st_dev, database.st_ino) != (opened.st_dev, opened.st_ino):
            raise PermissionError("assets database identity changed")
        _check_sidecars(directory, repo.name)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection._gaw_release_guard = stack.close
        return connection
    except BaseException:
        if connection is not None:
            connection.close()
        stack.close()
        raise
