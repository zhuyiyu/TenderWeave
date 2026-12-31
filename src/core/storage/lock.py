"""Process-wide lot write lock (D009/H1).

The lock file is opened relative to the trusted `02_work/<lot_id>` fd, never
through a path.  Symlinks and hard-linked lock files are rejected.
"""

from __future__ import annotations

import os

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]
import stat as stat_module
import time
from contextlib import contextmanager
from typing import Iterator

from core.errors import BusyError, ScopeDeniedError
from core.storage.db import ProjectPaths
from core.storage.worldirs import open_work_lot_fds


@contextmanager
def lot_lock(paths: ProjectPaths, lot_id: str, *, timeout: float = 5.0) -> Iterator[None]:
    if os.name == "nt":
        from core.storage.platform.factory import get_fs_adapter

        with get_fs_adapter().lock(paths.work_lot(lot_id), ".lot.lock", timeout):
            yield
        return
    with open_work_lot_fds(paths, lot_id) as (_, lot_fd):
        try:
            fd = os.open(
                ".lot.lock",
                os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                0o600,
                dir_fd=lot_fd,
            )
        except OSError as exc:
            raise ScopeDeniedError("标包锁文件不允许符号链接或不可打开") from exc
        try:
            info = os.fstat(fd)
            if not stat_module.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ScopeDeniedError("标包锁文件必须是常规文件且无硬链接")
            deadline = time.monotonic() + timeout
            acquired = False
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise BusyError("该标包正被另一进程写入，请稍后重试")
                    time.sleep(0.05)
            # Re-check that the locked inode is still the directory entry named
            # `.lot.lock`; a rename/replace after flock must fail closed.
            try:
                path_info = os.stat(
                    ".lot.lock", dir_fd=lot_fd, follow_symlinks=False
                )
                fd_info = os.fstat(fd)
            except OSError as exc:
                raise ScopeDeniedError("标包锁文件身份在加锁后不可验证") from exc
            if (
                not stat_module.S_ISREG(path_info.st_mode)
                or not stat_module.S_ISREG(fd_info.st_mode)
                or path_info.st_nlink != 1
                or fd_info.st_nlink != 1
                or path_info.st_dev != fd_info.st_dev
                or path_info.st_ino != fd_info.st_ino
            ):
                raise ScopeDeniedError("标包锁文件在加锁后被替换")
            try:
                yield
            finally:
                if acquired:
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
