"""Deployment-wide heavy task slots (max two concurrent heavy jobs)."""

from __future__ import annotations

import errno
import os
import stat as stat_module
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

MAX_HEAVY_SLOTS = 2


class HeavySlotUnavailable(RuntimeError):
    code = "HEAVY_SLOT_UNAVAILABLE"


_WIN_REPARSE_POINT = 0x0400
_LOCK_RETRY_ERRNOS = {errno.EACCES, errno.EAGAIN, errno.EDEADLK}


def _verify_lock_entry(path: Path, fd: int) -> None:
    info = os.fstat(fd)
    if not stat_module.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise HeavySlotUnavailable("重型槽位锁文件必须是常规文件且无硬链接")
    try:
        lst = os.stat(path, follow_symlinks=False)
    except OSError as exc:
        raise HeavySlotUnavailable("重型槽位锁文件身份不可核验") from exc
    attrs = int(getattr(lst, "st_file_attributes", 0) or 0)
    if attrs & _WIN_REPARSE_POINT or stat_module.S_ISLNK(lst.st_mode):
        raise HeavySlotUnavailable("重型槽位锁文件不允许符号链接或重解析点")
    if os.name != "nt" and (lst.st_dev != info.st_dev or lst.st_ino != info.st_ino):
        raise HeavySlotUnavailable("重型槽位锁文件在打开后被替换")


def _lock_slot_fd(fd: int, *, blocking: bool) -> None:
    if os.name == "nt":
        import msvcrt

        while True:
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                if exc.errno not in _LOCK_RETRY_ERRNOS:
                    raise HeavySlotUnavailable("Windows 重型槽位文件锁不可用，拒绝无锁运行") from exc
                if not blocking:
                    raise BlockingIOError(errno.EAGAIN, "heavy slot locked") from exc
                time.sleep(0.05)
    if fcntl is None:
        raise HeavySlotUnavailable("当前平台缺少可核验的文件锁能力，拒绝并发运行重型任务")
    flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
    fcntl.flock(fd, flags)


def _unlock_slot_fd(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        return
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)


class HeavySlotCoordinator:
    """SQLite/deployment-root file lock coordinator.

    Locks are deployment-scoped and independent of the project DB, so a SQLite
    ledger lock never blocks a light task from being read or claimed.
    """

    def __init__(self, deployment_root: Path | str) -> None:
        self.root = Path(deployment_root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def acquire(self, *, blocking: bool = False) -> Iterator[int]:
        for slot in range(MAX_HEAVY_SLOTS):
            path = self.root / f".gaw-heavy-{slot}.lock"
            try:
                fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NOINHERIT", 0), 0o600)
            except OSError as exc:
                raise HeavySlotUnavailable("重型槽位锁文件不可安全打开") from exc
            acquired = False
            try:
                _verify_lock_entry(path, fd)
                try:
                    _lock_slot_fd(fd, blocking=blocking)
                except BlockingIOError:
                    continue
                acquired = True
                os.ftruncate(fd, 0)
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, str(os.getpid()).encode())
                yield slot
                return
            finally:
                try:
                    if acquired:
                        _unlock_slot_fd(fd)
                finally:
                    os.close(fd)
        raise HeavySlotUnavailable("每部署最多 2 个重型任务并发")


class PostgresHeavySlotCoordinator:
    """Session-level PostgreSQL advisory slots with lease fencing."""

    def __init__(self, backend, *, lock_key: int = 0x2B2B) -> None:
        self.backend = backend
        self.lock_key = lock_key

    @contextmanager
    def acquire(self, *, blocking: bool = False) -> Iterator[int]:
        conn = self.backend.connect()
        try:
            for slot in range(MAX_HEAVY_SLOTS):
                key = self.lock_key + slot
                if blocking:
                    conn.execute("SELECT pg_advisory_lock(%s)", (key,))
                    acquired = True
                else:
                    row = conn.execute(
                        "SELECT pg_try_advisory_lock(%s) AS ok", (key,)
                    ).fetchone()
                    acquired = bool(row["ok"])
                if acquired:
                    try:
                        yield slot
                    finally:
                        conn.execute("SELECT pg_advisory_unlock(%s)", (key,))
                    return
            raise HeavySlotUnavailable("每部署最多 2 个重型任务并发")
        finally:
            conn.close()


def heavy_slot_coordinator(projects_root, backend):
    if backend is not None:
        return PostgresHeavySlotCoordinator(backend)
    return HeavySlotCoordinator(projects_root)
