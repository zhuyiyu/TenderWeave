"""Windows native SQLite guard for a private --root (P1 read-only/no-takeover).

Existing directories are verified read-only (no ACL writes/takeover); missing
directories are created natively with protected OICI private SD, and creation
races are classified by the structured FileExistsError winerror contract and then
re-verified read-only. The unresolved original root path is checked component by
component for reparse points before comparing identity with the resolved root.
No SQLite VFS fd->inode proof exists; shared/non-private roots, reparse/hardlink
or foreign-owner targets fail closed with zero filesystem/ACL writes.
"""

from __future__ import annotations

import ctypes
import logging
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.errors import InvalidInputError, InvalidStateError, NotFoundError, ScopeDeniedError
from core.storage.platform import windows_acl

if TYPE_CHECKING:
    from core.storage.db import ProjectPaths

_LOGGER = logging.getLogger(__name__)

_DB_NAMES = {"project.db", "checkpoints.db", "review_checkpoints.sqlite"}
_STAGING_RE = re.compile(r"^\.project\.db\.init-[0-9a-f]{32}$")
_RESERVED = {"CON", "PRN", "AUX", "NUL", *{f"COM{i}" for i in range(1, 10)}, *{f"LPT{i}" for i in range(1, 10)}}
_READ, _WRITE, _READ_CONTROL = 0x80000000, 0x40000000, 0x20000
_DELETE = 0x00010000
_READ_ATTR = 0x80
_TRAVERSE = 0x20
_SHARE_READ, _SHARE_WRITE, _SHARE_DELETE = 0x1, 0x2, 0x4
_SHARE_RW = _SHARE_READ | _SHARE_WRITE
_OPEN_EXISTING, _CREATE_NEW = 3, 1
_OPEN_REPARSE, _BACKUP_SEMANTICS, _WRITE_THROUGH = 0x00200000, 0x02000000, 0x8
_FILE_RENAME_INFO_CLASS = 3
_FILE_DISPOSITION_INFO_CLASS = 4
DELETE_HANDLE_ACCESS = _DELETE | _READ_ATTR | _READ_CONTROL
_ATTR_DIR, _ATTR_REPARSE, _DISK = 0x10, 0x400, 1
_EXISTS_ERR, _MISSING_ERR = {80, 183}, {2, 3}
_INVALID = ctypes.c_void_p(-1).value or 0


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [
        ("nLength", ctypes.c_uint32),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", ctypes.c_int32),
    ]


class _FileRenameInfo(ctypes.Structure):
    _fields_ = [
        ("ReplaceIfExists", ctypes.c_uint32),
        ("RootDirectory", ctypes.c_void_p),
        ("FileNameLength", ctypes.c_uint32),
        ("FileName", ctypes.c_wchar * 1),
    ]


class _FileDispositionInfo(ctypes.Structure):
    _fields_ = [("DeleteFile", ctypes.c_ubyte)]


FileIdentity = tuple[int, int]


def _os_name() -> str:
    return os.name


def is_windows() -> bool:
    """Test seam shared with simulated-Windows regressions."""
    return _os_name() == "nt"


def validate_component(name: str, *, field: str = "path") -> str:
    bad = (
        not isinstance(name, str)
        or not name
        or name in {".", ".."}
        or any(ch in name for ch in ("/", "\\", "\x00", ":"))
    )
    bad = (
        bad or any(ord(ch) < 32 for ch in name) or name != name.rstrip(" .") or name.split(".")[0].upper() in _RESERVED
    )
    if bad:
        raise ScopeDeniedError("Windows 路径组件不安全或含歧义", field=field)
    return name


def validate_db_name(name: str) -> None:
    if name not in _DB_NAMES and not _STAGING_RE.fullmatch(name):
        raise InvalidInputError("不支持的数据库文件名", field="db_name")


def private_acl_reason(snapshot: windows_acl.DaclSnapshot, user_sid: str, *, require_protected: bool) -> str | None:
    snap = (
        snapshot
        if require_protected
        else windows_acl.DaclSnapshot(snapshot.present, True, snapshot.is_null, snapshot.owner_sid, snapshot.aces)
    )
    return windows_acl.evaluate_private_acl(snap, user_sid)


def _ext_path(path: Path) -> str:
    raw = os.path.abspath(str(path)).replace("/", "\\")
    return (
        raw if raw.startswith("\\\\?\\") else ("\\\\?\\UNC\\" + raw[2:] if raw.startswith("\\\\") else "\\\\?\\" + raw)
    )


def _raw_abs(path: Path) -> Path:
    expanded = Path(path).expanduser()
    if ".." in expanded.parts:
        raise ScopeDeniedError("项目根目录路径不允许包含 .. 组件", field="path")
    return expanded if expanded.is_absolute() else Path.cwd() / expanded


class _Win32Native:
    def __init__(self, k32: Any, adv: Any, wt: Any) -> None:
        self.k32, self.adv, self.wt = k32, adv, wt

    @classmethod
    def load(cls) -> _Win32Native:
        if _os_name() != "nt":
            raise ScopeDeniedError("Windows 原生 SQLite 句柄守卫只能在 Windows 原生环境使用")
        try:
            k32, adv, wt = windows_acl._apis()
            k32.CreateDirectoryW.argtypes, k32.CreateDirectoryW.restype = [wt.LPCWSTR, ctypes.c_void_p], wt.BOOL
            k32.MoveFileExW.argtypes, k32.MoveFileExW.restype = [wt.LPCWSTR, wt.LPCWSTR, wt.DWORD], wt.BOOL
            k32.FlushFileBuffers.argtypes, k32.FlushFileBuffers.restype = [wt.HANDLE], wt.BOOL
            k32.DeleteFileW.argtypes, k32.DeleteFileW.restype = [wt.LPCWSTR], wt.BOOL
            k32.ReadFile.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
            k32.ReadFile.restype = wt.BOOL
            k32.WriteFile.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
            k32.WriteFile.restype = wt.BOOL
            k32.SetFileInformationByHandle.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
            k32.SetFileInformationByHandle.restype = wt.BOOL
        except (OSError, AttributeError) as exc:
            raise ScopeDeniedError("Windows 原生 SQLite 守卫 API 不可用，拒绝打开项目数据库") from exc
        return cls(k32, adv, wt)

    def _user_sid(self) -> str:
        return str(windows_acl._current_user_sid(self.k32, self.adv, self.wt))

    def _sddl(self, *, inherit: bool) -> str:
        sid = self._user_sid()
        if not sid.startswith("S-") or any(ch not in "0123456789S-" for ch in sid):
            raise ScopeDeniedError("当前用户 SID 格式不合法")
        f = "OICI" if inherit else ""
        return (
            f"D:P(A;{f};FA;;;{sid})(A;{f};FA;;;{windows_acl.SYSTEM_SID})(A;{f};FA;;;{windows_acl.ADMINISTRATORS_SID})"
        )

    def _build_sd(self, sddl: str) -> int:
        sd = ctypes.c_void_p()
        if (
            not self.adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(sd), None)
            or not sd.value
        ):
            raise OSError(ctypes.get_last_error(), "SDDL conversion failed")
        return int(sd.value)

    def create_private_directory(self, path: Path) -> None:
        sd_addr = self._build_sd(self._sddl(inherit=True))
        sa = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), sd_addr, 0)
        try:
            if self.k32.CreateDirectoryW(_ext_path(path), ctypes.cast(ctypes.byref(sa), ctypes.c_void_p)):
                return
            err = int(ctypes.get_last_error())
            if err in _EXISTS_ERR:
                raise FileExistsError(err, os.strerror(err), str(path))
            if err in _MISSING_ERR:
                raise FileNotFoundError(err, os.strerror(err), str(path))
            raise OSError(err, "CreateDirectoryW failed")
        finally:
            self.k32.LocalFree(ctypes.c_void_p(sd_addr))

    def create_file(
        self,
        path: Path,
        *,
        write: bool,
        create_new: bool,
        directory: bool = False,
        attributes_only: bool = False,
        allow_delete_share: bool = False,
        share_mode: int | None = None,
        delete_access: bool = False,
    ) -> int:
        if delete_access and directory:
            raise ScopeDeniedError("目录句柄不授予删除权限")
        if attributes_only:
            access = _READ_ATTR | _READ_CONTROL
        elif directory:
            access = _READ | _READ_CONTROL | _TRAVERSE
        else:
            access = _READ | _READ_CONTROL | (_WRITE if write else 0)
        if delete_access:
            access |= DELETE_HANDLE_ACCESS
        share = share_mode if share_mode is not None else _SHARE_RW | (_SHARE_DELETE if allow_delete_share else 0)
        flags = _OPEN_REPARSE | (_BACKUP_SEMANTICS if directory else 0)
        sd_addr, sa_ptr = 0, None
        if create_new:
            sd_addr = self._build_sd(self._sddl(inherit=directory))
            sa = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), sd_addr, 0)
            sa_ptr = ctypes.cast(ctypes.byref(sa), ctypes.c_void_p)
        try:
            raw = self.k32.CreateFileW(
                _ext_path(path), access, share, sa_ptr, _CREATE_NEW if create_new else _OPEN_EXISTING, flags, None
            )
            handle = int(raw) if raw is not None else 0
            if handle in (0, _INVALID):
                err = int(ctypes.get_last_error())
                if create_new and err in _EXISTS_ERR:
                    raise FileExistsError(err, os.strerror(err), str(path))
                if err in _MISSING_ERR:
                    raise FileNotFoundError(err, os.strerror(err), str(path))
                raise OSError(err, "CreateFileW failed")
            return handle
        finally:
            if sd_addr:
                self.k32.LocalFree(ctypes.c_void_p(sd_addr))

    def close(self, handle: int) -> None:
        if handle:
            self.k32.CloseHandle(handle)

    def file_info(self, handle: int) -> tuple[bool, int, int, int, int]:
        if int(self.k32.GetFileType(handle)) != _DISK:
            return False, 0, 0, 0, 0
        info = windows_acl._ByHandleFileInformation()
        if not self.k32.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise OSError(ctypes.get_last_error(), "GetFileInformationByHandle failed")
        idx = (int(info.nFileIndexHigh) << 32) | int(info.nFileIndexLow)
        return True, int(info.dwFileAttributes), int(info.nNumberOfLinks), int(info.dwVolumeSerialNumber), idx

    def private_acl_reason(self, handle: int, *, require_protected: bool) -> str | None:
        try:
            snapshot = windows_acl._snapshot_from_handle(self.k32, self.adv, handle)
        except OSError as exc:
            raise ScopeDeniedError("目标私有 ACL 不可读取") from exc
        return private_acl_reason(snapshot, self._user_sid(), require_protected=require_protected)

    def flush(self, handle: int) -> None:
        if not self.k32.FlushFileBuffers(handle):
            raise OSError(ctypes.get_last_error(), "FlushFileBuffers failed")

    def read_handle(self, handle: int, max_bytes: int) -> bytes:
        """Read at most max_bytes + 1 from a synchronous handle (fail closed)."""
        if max_bytes <= 0:
            raise ScopeDeniedError("读取上限必须为正整数")
        chunks: list[bytes] = []
        total = 0
        while total <= max_bytes:
            size = min(65536, max_bytes + 1 - total)
            buf = ctypes.create_string_buffer(size)
            read = self.wt.DWORD(0)
            if not self.k32.ReadFile(handle, buf, size, ctypes.byref(read), None):
                err = int(ctypes.get_last_error())
                if err == 38:  # ERROR_HANDLE_EOF
                    break
                raise OSError(err, "ReadFile failed")
            if not read.value:
                break
            chunks.append(buf.raw[: read.value])
            total += int(read.value)
        data = b"".join(chunks)
        if len(data) > max_bytes:
            raise ScopeDeniedError("私有文件超过大小上限")
        return data

    def read_handle_chunk(self, handle: int, size: int) -> bytes:
        """Read up to ``size`` bytes from a synchronous handle (empty at EOF)."""
        if size <= 0:
            raise ScopeDeniedError("读取块大小必须为正整数")
        buf = ctypes.create_string_buffer(size)
        read = self.wt.DWORD(0)
        if not self.k32.ReadFile(handle, buf, size, ctypes.byref(read), None):
            err = int(ctypes.get_last_error())
            if err == 38:  # ERROR_HANDLE_EOF
                return b""
            raise OSError(err, "ReadFile failed")
        return buf.raw[: read.value]

    def write_handle(self, handle: int, data: bytes) -> None:
        buf = ctypes.create_string_buffer(data, max(1, len(data)))
        offset = 0
        while offset < len(data):
            written = self.wt.DWORD(0)
            if not self.k32.WriteFile(
                handle, ctypes.byref(buf, offset), len(data) - offset, ctypes.byref(written), None
            ):
                raise OSError(int(ctypes.get_last_error()), "WriteFile failed")
            if not written.value:
                raise ScopeDeniedError("私有文件写入无进展")
            offset += int(written.value)

    def move_noreplace(self, src: Path, dst: Path) -> None:
        if self.k32.MoveFileExW(_ext_path(src), _ext_path(dst), _WRITE_THROUGH):
            return
        err = int(ctypes.get_last_error())
        if err in _EXISTS_ERR:
            raise FileExistsError(err, os.strerror(err), str(dst))
        if err in _MISSING_ERR:
            raise FileNotFoundError(err, os.strerror(err), str(src))
        raise OSError(err, "MoveFileExW failed")

    def move_replace(self, src: Path, dst: Path) -> None:
        if self.k32.MoveFileExW(_ext_path(src), _ext_path(dst), _WRITE_THROUGH | 0x1):
            return
        err = int(ctypes.get_last_error())
        if err in _MISSING_ERR:
            raise FileNotFoundError(err, os.strerror(err), str(src))
        raise OSError(err, "MoveFileExW replace failed")

    def _rename_handle_to(self, handle: int, target_path: Path, *, replace: bool) -> None:
        path = Path(target_path)
        if not path.is_absolute():
            raise ScopeDeniedError("工作文件发布目标必须是完整扩展路径")
        extended = _ext_path(path)
        if not extended.startswith("\\\\?\\"):
            raise ScopeDeniedError("工作文件发布目标必须是完整扩展路径")
        encoded = extended.encode("utf-16-le")
        offset = _FileRenameInfo.FileName.offset
        size = ctypes.sizeof(_FileRenameInfo) + len(encoded)
        buffer = ctypes.create_string_buffer(size)
        info = _FileRenameInfo.from_buffer(buffer)
        info.ReplaceIfExists = 1 if replace else 0
        info.RootDirectory = None
        info.FileNameLength = len(encoded)
        ctypes.memmove(ctypes.addressof(buffer) + offset, encoded, len(encoded))
        if self.k32.SetFileInformationByHandle(
            handle, _FILE_RENAME_INFO_CLASS, ctypes.cast(buffer, ctypes.c_void_p), size
        ):
            return
        err = int(ctypes.get_last_error())
        if err in _EXISTS_ERR:
            raise FileExistsError(err, os.strerror(err), extended)
        if err in _MISSING_ERR:
            raise FileNotFoundError(err, os.strerror(err), extended)
        action = "replace" if replace else "rename"
        raise OSError(err, f"SetFileInformationByHandle {action} failed")

    def rename_handle(self, handle: int, target_path: Path, *, replace: bool = False) -> None:
        if replace:
            raise ScopeDeniedError("工作文件发布不允许覆盖")
        self._rename_handle_to(handle, target_path, replace=False)

    def replace_handle(self, handle: int, target_path: Path) -> None:
        self._rename_handle_to(handle, target_path, replace=True)

    def delete_handle(self, handle: int) -> None:
        info = _FileDispositionInfo(1)
        if not self.k32.SetFileInformationByHandle(
            handle, _FILE_DISPOSITION_INFO_CLASS, ctypes.cast(ctypes.byref(info), ctypes.c_void_p), ctypes.sizeof(info)
        ):
            raise OSError(int(ctypes.get_last_error()), "SetFileInformationByHandle delete failed")

    def delete_file(self, path: Path) -> None:
        if self.k32.DeleteFileW(_ext_path(path)):
            return
        err = int(ctypes.get_last_error())
        if err in _MISSING_ERR:
            raise FileNotFoundError(err, os.strerror(err), str(path))
        raise OSError(err, "DeleteFileW failed")


_NATIVE: Any | None = None


def _native() -> Any:
    global _NATIVE
    if _NATIVE is None:
        _NATIVE = _Win32Native.load()
    return _NATIVE


def _meta(native: Any, handle: int, *, directory: bool) -> FileIdentity:
    try:
        disk, attrs, nlink, volume, index = native.file_info(handle)
    except OSError as exc:
        raise ScopeDeniedError("目标安全元数据不可读取") from exc
    if not disk:
        raise ScopeDeniedError("目标不是磁盘文件或目录（拒绝设备/管道）")
    if attrs & _ATTR_REPARSE:
        raise ScopeDeniedError("拒绝符号链接或重解析点")
    if directory and not attrs & _ATTR_DIR:
        raise ScopeDeniedError("目标必须是普通目录")
    if not directory and (attrs & _ATTR_DIR or nlink != 1):
        raise ScopeDeniedError("目标必须是常规文件且无硬链接")
    return (volume, index)


def _check_acl(native: Any, handle: int, *, require_protected: bool, label: str) -> None:
    reason = native.private_acl_reason(handle, require_protected=require_protected)
    if reason is not None:
        raise ScopeDeniedError(f"{label} 私有 ACL 校验未通过: {reason}")


def _close_all(native: Any, handles: list[int]) -> None:
    for handle in handles:
        if handle:
            native.close(handle)


def _prefix_paths(path: Path) -> list[Path]:
    parts, cur = [], path
    while True:
        parts.append(cur)
        if cur.parent == cur:
            return list(reversed(parts))
        cur = cur.parent


def _is_already_exists(exc: OSError) -> bool:
    return exc.errno in _EXISTS_ERR or getattr(exc, "winerror", None) in _EXISTS_ERR


def _is_missing(exc: OSError) -> bool:
    return exc.errno in _MISSING_ERR or getattr(exc, "winerror", None) in _MISSING_ERR


def _create_dir_native(native: Any, path: Path) -> bool:
    try:
        native.create_private_directory(path)
        return True
    except FileExistsError as exc:
        if not _is_already_exists(exc):
            raise ScopeDeniedError(f"项目目录创建竞态错误不可识别: {path.name}") from exc
        return False
    except OSError as exc:
        raise ScopeDeniedError(f"项目目录不可原生私有创建: {path.name}") from exc


def _open_dir(native: Any, path: Path, *, label: str) -> int:
    try:
        handle = native.create_file(path, write=False, create_new=False, directory=True)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ScopeDeniedError(f"{label} 不可安全打开或为链接") from exc
    try:
        _meta(native, handle, directory=True)
        return handle
    except BaseException:
        native.close(handle)
        raise


def _open_existing_dir(native: Any, path: Path, *, label: str) -> int:
    try:
        handle = _open_dir(native, path, label=label)
    except FileNotFoundError as exc:
        raise ScopeDeniedError(f"{label} 不存在", field="path") from exc
    try:
        _check_acl(native, handle, require_protected=False, label=label)
        return handle
    except BaseException:
        native.close(handle)
        raise


def _open_root_chain_handles(native: Any, raw_root: Path, resolved_root: Path, *, create: bool) -> list[int]:
    """Open and verify every existing prefix of ``raw_root`` with ownership retained.

    Success transfers every opened directory handle to the caller; failure closes all
    handles opened so far.  Retaining the full chain keeps each verified ancestor pinned
    against rename/reparse replacement for the lifetime of the caller's access.
    """
    prefixes = _prefix_paths(raw_root)
    held: list[int] = []
    try:
        first_missing = len(prefixes)
        for index, prefix in enumerate(prefixes):
            try:
                handle = native.create_file(prefix, write=False, create_new=False, directory=True)
            except FileNotFoundError:
                first_missing = index
                break
            except OSError as exc:
                raise ScopeDeniedError("项目根目录路径不可安全打开") from exc
            try:
                _meta(native, handle, directory=True)
            except BaseException:
                native.close(handle)
                raise
            held.append(handle)
        if first_missing < len(prefixes):
            if not create:
                raise FileNotFoundError("项目根目录不存在")
            for prefix in prefixes[first_missing:]:
                created = _create_dir_native(native, prefix)
                try:
                    handle = _open_dir(native, prefix, label="项目根目录")
                except FileNotFoundError as exc:
                    raise ScopeDeniedError("项目根目录创建后不可见") from exc
                try:
                    _check_acl(native, handle, require_protected=created, label="项目根目录")
                except BaseException:
                    native.close(handle)
                    raise
                held.append(handle)
        raw_handle = held[-1]
        _check_acl(native, raw_handle, require_protected=False, label="项目根目录")
        try:
            resolved_handle = native.create_file(resolved_root, write=False, create_new=False, directory=True)
        except OSError as exc:
            raise ScopeDeniedError("项目根目录解析路径不可安全打开") from exc
        try:
            raw_identity = _meta(native, raw_handle, directory=True)
            resolved_identity = _meta(native, resolved_handle, directory=True)
        finally:
            native.close(resolved_handle)
        if raw_identity != resolved_identity:
            raise ScopeDeniedError("原始项目根目录与解析路径身份不一致")
        return held
    except BaseException:
        _close_all(native, held)
        raise


def _open_root_chain(native: Any, raw_root: Path, resolved_root: Path, *, create: bool) -> int:
    held = _open_root_chain_handles(native, raw_root, resolved_root, create=create)
    for handle in held[:-1]:
        native.close(handle)
    return held[-1]


def _raw_root(paths: ProjectPaths) -> Path:
    original = getattr(paths, "original_projects_root", None)
    return _raw_abs(Path(original) if original is not None else Path(paths.projects_root))


def _layout(paths: ProjectPaths) -> tuple[Path, Path, Path]:
    root, project = Path(paths.projects_root), Path(paths.root)
    validate_component(paths.project_id, field="project_id")
    if project.name != paths.project_id or project.parent != root:
        raise ScopeDeniedError("项目根目录逃逸受信 projects_root", field="project_id")
    return _raw_root(paths), root, project


def _pin_existing_layout(native: Any, raw_root: Path, root: Path, project: Path) -> list[int]:
    pins: list[int] = []
    try:
        try:
            root_handle = _open_root_chain(native, raw_root, root, create=False)
        except FileNotFoundError as exc:
            raise ScopeDeniedError("项目根目录不存在", field="path") from exc
        pins.append(root_handle)
        pins.append(_open_existing_dir(native, project, label="项目目录"))
        return pins
    except BaseException:
        _close_all(native, pins)
        raise


def _resolve_root(raw_root: Path) -> Path:
    try:
        return raw_root.resolve(strict=False)
    except OSError as exc:
        raise ScopeDeniedError("项目根目录路径不可解析") from exc


def ensure_root_directory(path: Path) -> None:
    raw_root = _raw_abs(Path(path))
    native = _native()
    handle = _open_root_chain(native, raw_root, _resolve_root(raw_root), create=True)
    native.close(handle)


def verify_root_directory(path: Path, *, missing_ok: bool = False) -> bool:
    raw_root = _raw_abs(Path(path))
    native = _native()
    try:
        handle = _open_root_chain(native, raw_root, _resolve_root(raw_root), create=False)
    except FileNotFoundError:
        if missing_ok:
            return False
        raise ScopeDeniedError("项目根目录不存在", field="path") from None
    native.close(handle)
    return True


def _target_prefixes(project: Path, targets: Sequence[Path]) -> list[Path]:
    prefixes: list[Path] = [project]
    for target in targets:
        candidate = Path(target)
        if candidate == project:
            continue
        try:
            relative = candidate.relative_to(project)
        except ValueError as exc:
            raise ScopeDeniedError("项目目录逃逸受信根", field="path") from exc
        for part in relative.parts:
            validate_component(part, field="path")
        for depth in range(1, len(relative.parts) + 1):
            path = project / Path(*relative.parts[:depth])
            if path not in prefixes:
                prefixes.append(path)
    return prefixes


def ensure_project_directories(paths: ProjectPaths, targets: Sequence[Path]) -> None:
    raw_root, root, project = _layout(paths)
    prefixes = _target_prefixes(project, targets)
    native = _native()
    root_handle = _open_root_chain(native, raw_root, root, create=True)
    try:
        missing: set[Path] = set()
        for path in prefixes:
            try:
                handle = _open_dir(native, path, label="项目目录")
            except FileNotFoundError:
                missing.add(path)
                continue
            try:
                _check_acl(native, handle, require_protected=False, label="项目目录")
            finally:
                native.close(handle)
        for path in sorted(missing, key=lambda item: len(item.parts)):
            created = _create_dir_native(native, path)
            try:
                handle = _open_dir(native, path, label="项目目录")
            except FileNotFoundError as exc:
                raise ScopeDeniedError("项目目录创建后不可见") from exc
            try:
                _check_acl(native, handle, require_protected=created, label="项目目录")
            finally:
                native.close(handle)
    finally:
        native.close(root_handle)


def _probe_file(
    native: Any,
    path: Path,
    label: str,
    *,
    require_protected: bool = False,
    share_read_only: bool = False,
) -> FileIdentity | None:
    try:
        handle = native.create_file(
            path,
            write=False,
            create_new=False,
            attributes_only=True,
            allow_delete_share=not share_read_only,
            share_mode=_SHARE_READ if share_read_only else None,
        )
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ScopeDeniedError(f"{label} 不可安全打开") from exc
    try:
        identity = _meta(native, handle, directory=False)
        _check_acl(native, handle, require_protected=require_protected, label=label)
        return identity
    finally:
        native.close(handle)


class _PrivateDirChain:
    def __init__(self, native: Any, dirs: list[tuple[Path, int, FileIdentity]]) -> None:
        self.native = native
        self.dirs = dirs

    def revalidate(self) -> None:
        for _path, handle, identity in self.dirs:
            if _meta(self.native, handle, directory=True) != identity:
                raise ScopeDeniedError("输出目录守卫句柄身份发生变化", field="path")

    def close(self) -> None:
        dirs, self.dirs = self.dirs, []
        _close_all(self.native, [handle for _path, handle, _identity in dirs])


def _safe_absolute_path(path: Path, *, field: str = "out") -> Path:
    raw = Path(path)
    if ".." in raw.parts or "\x00" in str(raw):
        raise InvalidInputError("输出路径不允许路径穿越或含非法字符", field=field)
    absolute = Path(os.path.abspath(str(raw)))
    for part in absolute.parts:
        if part != absolute.anchor:
            validate_component(part, field=field)
    return absolute


def _open_dir_chain(native: Any, directory: Path, *, create: bool, label: str, field: str = "out") -> _PrivateDirChain:
    prefixes = _prefix_paths(directory)
    dirs: list[tuple[Path, int, FileIdentity]] = []
    try:
        for index, prefix in enumerate(prefixes):
            created = False
            try:
                handle = native.create_file(prefix, write=False, create_new=False, directory=True)
            except FileNotFoundError:
                if not create:
                    raise ScopeDeniedError(f"{label}不存在", field=field) from None
                created = _create_dir_native(native, prefix)
                try:
                    handle = _open_dir(native, prefix, label=label)
                except FileNotFoundError as exc:
                    raise ScopeDeniedError(f"{label}创建后不可见", field=field) from exc
            except OSError as exc:
                raise ScopeDeniedError(f"{label}不可安全打开或为链接", field=field) from exc
            try:
                identity = _meta(native, handle, directory=True)
                if created or index == len(prefixes) - 1:
                    _check_acl(native, handle, require_protected=created, label=label)
            except BaseException:
                native.close(handle)
                raise
            dirs.append((prefix, handle, identity))
        return _PrivateDirChain(native, dirs)
    except BaseException:
        _close_all(native, [handle for _path, handle, _identity in dirs])
        raise


def ensure_private_directory(path: Path, *, label: str = "输出目录") -> Path:
    """Create missing directory components with private ACL and reject reparse points."""
    target = _safe_absolute_path(path)
    native = _native()
    chain = _open_dir_chain(native, target, create=True, label=label)
    chain.close()
    return target


def _probe_leaf_identity(native: Any, path: Path, label: str, *, field: str = "out") -> FileIdentity | None:
    try:
        handle = native.create_file(path, write=False, create_new=False, attributes_only=True, allow_delete_share=True)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ScopeDeniedError(f"{label}不可安全打开或为链接", field=field) from exc
    try:
        return _meta(native, handle, directory=False)
    finally:
        native.close(handle)


def probe_regular_leaf(path: Path, *, label: str = "输出文件") -> bool:
    target = _safe_absolute_path(path)
    return _probe_leaf_identity(_native(), target, label) is not None


def _delete_temp_handle(native: Any, handle: int, identity: FileIdentity) -> None:
    if _meta(native, handle, directory=False) != identity:
        raise ScopeDeniedError("输出临时文件身份发生变化，拒绝删除", field="out")
    _check_acl(native, handle, require_protected=False, label="输出临时文件")
    native.delete_handle(handle)


def _delete_temp_path(native: Any, path: Path) -> None:
    try:
        handle = native.create_file(path, write=False, create_new=False, attributes_only=True, delete_access=True)
    except FileNotFoundError:
        return
    try:
        _meta(native, handle, directory=False)
        native.delete_handle(handle)
    finally:
        native.close(handle)


def write_private_file_atomic(
    path: Path,
    data: bytes,
    *,
    overwrite: bool,
    label: str = "输出文件",
    validate: Callable[[Path], None] | None = None,
    before_commit: Callable[[], None] | None = None,
) -> Path:
    """Publish bytes through a private temp handle with reparse/ACL checks and atomic rename."""
    target = _safe_absolute_path(path)
    native = _native()
    chain = _open_dir_chain(native, target.parent, create=True, label=f"{label}目录")
    temp_handle = 0
    temp_identity: FileIdentity | None = None
    temp_path: Path | None = None
    published = False
    try:
        existing = _probe_leaf_identity(native, target, label)
        if existing is not None and not overwrite:
            raise FileExistsError(183, "already exists", str(target))
        temp_path = target.parent / f".tmp-{os.urandom(16).hex()}{target.suffix}"
        try:
            temp_handle = native.create_file(
                temp_path, write=True, create_new=True, delete_access=True, allow_delete_share=True
            )
        except FileExistsError as exc:
            raise ScopeDeniedError(f"{label}临时文件名冲突", field="out") from exc
        except OSError as exc:
            raise ScopeDeniedError(f"{label}临时文件不可安全创建", field="out") from exc
        temp_identity = _meta(native, temp_handle, directory=False)
        _check_acl(native, temp_handle, require_protected=True, label=label)
        try:
            native.write_handle(temp_handle, data)
            native.flush(temp_handle)
        except OSError as exc:
            raise ScopeDeniedError(f"{label}写入失败", field="out") from exc
        if _meta(native, temp_handle, directory=False) != temp_identity:
            raise ScopeDeniedError(f"{label}临时句柄身份发生变化", field="out")
        chain.revalidate()
        native.close(temp_handle)
        temp_handle = 0
        if validate is not None:
            validate(temp_path)
            if _probe_leaf_identity(native, temp_path, label) != temp_identity:
                raise ScopeDeniedError(f"{label}临时文件校验期间身份发生变化", field="out")
            chain.revalidate()
        if before_commit is not None:
            before_commit()
        current = _probe_leaf_identity(native, target, label)
        if existing is not None and current != existing:
            raise ScopeDeniedError(f"{label}目标在校验期间发生变化", field="out")
        if existing is None and current is not None and not overwrite:
            raise FileExistsError(183, "already exists", str(target))
        chain.revalidate()
        try:
            if overwrite:
                native.move_replace(temp_path, target)
            else:
                native.move_noreplace(temp_path, target)
        except FileExistsError as exc:
            if not _is_already_exists(exc):
                raise ScopeDeniedError(f"{label}发布冲突错误不可识别", field="out") from exc
            raise FileExistsError(183, "already exists", str(target)) from exc
        except OSError as exc:
            raise ScopeDeniedError(f"{label}原子发布失败", field="out") from exc
        published = True
        return target
    finally:
        if not published and temp_path is not None:
            try:
                if temp_handle:
                    if temp_identity is not None:
                        _delete_temp_handle(native, temp_handle, temp_identity)
                else:
                    _delete_temp_path(native, temp_path)
            except Exception as cleanup_exc:
                _LOGGER.warning("windows output temp cleanup refused (%s: %s)", type(cleanup_exc).__name__, cleanup_exc)
        if temp_handle:
            native.close(temp_handle)
        chain.close()


class _PinnedHandles:
    """Hold read-only guard handles until SQLite rollback/close finishes."""

    def __init__(self, native: Any, handles: list[int]) -> None:
        self._native = native
        self._handles = list(handles)
        self._lock = threading.Lock()
        self._released = False

    def release(self) -> None:
        with self._lock:
            if self._released:
                return
            self._released = True
            handles, self._handles = self._handles, []
        error: BaseException | None = None
        for handle in handles:
            try:
                self._native.close(handle)
            except BaseException as exc:
                if error is None:
                    error = exc
        if error is not None:
            raise error


def _open_db_handle(
    native: Any,
    path: Path,
    label: str,
    *,
    create: bool,
    write: bool,
    share_read_only: bool = False,
) -> tuple[int, FileIdentity, bool]:
    if share_read_only and (create or write):
        raise ScopeDeniedError(f"{label} 只读守卫不能创建或写入")
    handle, fresh = 0, False
    try:
        if create:
            try:
                handle, fresh = native.create_file(path, write=True, create_new=True), True
            except FileExistsError as exc:
                if not _is_already_exists(exc):
                    raise ScopeDeniedError(f"{label} 创建竞态错误不可识别") from exc
                handle = native.create_file(path, write=True, create_new=False)
        else:
            handle = native.create_file(
                path,
                write=write,
                create_new=False,
                share_mode=_SHARE_READ if share_read_only else None,
            )
        identity = _meta(native, handle, directory=False)
        _check_acl(native, handle, require_protected=fresh, label=label)
        return handle, identity, fresh
    except BaseException as exc:
        _close_all(native, [handle])
        if isinstance(exc, FileNotFoundError):
            raise NotFoundError(f"{label} 不存在", field="db_name") from exc
        if isinstance(exc, OSError) and not isinstance(exc, ScopeDeniedError):
            raise ScopeDeniedError(f"{label} 不可安全打开或为链接") from exc
        raise


def _check_sidecars(native: Any, project: Path, db_name: str) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        name, path = db_name + suffix, project / (db_name + suffix)
        for attempt in range(6):
            try:
                _probe_file(native, path, name)
                break
            except ScopeDeniedError:
                if attempt == 5:
                    raise
                time.sleep(0.002)


def _reject_existing_sidecars(native: Any, project: Path, db_name: str) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        name, path = db_name + suffix, project / (db_name + suffix)
        if _probe_file(native, path, name, share_read_only=True) is not None:
            raise ScopeDeniedError(
                f"只读连接拒绝存在 SQLite 辅助文件的数据库: {name}",
                field="db_name",
            )


def _revalidate_readonly_layout(
    native: Any,
    raw_root: Path,
    root: Path,
    project: Path,
    db_path: Path,
    db_name: str,
    root_handle: int,
    root_identity: FileIdentity,
    project_handle: int,
    project_identity: FileIdentity,
    db_handle: int,
    db_identity: FileIdentity,
) -> None:
    try:
        probe_root = _open_root_chain(native, raw_root, root, create=False)
    except FileNotFoundError as exc:
        raise ScopeDeniedError("项目根目录路径在 SQLite 打开后不可见", field="path") from exc
    try:
        if _meta(native, probe_root, directory=True) != root_identity:
            raise ScopeDeniedError("原始项目根目录在 SQLite 打开后身份不一致")
        _check_acl(native, probe_root, require_protected=False, label="项目根目录")
    finally:
        native.close(probe_root)
    if _meta(native, root_handle, directory=True) != root_identity:
        raise ScopeDeniedError("项目根目录守卫句柄身份在 SQLite 打开后发生变化")
    _check_acl(native, root_handle, require_protected=False, label="项目根目录")
    probe_project = _open_existing_dir(native, project, label="项目目录")
    try:
        if _meta(native, probe_project, directory=True) != project_identity:
            raise ScopeDeniedError("项目目录在 SQLite 打开后身份不一致")
    finally:
        native.close(probe_project)
    if _meta(native, project_handle, directory=True) != project_identity:
        raise ScopeDeniedError("项目目录守卫句柄身份在 SQLite 打开后发生变化")
    _check_acl(native, project_handle, require_protected=False, label="项目目录")
    if _meta(native, db_handle, directory=False) != db_identity:
        raise ScopeDeniedError("主库守卫句柄身份在 SQLite 打开后发生变化")
    _check_acl(native, db_handle, require_protected=False, label=db_name)
    probed = _probe_file(native, db_path, db_name, share_read_only=True)
    if probed != db_identity:
        raise ScopeDeniedError("SQLite 实际打开后数据库路径身份不一致或被替换")
    _reject_existing_sidecars(native, project, db_name)


def _prepare_readonly(conn: Any) -> None:
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA query_only = ON")
    row = conn.execute("PRAGMA query_only").fetchone()
    if row is None or int(row[0]) != 1:
        raise sqlite3.DatabaseError("read-only connection verification failed")
    conn.execute("BEGIN")
    conn._gaw_readonly_tx = True


def connect_project_db(
    paths: ProjectPaths,
    db_name: str,
    *,
    must_exist: bool,
    read_only: bool,
    configure: Callable[[sqlite3.Connection], Any],
) -> sqlite3.Connection:
    validate_db_name(db_name)
    raw_root, root, project = _layout(paths)
    native, pins, conn = _native(), [], None
    try:
        pins = _pin_existing_layout(native, raw_root, root, project)
        root_handle, project_handle = pins
        root_identity = _meta(native, root_handle, directory=True)
        project_identity = _meta(native, project_handle, directory=True)
        db_path = project / db_name
        db_handle, identity, _ = _open_db_handle(
            native,
            db_path,
            db_name,
            create=not must_exist and not read_only,
            write=not read_only,
            share_read_only=read_only,
        )
        pins.append(db_handle)
        if read_only:
            _reject_existing_sidecars(native, project, db_name)
        else:
            _check_sidecars(native, project, db_name)
        from core.storage.db import _ClosingSqliteConnection, _TransientConnectRetry

        target = db_path.absolute().as_uri() + "?mode=ro&immutable=1" if read_only else str(db_path)
        try:
            conn = sqlite3.connect(
                target,
                timeout=5.0,
                isolation_level=None,
                check_same_thread=False,
                factory=_ClosingSqliteConnection,
                uri=read_only,
            )
        except sqlite3.OperationalError as exc:
            raise ScopeDeniedError("无法打开绑定项目目录的数据库") from exc
        try:
            _prepare_readonly(conn) if read_only else configure(conn)
        except _TransientConnectRetry:
            raise
        except sqlite3.Error as exc:
            raise ScopeDeniedError("SQLite 初始化/WAL 建立失败，已拒绝连接") from exc
        if read_only:
            _revalidate_readonly_layout(
                native,
                raw_root,
                root,
                project,
                db_path,
                db_name,
                root_handle,
                root_identity,
                project_handle,
                project_identity,
                db_handle,
                identity,
            )
            guard = _PinnedHandles(native, pins)
            conn._gaw_release_guard = guard.release
            pins = []
        else:
            _check_sidecars(native, project, db_name)
            if _meta(native, db_handle, directory=False) != identity:
                raise ScopeDeniedError("SQLite 主库句柄身份在打开期间发生变化")
            if _probe_file(native, db_path, db_name) != identity:
                raise ScopeDeniedError("SQLite 实际打开后数据库名与预开身份不一致或被替换")
        return conn
    except BaseException:
        if conn is not None:
            with suppress(sqlite3.Error):
                conn.close()
        raise
    finally:
        _close_all(native, pins)


def verify_project_databases(paths: ProjectPaths) -> None:
    raw_root, root, project = _layout(paths)
    native = _native()
    pins = _pin_existing_layout(native, raw_root, root, project)
    try:
        for name in ("project.db", "checkpoints.db"):
            _probe_file(native, project / name, name, share_read_only=True)
    finally:
        _close_all(native, pins)


def publish_project_staging(paths: ProjectPaths, staging_name: str) -> None:
    if not _STAGING_RE.fullmatch(staging_name):
        raise InvalidInputError("非法暂存数据库文件名", field="db_name")
    raw_root, root, project = _layout(paths)
    native = _native()
    pins = _pin_existing_layout(native, raw_root, root, project)
    try:
        staging, target = project / staging_name, project / "project.db"
        sh, _, _ = _open_db_handle(native, staging, staging_name, create=False, write=True)
        try:
            native.flush(sh)
        except OSError as exc:
            raise ScopeDeniedError("暂存数据库不可安全刷新") from exc
        finally:
            native.close(sh)
        if _probe_file(native, target, "project.db") is not None:
            raise InvalidStateError("项目数据库已存在，拒绝覆盖", field="project_id")
        try:
            native.move_noreplace(staging, target)
        except FileExistsError as exc:
            raise InvalidStateError("项目数据库已存在，拒绝覆盖", field="project_id") from exc
        except OSError as exc:
            raise ScopeDeniedError("项目数据库原子发布失败") from exc
    finally:
        _close_all(native, pins)


def cleanup_project_staging(paths: ProjectPaths, staging_name: str) -> None:
    if not _STAGING_RE.fullmatch(staging_name):
        raise InvalidInputError("非法暂存数据库文件名", field="db_name")
    raw_root, root, project = _layout(paths)
    native = _native()
    try:
        pins = _pin_existing_layout(native, raw_root, root, project)
    except ScopeDeniedError:
        return
    try:
        for suffix in ("", "-wal", "-shm", "-journal"):
            with suppress(OSError):
                native.delete_file(project / (staging_name + suffix))
    finally:
        _close_all(native, pins)
