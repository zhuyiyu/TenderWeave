"""Platform capability gate for trusted SQLite project/checkpoint guards."""

from __future__ import annotations

import os
from pathlib import Path

from core.errors import ScopeDeniedError
from core.storage.platform import windows_sqlite


def sqlite_guard_available() -> bool:
    if os.name == "nt":
        # Stock sqlite3 cannot prove that its internal I/O handle is the
        # verified relative HANDLE; fail closed until a native VFS adapter is
        # available and independently tested.
        return False
    return Path("/proc/self/fd").is_dir()


def require_sqlite_guard() -> None:
    if not sqlite_guard_available():
        raise ScopeDeniedError(
            "当前平台缺少可核验的 SQLite 主库/sidecar 句柄绑定能力，拒绝打开项目数据库"
        )


def project_sqlite_guard_available() -> bool:
    return windows_sqlite.is_windows() or sqlite_guard_available()


def require_project_sqlite_guard() -> None:
    if not project_sqlite_guard_available():
        raise ScopeDeniedError("当前平台缺少可核验的 SQLite 主库/sidecar 句柄绑定能力，拒绝打开项目数据库")


def private_store_sqlite_guard_available() -> bool:
    """Asset pool and style stores have a handle-bound Windows private backend."""
    return windows_sqlite.is_windows() or sqlite_guard_available()


def require_private_store_sqlite_guard() -> None:
    if not private_store_sqlite_guard_available():
        raise ScopeDeniedError("当前平台缺少可核验的私有 SQLite 存储句柄绑定能力，拒绝打开数据库")


def sidecar_names(db_name: str) -> tuple[str, str, str]:
    if db_name not in {"project.db", "checkpoints.db"}:
        raise ValueError("unsupported database name")
    return (f"{db_name}-wal", f"{db_name}-shm", f"{db_name}-journal")
