"""Windows current-user private DACL policy and handle-bound enforcement.

POSIX ``0700``/``0600`` maps on NTFS to a protected non-NULL DACL (inheritance off)
whose allow ACEs reference only the current user, Local System (S-1-5-18) and
Built-in Administrators (S-1-5-32-544), with an allowed owner (implicit WRITE_DAC).
Reparse points/symlinks, non-disk objects and hardlinks are rejected on the opened
handle. Pure policy helpers run on Linux; native entry points fail closed off NT.
"""

from __future__ import annotations

import ctypes
import os
import stat as stat_module
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from core.errors import ScopeDeniedError

SYSTEM_SID = "S-1-5-18"
ADMINISTRATORS_SID = "S-1-5-32-544"

_FILE_ATTRIBUTE_DIRECTORY, _FILE_ATTRIBUTE_REPARSE_POINT = 0x0010, 0x0400
_SE_DACL_PRESENT, _SE_DACL_PROTECTED, _SE_FILE_OBJECT = 0x0004, 0x1000, 1
_OWNER_SECURITY_INFORMATION, _DACL_SECURITY_INFORMATION = 0x00000001, 0x00000004
_PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
_ACL_SIZE_INFORMATION, _TOKEN_USER_CLASS, _TOKEN_QUERY = 2, 1, 0x0008
_SDDL_REVISION, _FILE_TYPE_DISK = 1, 1

_GENERIC_READ, _GENERIC_WRITE = 0x80000000, 0x40000000
_READ_CONTROL, _WRITE_DAC = 0x00020000, 0x00040000
_FILE_SHARE_READ, _FILE_SHARE_WRITE = 0x00000001, 0x00000002
_OPEN_EXISTING, _OPEN_ALWAYS = 3, 4
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value or 0
_NOT_FOUND_WINERRORS = {2, 3}  # ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND
_ERROR_ALREADY_EXISTS = 183


@dataclass(frozen=True)
class AceEntry:
    ace_type: int
    sid: str
    mask: int


@dataclass(frozen=True)
class DaclSnapshot:
    present: bool
    protected: bool
    is_null: bool
    owner_sid: str
    aces: tuple[AceEntry, ...]


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [("nLength", ctypes.c_uint32), ("lpSecurityDescriptor", ctypes.c_void_p), ("bInheritHandle", ctypes.c_int32)]


class _FileTime(ctypes.Structure):
    _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]


class _ByHandleFileInformation(ctypes.Structure):
    _fields_ = [
        ("dwFileAttributes", ctypes.c_uint32), ("ftCreationTime", _FileTime),
        ("ftLastAccessTime", _FileTime), ("ftLastWriteTime", _FileTime), ("dwVolumeSerialNumber", ctypes.c_uint32),
        ("nFileSizeHigh", ctypes.c_uint32), ("nFileSizeLow", ctypes.c_uint32), ("nNumberOfLinks", ctypes.c_uint32),
        ("nFileIndexHigh", ctypes.c_uint32), ("nFileIndexLow", ctypes.c_uint32),
    ]


def _allowed_sids(current_user_sid: str) -> frozenset[str]:
    return frozenset({current_user_sid, SYSTEM_SID, ADMINISTRATORS_SID})


def evaluate_private_acl(snapshot: DaclSnapshot, current_user_sid: str) -> str | None:
    """Return ``None`` when private to the current user, else a Chinese reason."""

    if not current_user_sid or not current_user_sid.startswith("S-"):
        return "当前用户 SID 无效"
    if not snapshot.present:
        return "DACL 不存在"
    if snapshot.is_null:
        return "NULL DACL 对任意主体开放访问"
    if not snapshot.protected:
        return "DACL 未启用防继承保护"
    allowed = _allowed_sids(current_user_sid)
    if snapshot.owner_sid not in allowed:
        return "属主不属于当前用户或可信系统主体（属主隐含 WRITE_DAC）"
    grants_current_user = False
    for ace in snapshot.aces:
        if ace.ace_type != 0 or ace.sid not in allowed:
            return "DACL 包含非允许主体或未知 ACE 类型"
        if ace.sid == current_user_sid and ace.mask:
            grants_current_user = True
    return None if grants_current_user else "DACL 未授予当前用户有效访问权限"


def validate_private_entry(info: Any, *, directory: bool) -> None:
    """Validate reparse/type/hardlink metadata of an opened object."""

    attrs = int(getattr(info, "st_file_attributes", 0) or 0)
    if attrs & _FILE_ATTRIBUTE_REPARSE_POINT or stat_module.S_ISLNK(info.st_mode):
        raise ScopeDeniedError("拒绝符号链接或重解析点")
    if directory:
        if not stat_module.S_ISDIR(info.st_mode):
            raise ScopeDeniedError("目标必须是普通目录")
        return
    if not stat_module.S_ISREG(info.st_mode) or int(info.st_nlink) != 1:
        raise ScopeDeniedError("目标必须是常规文件且无硬链接")


def _require_windows() -> None:
    if os.name != "nt":
        raise ScopeDeniedError("Windows 私有 ACL 能力仅可在 Windows 原生环境使用")


def _apis() -> tuple[Any, Any, Any]:
    _require_windows()
    from ctypes import wintypes as wt

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    P, PP = ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)
    PB, PW, PD = ctypes.POINTER(wt.BOOL), ctypes.POINTER(wt.WORD), ctypes.POINTER(wt.DWORD)
    bindings = [
        (k32, "CreateFileW", [wt.LPCWSTR, wt.DWORD, wt.DWORD, P, wt.DWORD, wt.DWORD, wt.HANDLE], wt.HANDLE),
        (k32, "CreateDirectoryW", [wt.LPCWSTR, P], wt.BOOL),
        (k32, "CloseHandle", [wt.HANDLE], wt.BOOL), (k32, "GetFileType", [wt.HANDLE], wt.DWORD),
        (k32, "GetFileInformationByHandle", [wt.HANDLE, P], wt.BOOL), (k32, "LocalFree", [P], P),
        (k32, "GetCurrentProcess", [], wt.HANDLE),
        (adv, "ConvertStringSecurityDescriptorToSecurityDescriptorW", [wt.LPCWSTR, wt.DWORD, PP, P], wt.BOOL),
        (adv, "ConvertSidToStringSidW", [P, PP], wt.BOOL), (adv, "GetLengthSid", [P], wt.DWORD),
        (adv, "GetSecurityInfo", [wt.HANDLE, wt.DWORD, wt.DWORD, PP, P, PP, P, PP], wt.DWORD),
        (adv, "SetSecurityInfo", [wt.HANDLE, wt.DWORD, wt.DWORD, P, P, P, P], wt.DWORD),
        (adv, "GetSecurityDescriptorControl", [P, PW, PD], wt.BOOL),
        (adv, "GetSecurityDescriptorDacl", [P, PB, PP, PB], wt.BOOL),
        (adv, "GetAclInformation", [P, P, wt.DWORD, wt.DWORD], wt.BOOL), (adv, "GetAce", [P, wt.DWORD, PP], wt.BOOL),
        (adv, "OpenProcessToken", [wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE)], wt.BOOL),
        (adv, "GetTokenInformation", [wt.HANDLE, wt.DWORD, P, wt.DWORD, PD], wt.BOOL),
    ]
    for lib, name, argtypes, restype in bindings:
        fn = getattr(lib, name)
        fn.argtypes = argtypes
        fn.restype = restype
    return k32, adv, wt


def _sid_to_string(k32: Any, adv: Any, sid_addr: int) -> str:
    out = ctypes.c_void_p()
    if not adv.ConvertSidToStringSidW(ctypes.c_void_p(sid_addr), ctypes.byref(out)) or not out.value:
        raise OSError(ctypes.get_last_error(), "ConvertSidToStringSidW failed")
    try:
        return str(ctypes.wstring_at(out.value))
    finally:
        k32.LocalFree(out)


def _current_user_sid(k32: Any, adv: Any, wt: Any) -> str:
    token = wt.HANDLE()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)):
        raise OSError(ctypes.get_last_error(), "OpenProcessToken failed")
    try:
        needed = wt.DWORD(0)
        adv.GetTokenInformation(token, _TOKEN_USER_CLASS, None, 0, ctypes.byref(needed))
        if not needed.value:
            raise OSError(ctypes.get_last_error(), "GetTokenInformation size query failed")
        buf = ctypes.create_string_buffer(needed.value)
        if not adv.GetTokenInformation(token, _TOKEN_USER_CLASS, buf, needed.value, ctypes.byref(needed)):
            raise OSError(ctypes.get_last_error(), "GetTokenInformation failed")
        sid_addr = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
        if not sid_addr:
            raise ScopeDeniedError("当前进程令牌缺少用户 SID")
        return _sid_to_string(k32, adv, sid_addr)
    finally:
        k32.CloseHandle(token)


def _build_private_sd(k32: Any, adv: Any, user_sid: str) -> int:
    if not user_sid.startswith("S-") or any(ch not in "0123456789S-" for ch in user_sid):
        raise ScopeDeniedError("当前用户 SID 格式不合法")
    sddl = f"D:P(A;;FA;;;{user_sid})(A;;FA;;;SY)(A;;FA;;;BA)"
    sd = ctypes.c_void_p()
    if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, _SDDL_REVISION, ctypes.byref(sd), None) or not sd.value:
        raise OSError(ctypes.get_last_error(), "SDDL conversion failed")
    return int(sd.value)


def _apply_private_acl(k32: Any, adv: Any, wt: Any, handle: int, user_sid: str) -> None:
    sd_addr = _build_private_sd(k32, adv, user_sid)
    try:
        present, defaulted, dacl = wt.BOOL(False), wt.BOOL(False), ctypes.c_void_p()
        if not adv.GetSecurityDescriptorDacl(ctypes.c_void_p(sd_addr), ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)) or not dacl.value:
            raise OSError(ctypes.get_last_error(), "GetSecurityDescriptorDacl failed")
        rc = adv.SetSecurityInfo(handle, _SE_FILE_OBJECT, _DACL_SECURITY_INFORMATION | _PROTECTED_DACL_SECURITY_INFORMATION, None, None, dacl, None)
        if rc != 0:
            raise OSError(int(rc), "SetSecurityInfo DACL failed")
    finally:
        k32.LocalFree(ctypes.c_void_p(sd_addr))


def _snapshot_from_handle(k32: Any, adv: Any, handle: int) -> DaclSnapshot:
    owner, dacl, sd = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    rc = adv.GetSecurityInfo(handle, _SE_FILE_OBJECT, _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION, ctypes.byref(owner), None, ctypes.byref(dacl), None, ctypes.byref(sd))
    if rc != 0 or not sd.value:
        raise OSError(int(rc), "GetSecurityInfo failed")
    try:
        control, revision = ctypes.c_uint16(0), ctypes.c_uint32(0)
        if not adv.GetSecurityDescriptorControl(sd, ctypes.byref(control), ctypes.byref(revision)):
            raise OSError(ctypes.get_last_error(), "GetSecurityDescriptorControl failed")
        owner_sid = _sid_to_string(k32, adv, owner.value) if owner.value else ""
        aces: list[AceEntry] = []
        if dacl.value is not None:
            acl_info = ctypes.create_string_buffer(12)
            if not adv.GetAclInformation(dacl, acl_info, 12, _ACL_SIZE_INFORMATION):
                raise OSError(ctypes.get_last_error(), "GetAclInformation failed")
            ace_count = int(ctypes.c_uint32.from_buffer(acl_info, 0).value)
            if ace_count > 4096:
                raise ScopeDeniedError("DACL ACE 数量异常，拒绝解析")
            for index in range(ace_count):
                ace_ptr = ctypes.c_void_p()
                if not adv.GetAce(dacl, index, ctypes.byref(ace_ptr)) or not ace_ptr.value:
                    raise OSError(ctypes.get_last_error(), "GetAce failed")
                base = int(ace_ptr.value)
                ace_type, ace_size, mask = int(ctypes.c_ubyte.from_address(base).value), int(ctypes.c_uint16.from_address(base + 2).value), int(ctypes.c_uint32.from_address(base + 4).value)
                if ace_type != 0 or ace_size < 16:
                    aces.append(AceEntry(ace_type, "", mask))
                    continue
                sid_addr = base + 8
                sid_len = int(adv.GetLengthSid(ctypes.c_void_p(sid_addr)))
                if sid_len < 8 or sid_len > ace_size - 8:
                    raise ScopeDeniedError("DACL ACE SID 长度越界")
                aces.append(AceEntry(ace_type, _sid_to_string(k32, adv, sid_addr), mask))
        return DaclSnapshot(bool(control.value & _SE_DACL_PRESENT), bool(control.value & _SE_DACL_PROTECTED), dacl.value is None, owner_sid, tuple(aces))
    finally:
        k32.LocalFree(sd)


def _verify_handle(k32: Any, handle: int, *, directory: bool) -> None:
    if k32.GetFileType(handle) != _FILE_TYPE_DISK:
        raise ScopeDeniedError("目标不是磁盘文件或目录（拒绝设备/管道）")
    info = _ByHandleFileInformation()
    if not k32.GetFileInformationByHandle(handle, ctypes.byref(info)):
        raise OSError(ctypes.get_last_error(), "GetFileInformationByHandle failed")
    is_dir = bool(info.dwFileAttributes & _FILE_ATTRIBUTE_DIRECTORY)
    view = SimpleNamespace(st_mode=(stat_module.S_IFDIR if is_dir else stat_module.S_IFREG) | 0o666,
                           st_nlink=int(info.nNumberOfLinks), st_file_attributes=int(info.dwFileAttributes))
    validate_private_entry(view, directory=directory)


def _open_handle(path: Path, *, access: int, disposition: int, directory: bool, sa: _SecurityAttributes | None) -> int:
    k32, _, _ = _apis()
    flags = _FILE_FLAG_OPEN_REPARSE_POINT | (_FILE_FLAG_BACKUP_SEMANTICS if directory else 0)
    sa_ptr = ctypes.cast(ctypes.byref(sa), ctypes.c_void_p) if sa is not None else None
    handle = k32.CreateFileW(str(path), access, _FILE_SHARE_READ | _FILE_SHARE_WRITE, sa_ptr, disposition, flags, None)
    handle_int = int(handle) if handle is not None else 0
    if handle_int in (0, _INVALID_HANDLE_VALUE):
        err = int(ctypes.get_last_error())
        if err in _NOT_FOUND_WINERRORS:
            raise FileNotFoundError(err, os.strerror(err), str(path))
        raise ScopeDeniedError(f"目标不可安全打开或包含重解析点 (winerror={err})")
    return handle_int


def _enforce_handle(k32: Any, adv: Any, wt: Any, handle: int, user_sid: str, *, directory: bool) -> None:
    _verify_handle(k32, handle, directory=directory)
    _apply_private_acl(k32, adv, wt, handle, user_sid)
    reason = evaluate_private_acl(_snapshot_from_handle(k32, adv, handle), user_sid)
    if reason is not None:
        raise ScopeDeniedError(f"私有 ACL 校验未通过: {reason}")


def _create_private_directory(k32: Any, path: Path, sa: _SecurityAttributes) -> None:
    if k32.CreateDirectoryW(str(path), ctypes.cast(ctypes.byref(sa), ctypes.c_void_p)):
        return
    err = int(ctypes.get_last_error())
    if err == _ERROR_ALREADY_EXISTS:
        return  # Concurrent creator won the race; reopen with OPEN_EXISTING and verify below.
    if err in _NOT_FOUND_WINERRORS:
        raise ScopeDeniedError(f"私有目录父路径不存在 (winerror={err})")
    raise ScopeDeniedError(f"创建私有目录失败 (winerror={err})")


def ensure_private_directory(directory: Path) -> None:
    """Create missing private directories with CreateDirectoryW + private SD, reopen and verify."""

    k32, adv, wt = _apis()
    user_sid = _current_user_sid(k32, adv, wt)
    missing: list[Path] = []
    cur = directory
    while not os.path.lexists(str(cur)):
        missing.append(cur)
        if str(cur.parent) == str(cur):
            break
        cur = cur.parent
    targets = [(item, True) for item in reversed(missing)] or [(directory, False)]
    for target, create in targets:
        sd_addr = _build_private_sd(k32, adv, user_sid) if create else 0
        sa = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), sd_addr, 0) if create else None
        handle: int | None = None
        try:
            if sa is not None:
                _create_private_directory(k32, target, sa)
            handle = _open_handle(
                target, access=_READ_CONTROL | _WRITE_DAC, disposition=_OPEN_EXISTING, directory=True, sa=None
            )
            _enforce_handle(k32, adv, wt, handle, user_sid, directory=True)
        except ScopeDeniedError:
            raise
        except OSError as exc:
            raise ScopeDeniedError("私有目录 ACL 创建或校验失败") from exc
        finally:
            if handle is not None:
                k32.CloseHandle(handle)
            if sd_addr:
                k32.LocalFree(ctypes.c_void_p(sd_addr))


def read_private_file(path: Path, *, max_bytes: int = 4 * 1024 * 1024) -> bytes:
    """Read a regular, non-reparse, non-hardlinked file only when its handle DACL is private."""

    k32, adv, wt = _apis()
    if max_bytes <= 0:
        raise ScopeDeniedError("读取上限必须为正整数")
    handle = _open_handle(path, access=_GENERIC_READ | _READ_CONTROL, disposition=_OPEN_EXISTING, directory=False, sa=None)
    fd: int | None = None
    open_handle: int | None = handle
    try:
        _verify_handle(k32, handle, directory=False)
        reason = evaluate_private_acl(_snapshot_from_handle(k32, adv, handle), _current_user_sid(k32, adv, wt))
        if reason is not None:
            raise ScopeDeniedError(f"私有 ACL 校验未通过: {reason}")
        import msvcrt

        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        open_handle = None
        chunks, total = [], 0
        while True:
            chunk = os.read(fd, min(1024 * 1024, max_bytes + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > max_bytes:
                raise ScopeDeniedError("私有文件超过大小上限")
        return b"".join(chunks)
    except ScopeDeniedError:
        raise
    except OSError as exc:
        raise ScopeDeniedError("私有文件读取或 ACL 校验失败") from exc
    finally:
        if fd is not None:
            os.close(fd)
        if open_handle is not None:
            k32.CloseHandle(open_handle)


def write_private_file(path: Path, data: bytes) -> None:
    """Write after enforcing/verifying private DACL on the open handle (before truncate).

    The caller must make ``path.parent`` private via :func:`ensure_private_directory` first.
    """

    k32, adv, wt = _apis()
    user_sid = _current_user_sid(k32, adv, wt)
    sd_addr = _build_private_sd(k32, adv, user_sid)
    sa = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), sd_addr, 0)
    fd: int | None = None
    open_handle: int | None = None
    try:
        open_handle = _open_handle(path, access=_GENERIC_WRITE | _READ_CONTROL | _WRITE_DAC, disposition=_OPEN_ALWAYS, directory=False, sa=sa)
        _enforce_handle(k32, adv, wt, open_handle, user_sid, directory=False)
        import msvcrt

        fd = msvcrt.open_osfhandle(open_handle, os.O_WRONLY | getattr(os, "O_BINARY", 0))
        open_handle = None
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        view, written = memoryview(data), 0
        while written < len(view):
            chunk_len = os.write(fd, view[written:])
            if chunk_len <= 0:
                raise OSError("short write to private file")
            written += chunk_len
        os.fsync(fd)
    except ScopeDeniedError:
        raise
    except OSError as exc:
        raise ScopeDeniedError("会话文件写入或私有 ACL 设置失败") from exc
    finally:
        if fd is not None:
            os.close(fd)
        if open_handle is not None:
            k32.CloseHandle(open_handle)
        k32.LocalFree(ctypes.c_void_p(sd_addr))
