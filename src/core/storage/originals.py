"""Read-only POSIX originals store.

The store exposes no write API: `reject_write_attempt` exists solely so the
negative path can be audited explicitly.  Every read opens the file relative to
the trusted project directory fd, refuses symlinks at each component, checks
`st_nlink == 1`, reads from the same fd and verifies metadata before/after.
"""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path, PurePosixPath

from core.errors import (
    CrossProjectIsolationError,
    InvalidInputError,
    NotFoundError,
    ReadOnlyOriginalsViolationError,
)
from core.models import OriginalReadResult
from core.storage.db import ProjectPaths, open_project_dir_fd


class OriginalsStore:
    def __init__(self, paths: ProjectPaths) -> None:
        self.paths = paths

    @staticmethod
    def normalize_relative_path(lot_id: str, relative_path: str) -> str:
        if "\x00" in relative_path or "\\" in relative_path:
            raise InvalidInputError("原件路径含非法字符", field="relative_path")
        pure = PurePosixPath(relative_path)
        if pure.is_absolute() or any(part in {"", ".", ".."} for part in pure.parts):
            raise CrossProjectIsolationError("原件路径必须是 01_originals/<lot_id>/ 内的相对路径")
        if pure.parts and pure.parts[0] == "01_originals":
            if len(pure.parts) < 3 or pure.parts[1] != lot_id:
                raise CrossProjectIsolationError("原件路径指向其他标包")
            inner = pure.parts[2:]
        else:
            inner = pure.parts
        if not inner:
            raise InvalidInputError("原件路径不能为空", field="relative_path")
        return "/".join(("01_originals", lot_id, *inner))

    def resolve_registered_path(self, lot_id: str, relative_path: str) -> Path:
        """Semantic `resolve(strict=True)` guard used by callers/tests.

        Actual reads never pass this absolute path to parsers; they use the
        fd-anchored reader below.
        """
        normalized = self.normalize_relative_path(lot_id, relative_path)
        lot_root = self.paths.originals_lot(lot_id)
        candidate = (self.paths.root / normalized).resolve(strict=True)
        if not candidate.is_relative_to(lot_root.resolve()):
            raise CrossProjectIsolationError("原件路径逃逸到当前标包目录之外")
        if candidate.is_symlink():
            raise CrossProjectIsolationError("原件路径是符号链接")
        return candidate

    def read_original(self, lot_id: str, relative_path: str) -> OriginalReadResult:
        normalized = self.normalize_relative_path(lot_id, relative_path)
        parts = PurePosixPath(normalized).parts
        if os.name == "nt":
            from core.storage.platform.factory import get_fs_adapter

            data = get_fs_adapter().read_file(self.paths.root, normalized)
            return OriginalReadResult(
                sha256=hashlib.sha256(data).hexdigest(),
                size=len(data),
                data=data,
                relative_path=normalized,
                lot_id=lot_id,
            )
        if self.paths.root.name != self.paths.project_id:
            raise CrossProjectIsolationError("项目根目录与 project_id 不一致")
        # Re-open the project directory from the trusted root, refusing a
        # symlinked `<project_id>` even if `ProjectPaths` was constructed elsewhere.
        root_fd = open_project_dir_fd(self.paths)
        dir_fd = None
        file_fd = None
        try:
            # Walk `01_originals/<lot_id>/...` with O_NOFOLLOW at every step.
            dir_fd = os.open(parts[0], os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0), dir_fd=root_fd)
            for part in parts[1:-1]:
                next_fd = os.open(part, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0), dir_fd=dir_fd)
                os.close(dir_fd)
                dir_fd = next_fd
            file_fd = os.open(
                parts[-1],
                os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0),
                dir_fd=dir_fd,
            )
            st_before = os.fstat(file_fd)
            if not stat.S_ISREG(st_before.st_mode):
                raise CrossProjectIsolationError("原件必须是常规文件")
            if st_before.st_nlink != 1:
                raise CrossProjectIsolationError("原件存在硬链接，拒绝读取")
            dir_st = os.fstat(dir_fd)
            if st_before.st_dev != dir_st.st_dev:
                raise CrossProjectIsolationError("原件跨越设备边界")
            chunks: list[bytes] = []
            while True:
                chunk = os.read(file_fd, 1024 * 1024)
                if not chunk:
                    break
                chunks.append(chunk)
            data = b"".join(chunks)
            st_after = os.fstat(file_fd)
            if (
                st_after.st_ino != st_before.st_ino
                or st_after.st_size != st_before.st_size
                or st_after.st_mtime_ns != st_before.st_mtime_ns
                or len(data) != st_before.st_size
            ):
                raise CrossProjectIsolationError("原件在读取期间发生变化")
            return OriginalReadResult(
                sha256=hashlib.sha256(data).hexdigest(),
                size=len(data),
                data=data,
                relative_path=normalized,
                lot_id=lot_id,
            )
        except FileNotFoundError as exc:
            raise NotFoundError("原件不存在") from exc
        except NotADirectoryError as exc:
            raise CrossProjectIsolationError("原件路径包含非目录组件") from exc
        except OSError as exc:
            if exc.errno in {40, 20}:  # ELOOP / ENOTDIR
                raise CrossProjectIsolationError("原件路径疑似符号链接或目录逃逸") from exc
            raise
        finally:
            if file_fd is not None:
                os.close(file_fd)
            if dir_fd is not None:
                os.close(dir_fd)
            os.close(root_fd)

    def verify_hash(self, lot_id: str, relative_path: str, expected_sha256: str) -> bool:
        try:
            return self.read_original(lot_id, relative_path).sha256 == expected_sha256
        except NotFoundError:
            return False

    def reject_write_attempt(self, lot_id: str, relative_path: str) -> None:
        # Deliberately no filesystem access: the API is incapable of writes.
        self.normalize_relative_path(lot_id, relative_path)
        raise ReadOnlyOriginalsViolationError("01_originals/ 为代码级只读，禁止写入、覆盖或删除")
