"""Windows path/reparse-point/private-ACL/lock adapter.

The pure path policy is testable on Linux.  Native operations are only used on
Windows and fail closed elsewhere; Linux never calls this adapter in production.
Reads and writes go through the shared ``windows_sqlite`` handle layer so
reparse points, hardlinks and private DACLs are enforced on pinned handles.
"""

from __future__ import annotations

import errno
import logging
import os
import stat as stat_module
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from core.errors import BusyError, InvalidInputError, ScopeDeniedError
from core.storage.platform import windows_sqlite

_LOGGER = logging.getLogger(__name__)
_READ_CHUNK = 1024 * 1024
_WRITE_CHUNK = 1024 * 1024
_TEMP_ATTEMPTS = 4
_LOCK_RETRY_ERRNOS = {errno.EACCES, errno.EAGAIN, errno.EDEADLK}
_LOCK_MIN_DELAY = 0.01
_LOCK_MAX_DELAY = 0.05
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *{f"COM{i}" for i in range(1, 10)},
    *{f"LPT{i}" for i in range(1, 10)},
}


def validate_windows_relative_path(relative_path: str) -> str:
    if not relative_path or "\x00" in relative_path:
        raise InvalidInputError("Windows 路径为空或含 NUL", field="relative_path")
    if "//" in relative_path or "\\\\" in relative_path:
        raise ScopeDeniedError("Windows 路径不允许重复/多义分隔符", field="relative_path")
    normalized = relative_path.replace("/", "\\")
    if normalized.startswith("\\") or normalized.startswith("/"):
        raise ScopeDeniedError("Windows 路径不允许 UNC/根绝对路径", field="relative_path")
    if len(normalized) >= 2 and normalized[1] == ":":
        raise ScopeDeniedError("Windows 路径不允许盘符", field="relative_path")
    if normalized.startswith("\\\\?\\") or normalized.startswith("\\\\.\\"):
        raise ScopeDeniedError("Windows 路径不允许设备命名空间", field="relative_path")
    parts = normalized.split("\\")
    for part in parts:
        if not part or part in {".", ".."}:
            raise ScopeDeniedError("Windows 路径不允许空组件或 ..", field="relative_path")
        if ":" in part:
            raise ScopeDeniedError("Windows 路径不允许 ADS 流", field="relative_path")
        if part != part.rstrip(" ."):
            raise ScopeDeniedError("Windows 路径不允许尾随空格或点", field="relative_path")
        if any(ord(ch) < 32 for ch in part):
            raise ScopeDeniedError("Windows 路径含控制字符", field="relative_path")
        if part.split(".")[0].upper() in _RESERVED:
            raise ScopeDeniedError("Windows 保留设备名", field="relative_path")
    return "\\".join(parts)


def _write_all(native: Any, handle: int, data: bytes) -> None:
    view = memoryview(data)
    offset = 0
    while offset < len(view):
        chunk = bytes(view[offset : offset + _WRITE_CHUNK])
        native.write_handle(handle, chunk)
        offset += len(chunk)


def _delete_owned_temp(native: Any, handle: int, identity: tuple[int, int], label: str) -> None:
    if windows_sqlite._meta(native, handle, directory=False) != identity:
        raise ScopeDeniedError("Windows 临时文件身份发生变化，拒绝清理", field="relative_path")
    windows_sqlite._check_acl(native, handle, require_protected=False, label=label)
    native.delete_handle(handle)


class WindowsFsAdapter:
    name = "windows"

    def validate_relative_path(self, relative_path: str) -> str:
        return validate_windows_relative_path(relative_path)

    def resolve_within(self, root: Path, relative_path: str) -> Path:
        relative = self.validate_relative_path(relative_path)
        root_resolved = root.resolve()
        candidate = root_resolved.joinpath(*relative.split("\\")).resolve(strict=False)
        try:
            candidate.relative_to(root_resolved)
        except ValueError as exc:
            raise ScopeDeniedError("Windows 路径逃逸受信根", field="relative_path") from exc
        return candidate

    def _assert_windows(self) -> None:
        if not windows_sqlite.is_windows():
            raise ScopeDeniedError("Windows 文件适配器只能在 Windows 原生环境运行")

    def _ensure_private_parents(self, native: Any, parent: Path) -> None:
        missing: list[Path] = []
        current = parent
        while True:
            try:
                handle = native.create_file(current, write=False, create_new=False, directory=True)
            except FileNotFoundError:
                missing.append(current)
                if current.parent == current:
                    raise ScopeDeniedError("Windows 目标父目录不存在且无法创建", field="relative_path") from None
                current = current.parent
                continue
            except OSError as exc:
                raise ScopeDeniedError("Windows 目标父目录不可安全打开", field="relative_path") from exc
            try:
                windows_sqlite._meta(native, handle, directory=True)
                windows_sqlite._check_acl(native, handle, require_protected=False, label="目标父目录")
            finally:
                native.close(handle)
            break
        for path in reversed(missing):
            created = False
            try:
                native.create_private_directory(path)
                created = True
            except FileExistsError:
                created = False
            except OSError as exc:
                raise ScopeDeniedError("Windows 目标目录不可原生私有创建", field="relative_path") from exc
            try:
                handle = native.create_file(path, write=False, create_new=False, directory=True)
            except OSError as exc:
                raise ScopeDeniedError("Windows 目标目录创建后不可安全打开", field="relative_path") from exc
            try:
                windows_sqlite._meta(native, handle, directory=True)
                windows_sqlite._check_acl(native, handle, require_protected=created, label="目标目录")
            finally:
                native.close(handle)

    def _verify_existing_target(self, native: Any, candidate: Path, relative_path: str) -> tuple[int, int] | None:
        try:
            handle = native.create_file(candidate, write=False, create_new=False, attributes_only=True)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ScopeDeniedError("Windows 覆盖目标不可安全打开", field="relative_path") from exc
        try:
            identity = windows_sqlite._meta(native, handle, directory=False)
            windows_sqlite._check_acl(native, handle, require_protected=False, label=relative_path)
            return identity
        finally:
            native.close(handle)

    def read_file(self, root: Path, relative_path: str) -> bytes:
        self._assert_windows()
        candidate = self.resolve_within(root, relative_path)
        native = windows_sqlite._native()
        try:
            handle = native.create_file(candidate, write=False, create_new=False)
        except OSError as exc:
            raise ScopeDeniedError("Windows 文件不可安全打开或为重解析点", field="relative_path") from exc
        try:
            windows_sqlite._meta(native, handle, directory=False)
            windows_sqlite._check_acl(native, handle, require_protected=False, label=relative_path)
            chunks: list[bytes] = []
            try:
                while True:
                    chunk = native.read_handle_chunk(handle, _READ_CHUNK)
                    if not chunk:
                        break
                    chunks.append(chunk)
            except OSError as exc:
                raise ScopeDeniedError("Windows 文件读取失败", field="relative_path") from exc
            return b"".join(chunks)
        finally:
            native.close(handle)

    def write_file_atomic(self, root: Path, relative_path: str, data: bytes, *, overwrite: bool = False) -> None:
        self._assert_windows()
        candidate = self.resolve_within(root, relative_path)
        native = windows_sqlite._native()
        self._ensure_private_parents(native, candidate.parent)
        parent_handle: int | None = None
        temp_handle: int | None = None
        temp_identity: tuple[int, int] | None = None
        published = False
        try:
            try:
                opened_parent = native.create_file(candidate.parent, write=False, create_new=False, directory=True)
            except OSError as exc:
                raise ScopeDeniedError("Windows 目标父目录不可安全打开", field="relative_path") from exc
            parent_handle = opened_parent
            parent_identity = windows_sqlite._meta(native, opened_parent, directory=True)
            windows_sqlite._check_acl(native, opened_parent, require_protected=False, label="目标父目录")
            existing_identity = self._verify_existing_target(native, candidate, relative_path) if overwrite else None
            for _attempt in range(_TEMP_ATTEMPTS):
                temp_path = candidate.parent / f".tmp-{uuid.uuid4().hex}"
                try:
                    temp_handle = native.create_file(temp_path, write=True, create_new=True, delete_access=True)
                    break
                except FileExistsError as exc:
                    if not windows_sqlite._is_already_exists(exc):
                        raise ScopeDeniedError("Windows 临时文件创建竞态错误不可识别", field="relative_path") from exc
                    temp_handle = None
                except OSError as exc:
                    raise ScopeDeniedError("Windows 临时文件不可安全创建", field="relative_path") from exc
            if temp_handle is None:
                raise InvalidInputError("Windows 临时文件名冲突，拒绝覆盖已存在目录项", field="relative_path")
            temp_identity = windows_sqlite._meta(native, temp_handle, directory=False)
            windows_sqlite._check_acl(native, temp_handle, require_protected=True, label=relative_path)
            try:
                _write_all(native, temp_handle, data)
                native.flush(temp_handle)
            except (OSError, ScopeDeniedError) as exc:
                raise ScopeDeniedError("Windows 文件写入失败", field="relative_path") from exc
            if windows_sqlite._meta(native, temp_handle, directory=False) != temp_identity:
                raise ScopeDeniedError("Windows 临时文件句柄身份发生变化", field="relative_path")
            if windows_sqlite._meta(native, opened_parent, directory=True) != parent_identity:
                raise ScopeDeniedError("Windows 目标父目录身份发生变化", field="relative_path")
            windows_sqlite._check_acl(native, opened_parent, require_protected=False, label="目标父目录")
            if overwrite and self._verify_existing_target(native, candidate, relative_path) != existing_identity:
                raise ScopeDeniedError("Windows 覆盖目标在写入期间发生变化", field="relative_path")
            try:
                if overwrite:
                    native.replace_handle(temp_handle, candidate)
                else:
                    native.rename_handle(temp_handle, candidate, replace=False)
            except FileExistsError as exc:
                if overwrite:
                    raise ScopeDeniedError("Windows 文件原子替换失败", field="relative_path") from exc
                if not windows_sqlite._is_already_exists(exc):
                    raise ScopeDeniedError("Windows 文件发布冲突错误不可识别", field="relative_path") from exc
                raise InvalidInputError("目标已存在，禁止覆盖", field="relative_path") from exc
            except OSError as exc:
                raise ScopeDeniedError("Windows 文件原子发布失败", field="relative_path") from exc
            published = True
            if windows_sqlite._meta(native, temp_handle, directory=False) != temp_identity:
                raise ScopeDeniedError("Windows 文件发布后句柄身份不一致", field="relative_path")
            windows_sqlite._check_acl(native, temp_handle, require_protected=True, label=relative_path)
        except BaseException:
            if not published and temp_handle is not None and temp_identity is not None:
                try:
                    _delete_owned_temp(native, temp_handle, temp_identity, relative_path)
                except Exception as cleanup_exc:
                    _LOGGER.warning(
                        "windows fs temp cleanup refused (%s: %s)",
                        type(cleanup_exc).__name__,
                        cleanup_exc,
                    )
            raise
        finally:
            if temp_handle is not None:
                native.close(temp_handle)
            if parent_handle is not None:
                native.close(parent_handle)

    @contextmanager
    def lock(self, root: Path, name: str = ".gaw.lock", timeout: float = 5.0) -> Iterator[None]:
        self._assert_windows()
        import msvcrt

        path = self.resolve_within(root, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOINHERIT", 0), 0o600)
        try:
            info = os.fstat(fd)
            if (
                not stat_module.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise ScopeDeniedError("Windows 锁文件必须是常规文件且无硬链接")
            deadline = time.monotonic() + max(0.0, timeout)
            delay = _LOCK_MIN_DELAY
            while True:
                os.lseek(fd, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in _LOCK_RETRY_ERRNOS:
                        raise ScopeDeniedError("Windows 文件锁不可用，拒绝无锁运行") from exc
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise BusyError("文件锁被占用") from exc
                    time.sleep(min(delay, remaining))
                    delay = min(delay * 2, _LOCK_MAX_DELAY)
            try:
                yield
            finally:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)
