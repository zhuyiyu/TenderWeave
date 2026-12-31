"""Versioned export path resolution (REQ-07 _v1 -> _v2, never silently overwrite)."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from core.services.workbench.repository import iso

_VERSION_RE = re.compile(r"^(?P<base>.+?)_v(?P<version>\d+)$")


def _ledger_version(conn: Any, scope: Any, export_kind: str, scope_key: str) -> int:
    if conn is None or scope is None or not export_kind:
        return 0
    try:
        row = conn.execute(
            "SELECT last_version FROM artifact_export_versions WHERE project_id=? AND lot_id=? "
            "AND export_kind=? AND scope_key=?",
            (scope.project_id, scope.lot_id, export_kind, scope_key),
        ).fetchone()
        return int(row["last_version"] or 0) if row is not None else 0
    except Exception:
        return 0


def _record_version(conn: Any, scope: Any, export_kind: str, scope_key: str,
                    version_no: int, path: Path) -> None:
    if conn is None or scope is None or not export_kind:
        return
    try:
        conn.execute(
            "INSERT INTO artifact_export_versions(project_id,lot_id,export_kind,scope_key,"
            "last_version,last_path,updated_at) VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(project_id,lot_id,export_kind,scope_key) DO UPDATE SET "
            "last_version=MAX(artifact_export_versions.last_version, excluded.last_version),"
            "last_path=excluded.last_path,updated_at=excluded.updated_at",
            (scope.project_id, scope.lot_id, export_kind, scope_key, int(version_no),
             str(path), iso()),
        )
    except Exception:
        return


def resolve_versioned_export_path(
    target_path: Path | str,
    *,
    overwrite: bool = False,
    conn: Any = None,
    scope: Any = None,
    export_kind: str = "",
    scope_key: str = "",
) -> Path:
    target = Path(target_path)
    stem = target.stem
    suffix = target.suffix
    match = _VERSION_RE.match(stem)
    base_stem = match.group("base") if match else stem
    parsed_version = int(match.group("version")) if match else 0
    key = scope_key or f"{target.parent}:{base_stem}"
    ledger = _ledger_version(conn, scope, export_kind, key)
    if overwrite:
        version_no = max(1, parsed_version or ledger or 1)
        _record_version(conn, scope, export_kind, key, version_no, target)
        return target
    if not target.exists() and ledger <= 0:
        _record_version(conn, scope, export_kind, key, 1, target)
        return target
    if parsed_version <= 0:
        base_version = 1 if target.exists() else max(0, ledger)
    else:
        base_version = parsed_version
    next_version = max(base_version, ledger) + 1
    while True:
        candidate = target.with_name(f"{base_stem}_v{next_version}{suffix}")
        if not candidate.exists():
            _record_version(conn, scope, export_kind, key, next_version, candidate)
            return candidate
        next_version += 1
