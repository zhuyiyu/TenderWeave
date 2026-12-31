"""Linux adapter preserving dir_fd/O_NOFOLLOW/nlink and fcntl.flock semantics."""

from __future__ import annotations

import errno
import fcntl
import os
import stat as stat_module
import time
import uuid
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Iterator

from core.errors import BusyError, InvalidInputError, ScopeDeniedError, map_os_error

_O_DIR = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)


class LinuxFsAdapter:
    name = "linux"

    def validate_relative_path(self, relative_path: str) -> str:
        if not relative_path or "\x00" in relative_path or "\\" in relative_path:
            raise InvalidInputError("路径为空或含非法字符", field="relative_path")
        pure = PurePosixPath(relative_path)
        if pure.is_absolute() or any(part in {"", ".", ".."} for part in pure.parts):
            raise ScopeDeniedError("路径必须是受信根内相对路径", field="relative_path")
        return "/".join(pure.parts)

    def resolve_within(self, root: Path, relative_path: str) -> Path:
        relative = self.validate_relative_path(relative_path)
        resolved = (root.resolve() / relative).resolve(strict=False)
        if not resolved.is_relative_to(root.resolve()):
            raise ScopeDeniedError("路径逃逸受信根", field="relative_path")
        return resolved

    def _open_root(self, root: Path) -> int:
        try:
            return os.open(root, _O_DIR)
        except OSError as exc:
            raise ScopeDeniedError("受信根目录不可打开或为符号链接") from exc

    def _open_dirs(self, root_fd: int, parts: list[str], *, create: bool = False) -> int:
        current = root_fd
        owned: list[int] = []
        try:
            for part in parts:
                try:
                    nxt = os.open(part, _O_DIR, dir_fd=current)
                except FileNotFoundError:
                    if not create:
                        raise
                    try:
                        os.mkdir(part, 0o700, dir_fd=current)
                    except FileExistsError:
                        pass
                    nxt = os.open(part, _O_DIR, dir_fd=current)
                if current != root_fd:
                    os.close(current)
                current = nxt
                owned.append(current)
            return current
        except OSError as exc:
            if current != root_fd:
                os.close(current)
            if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                raise ScopeDeniedError("路径包含符号链接或非目录组件") from exc
            raise
        finally:
            for fd in owned[:-1]:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def read_file(self, root: Path, relative_path: str) -> bytes:
        relative = self.validate_relative_path(relative_path)
        parts = relative.split("/")
        root_fd = self._open_root(root)
        dir_fd = None
        file_fd = None
        try:
            dir_fd = self._open_dirs(root_fd, parts[:-1]) if len(parts) > 1 else root_fd
            file_fd = os.open(
                parts[-1],
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
                dir_fd=dir_fd,
            )
            info = os.fstat(file_fd)
            if not stat_module.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ScopeDeniedError("文件必须是常规文件且无硬链接")
            chunks: list[bytes] = []
            while True:
                chunk = os.read(file_fd, 1024 * 1024)
                if not chunk:
                    break
                chunks.append(chunk)
            return b"".join(chunks)
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                raise ScopeDeniedError("文件路径包含符号链接") from exc
            raise map_os_error(exc, operation="读取文件")
        finally:
            if file_fd is not None:
                os.close(file_fd)
            if dir_fd is not None and dir_fd != root_fd:
                os.close(dir_fd)
            os.close(root_fd)

    def write_file_atomic(
        self, root: Path, relative_path: str, data: bytes, *, overwrite: bool = False
    ) -> None:
        relative = self.validate_relative_path(relative_path)
        parts = relative.split("/")
        root_fd = self._open_root(root)
        dir_fd = None
        temp = f".tmp-{uuid.uuid4().hex}"
        created = False
        committed = False
        fd = None
        try:
            dir_fd = self._open_dirs(root_fd, parts[:-1], create=True) if len(parts) > 1 else root_fd
            fd = os.open(
                temp,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
                dir_fd=dir_fd,
            )
            created = True
            written = 0
            while written < len(data):
                written += os.write(fd, data[written:])
            os.fsync(fd)
            os.close(fd)
            fd = None
            if not overwrite:
                # No stat-then-replace window: link the complete temp inode
                # into place atomically and fail on any existing name.
                try:
                    os.link(
                        temp,
                        parts[-1],
                        src_dir_fd=dir_fd,
                        dst_dir_fd=dir_fd,
                        follow_symlinks=False,
                    )
                except FileExistsError as exc:
                    raise InvalidInputError("目标已存在，禁止覆盖", field="relative_path") from exc
                except OSError as exc:
                    raise map_os_error(exc, operation="不可覆盖发布文件") from exc
                else:
                    os.unlink(temp, dir_fd=dir_fd)
                    committed = True
                    return
            os.replace(temp, parts[-1], src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            committed = True
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                raise ScopeDeniedError("写入路径包含符号链接") from exc
            raise map_os_error(exc, operation="原子写入文件")
        finally:
            if fd is not None:
                os.close(fd)
            if created and not committed:
                try:
                    os.unlink(temp, dir_fd=dir_fd)
                except OSError:
                    pass
            if dir_fd is not None and dir_fd != root_fd:
                os.close(dir_fd)
            os.close(root_fd)

    @contextmanager
    def lock(self, root: Path, name: str = ".gaw.lock", timeout: float = 5.0) -> Iterator[None]:
        if not name or "/" in name or "\\" in name or name in {".", ".."}:
            raise ScopeDeniedError("锁文件名必须位于受信目录内")
        root_fd = self._open_root(root)
        fd = None
        try:
            fd = os.open(
                name, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=root_fd
            )
            info = os.fstat(fd)
            if not stat_module.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ScopeDeniedError("锁文件必须是常规文件且无硬链接")
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise BusyError("文件锁被占用")
                    time.sleep(0.05)
            try:
                path_info = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
            except OSError as exc:
                raise ScopeDeniedError("锁文件目录项在加锁后消失或被替换") from exc
            if (
                path_info.st_dev != info.st_dev
                or path_info.st_ino != info.st_ino
                or path_info.st_nlink != 1
            ):
                raise ScopeDeniedError("锁文件 fd 与目录项身份不一致")
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            if fd is not None:
                os.close(fd)
            os.close(root_fd)
