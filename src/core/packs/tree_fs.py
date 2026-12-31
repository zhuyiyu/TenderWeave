"""Handle-relative, no-follow read-only directory tree port for Pack/Skill loading.

POSIX uses ``dir_fd`` + ``O_NOFOLLOW`` + ``fstat``; native Windows opens each single
component relative to the parent ``HANDLE`` via ``NtOpenFile`` with
``FILE_OPEN_REPARSE_POINT`` and verifies disk type, reparse attribute and link count
on the opened handle. Directory enumeration is bound to the directory handle via
``NtQueryDirectoryFile`` and uses ``FileDirectoryInformation`` (class 1, where
``FileName`` starts at offset 64), never ``FileBothDirectoryInformation`` (class 3,
where ``EaSize``/``ShortName`` push ``FileName`` to offset 94). Other platforms fail
closed with ``ScopeDeniedError``.

Security boundary: ``open_tree_root`` applies no-follow only to the final configured
root component (its ancestors are trusted); every untrusted child component is then
opened relative to its already-open parent handle.
"""

from __future__ import annotations

import ctypes
import errno
import ntpath
import os
import stat as stat_module
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from core.errors import ScopeDeniedError

# NtOpenFile with FILE_SYNCHRONOUS_IO_NONALERT/ALERT requires explicit SYNCHRONIZE in
# DesiredAccess (Microsoft NtOpenFile -> NtCreateFile docs); GENERIC_READ alone fails
# with STATUS_INVALID_PARAMETER before generic access mapping.
_GENERIC_READ, _SYNCHRONIZE = 0x80000000, 0x00100000
_FILE_SHARE_READ, _FILE_SHARE_WRITE = 0x00000001, 0x00000002
_OPEN_EXISTING, _FILE_FLAG_BACKUP_SEMANTICS = 3, 0x02000000
_FILE_OPEN_REPARSE_POINT, _FILE_SYNCHRONOUS_IO_NONALERT = 0x00200000, 0x00000020
_FILE_DIRECTORY_FILE, _FILE_NON_DIRECTORY_FILE, _OBJ_CASE_INSENSITIVE = 0x00000001, 0x00000040, 0x00000040
_FILE_TYPE_DISK, _FILE_ATTRIBUTE_DIRECTORY, _FILE_ATTRIBUTE_REPARSE_POINT = 1, 0x0010, 0x0400
# FILE_DIRECTORY_INFORMATION layout (class 1): NextEntryOffset@0, FileAttributes@56,
# FileNameLength@60, FileName@64 (UTF-16LE). FileBothDirectoryInformation (class 3)
# inserts EaSize/ShortNameLength/ShortName before FileName (offset 94); keep these
# offsets paired strictly with class 1.
_FILE_DIRECTORY_INFORMATION = 1
_DIR_ATTR_OFFSET = 56
_DIR_NAME_LEN_OFFSET = 60
_DIR_NAME_OFFSET = 64
_ENUM_BUFFER_BYTES = 64 * 1024
_READ_CHUNK = 1024 * 1024
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value or 0
_STATUS_NO_MORE_FILES, _STATUS_NOT_A_DIRECTORY, _STATUS_FILE_IS_A_DIRECTORY = 0x80000006, 0xC0000103, 0xC00000BA
_STATUS_NAME_NOT_FOUND = {0xC0000034, 0xC000003A}
_STATUS_ACCESS_DENIED = 0xC0000022
_RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL", *{f"COM{i}" for i in range(1, 10)}, *{f"LPT{i}" for i in range(1, 10)}}
_EMLINK = getattr(errno, "EMLINK", errno.EINVAL)


class TreeLinkError(OSError):
    """Unsafe component name or symlink/reparse attribute."""


class TreeHardlinkError(OSError):
    """Disallowed hardlink count."""


class TreeFileTypeError(OSError):
    """Not a regular file (or non-disk device/pipe)."""


_OPEN_STATUS_ERRORS = (
    (_STATUS_NAME_NOT_FOUND, FileNotFoundError, errno.ENOENT),
    ({_STATUS_NOT_A_DIRECTORY}, NotADirectoryError, errno.ENOTDIR),
    ({_STATUS_FILE_IS_A_DIRECTORY}, TreeFileTypeError, errno.EISDIR),
    ({_STATUS_ACCESS_DENIED}, PermissionError, errno.EACCES),
)


@dataclass(frozen=True)
class TreeEntry:
    name: str
    is_link: bool


def validate_tree_component(name: str, *, windows: bool) -> str:
    """Validate that ``name`` is one unambiguous, non-traversing component."""
    if not isinstance(name, str) or not name or name in {".", ".."} or any(ch in name for ch in ("/", "\\", "\x00")):
        raise TreeLinkError(errno.ELOOP, "非法或不安全的路径组件")
    if any(ord(c) < 32 for c in name) or (
        windows and (":" in name or name != name.rstrip(" .") or name.split(".")[0].upper() in _RESERVED_NAMES)
    ):
        raise TreeLinkError(errno.ELOOP, f"不安全或含特殊字符的路径组件: {name!r}")
    return name


def relative_file_parts(relative: str) -> list[str]:
    """Return safe POSIX-style relative components for an in-pack file."""
    if not relative or relative.startswith("/") or "\\" in relative or "\x00" in relative:
        raise TreeLinkError(errno.ELOOP, "非法相对文件路径")
    pure = PurePosixPath(relative)
    if pure.is_absolute() or not pure.parts or ".." in pure.parts:
        raise TreeLinkError(errno.ELOOP, "相对文件路径越界")
    return list(pure.parts)


def to_win32_extended_path(raw_path: str) -> str:
    normalized = raw_path.replace("/", "\\")
    if normalized.startswith("\\\\?\\"):
        return normalized
    if normalized.startswith("\\\\"):
        return "\\\\?\\UNC\\" + normalized[2:]
    return "\\\\?\\" + normalized


@contextmanager
def walk_dirs(start: TreeDir, parts: Sequence[str]) -> Iterator[TreeDir]:
    """Open child directories relative to ``start`` without closing ``start``.

    If ``parts`` is empty the yielded directory is borrowed from the caller; otherwise
    the yielded final directory is owned by this context and closed in ``finally``
    together with any intermediate directories opened here.
    """
    current, owned = start, False
    try:
        for part in parts:
            nxt = current.open_dir(part)
            if owned:
                current.close()
            current, owned = nxt, True
        yield current
    finally:
        if owned:
            current.close()


def read_relative_bytes(root: TreeDir, parts: Sequence[str], *, allow_hardlinks: bool) -> bytes:
    if not parts:
        raise TreeFileTypeError(errno.EINVAL, "相对文件路径为空")
    with walk_dirs(root, parts[:-1]) as parent:
        return parent.read_file(parts[-1], allow_hardlinks=allow_hardlinks)


class TreeDir:
    """An open verified directory anchor that exclusively owns its handle.

    Owners close it exactly once (for example via ``closing(tree_dir)``): POSIX closes
    the ``dir_fd`` and Windows closes the native ``HANDLE`` through ``_WinNative``.
    Child handles are opened relative to this anchor and owned separately. Reads and
    enumeration fail closed on malformed records, reparse points, hardlinks, wrong file
    types or permission errors instead of returning partial results.
    """

    def __init__(self, handle: int, native: _WinNative | None = None) -> None:
        self._handle, self._native, self._closed = handle, native, False

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            if self._native is None:
                os.close(self._handle)
            else:
                self._native.close_handle(self._handle)

    def open_dir(self, name: str) -> TreeDir:
        if self._native is not None:
            return TreeDir(self._native.open_child(self._handle, name, directory=True), self._native)
        validate_tree_component(name, windows=False)
        return TreeDir(os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self._handle))

    def read_file(self, name: str, *, allow_hardlinks: bool) -> bytes:
        if self._native is not None:
            return self._native.read_child_file(self._handle, name, allow_hardlinks=allow_hardlinks)
        validate_tree_component(name, windows=False)
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0), dir_fd=self._handle)
        try:
            info = os.fstat(fd)
            if not stat_module.S_ISREG(info.st_mode):
                raise TreeFileTypeError(errno.EINVAL, "目标必须是常规文件")
            if info.st_nlink < 1 or (info.st_nlink > 1 and not allow_hardlinks):
                raise TreeHardlinkError(_EMLINK, "目标存在不允许的硬链接")
            return b"".join(iter(lambda: os.read(fd, _READ_CHUNK), b""))
        finally:
            os.close(fd)

    def iter_entries(self) -> list[TreeEntry]:
        if self._native is not None:
            return self._native.list_dir_entries(self._handle)
        with os.scandir(self._handle) as entries:
            return [TreeEntry(entry.name, entry.is_symlink()) for entry in entries]


class _UnicodeString(ctypes.Structure):
    _fields_ = [("Length", ctypes.c_uint16), ("MaximumLength", ctypes.c_uint16), ("Buffer", ctypes.c_void_p)]


class _ObjectAttributes(ctypes.Structure):
    _fields_ = [
        ("Length", ctypes.c_uint32),
        ("RootDirectory", ctypes.c_void_p),
        ("ObjectName", ctypes.POINTER(_UnicodeString)),
        ("Attributes", ctypes.c_uint32),
        ("SecurityDescriptor", ctypes.c_void_p),
        ("SecurityQualityOfService", ctypes.c_void_p),
    ]


class _IoStatusUnion(ctypes.Union):
    _fields_ = [("Status", ctypes.c_int32), ("Pointer", ctypes.c_void_p)]


class _IoStatusBlock(ctypes.Structure):
    _fields_ = [("u", _IoStatusUnion), ("Information", ctypes.c_size_t)]


_BHFI_NAMES = "dwFileAttributes ftCreationLo ftCreationHi ftAccessLo ftAccessHi ftWriteLo ftWriteHi dwVolumeSerialNumber nFileSizeHigh nFileSizeLow nNumberOfLinks nFileIndexHigh nFileIndexLow".split()  # noqa: SIM905


class _ByHandleFileInformation(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint32) for name in _BHFI_NAMES]


class _WinNative:
    """Explicitly typed Win32/NT syscall surface."""

    def __init__(self, k32: Any, nt: Any, msvcrt_mod: Any) -> None:
        self.k32, self.nt, self.msvcrt = k32, nt, msvcrt_mod

    @classmethod
    def load(cls) -> _WinNative:
        if _os_name() != "nt":
            raise ScopeDeniedError("Windows 原生句柄树只能在 Windows 原生环境加载")
        from ctypes import wintypes as wt

        k32, nt = ctypes.WinDLL("kernel32", use_last_error=True), ctypes.WinDLL("ntdll", use_last_error=True)
        import msvcrt

        P, H, D, B, U = ctypes.c_void_p, wt.HANDLE, wt.DWORD, wt.BOOL, wt.ULONG
        ST, U8, S, PP = ctypes.c_int32, ctypes.c_ubyte, wt.LPCWSTR, ctypes.POINTER
        bindings = [
            (k32, "CreateFileW", [S, D, D, P, D, D, H], H),
            (k32, "CloseHandle", [H], B),
            (k32, "GetFileType", [H], D),
            (k32, "GetFileInformationByHandle", [H, P], B),
            (nt, "NtOpenFile", [PP(H), D, PP(_ObjectAttributes), PP(_IoStatusBlock), U, U], ST),
            (nt, "NtQueryDirectoryFile", [H, H, P, P, PP(_IoStatusBlock), P, U, U, U8, P, U8], ST),
            (nt, "RtlNtStatusToDosError", [ST], U),
        ]
        for lib, name, argtypes, restype in bindings:
            fn = getattr(lib, name)
            fn.argtypes, fn.restype = argtypes, restype
        return cls(k32, nt, msvcrt)

    def close_handle(self, handle: int) -> None:
        if handle:
            self.k32.CloseHandle(handle)

    def _dos_error(self, status_u32: int) -> int:
        rc = self.nt.RtlNtStatusToDosError(ctypes.c_int32(status_u32).value)
        return int(getattr(rc, "value", rc))

    def _verify_and_own(self, handle: int, *, directory: bool, allow_hardlinks: bool) -> int:
        if not handle:
            raise OSError(errno.EIO, "原生打开返回空句柄")
        try:
            ft_raw = self.k32.GetFileType(handle)
            if int(getattr(ft_raw, "value", ft_raw)) != _FILE_TYPE_DISK:
                raise TreeFileTypeError(errno.EINVAL, "目标不是磁盘文件或目录（拒绝设备/管道）")
            info = _ByHandleFileInformation()
            if not self.k32.GetFileInformationByHandle(handle, ctypes.byref(info)):
                raise OSError(errno.EIO, "GetFileInformationByHandle 失败")
            attrs = int(info.dwFileAttributes)
            if attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
                raise TreeLinkError(errno.ELOOP, "拒绝符号链接或重解析点")
            is_dir = bool(attrs & _FILE_ATTRIBUTE_DIRECTORY)
            if directory and not is_dir:
                raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR))
            if not directory and is_dir:
                raise TreeFileTypeError(errno.EISDIR, "目标不是常规文件")
            nlink = int(info.nNumberOfLinks)
            if not directory and (nlink < 1 or (nlink > 1 and not allow_hardlinks)):
                raise TreeHardlinkError(_EMLINK, "目标存在不允许的硬链接")
        except BaseException:
            self.close_handle(handle)
            raise
        return handle

    def open_root(self, path_str: str) -> int:
        target = to_win32_extended_path(ntpath.abspath(path_str))
        share = _FILE_SHARE_READ | _FILE_SHARE_WRITE
        flags = _FILE_OPEN_REPARSE_POINT | _FILE_FLAG_BACKUP_SEMANTICS
        raw = self.k32.CreateFileW(target, _GENERIC_READ, share, None, _OPEN_EXISTING, flags, None)
        handle = int(getattr(raw, "value", raw) or 0)
        if handle in (0, _INVALID_HANDLE_VALUE):
            err = int(ctypes.get_last_error())
            if err in (2, 3):
                raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), path_str)
            raise TreeLinkError(errno.ELOOP, f"目录不可安全打开或包含重解析点 (winerror={err})")
        return self._verify_and_own(handle, directory=True, allow_hardlinks=True)

    def open_child(self, parent: int, name: str, *, directory: bool, allow_hardlinks: bool = True) -> int:
        validate_tree_component(name, windows=True)
        encoded = name.encode("utf-16-le")
        buf = ctypes.create_string_buffer(encoded, len(encoded))
        us = _UnicodeString(len(encoded), len(encoded), ctypes.cast(buf, ctypes.c_void_p))
        ptr_us = ctypes.pointer(us)
        oa = _ObjectAttributes(ctypes.sizeof(_ObjectAttributes), parent, ptr_us, _OBJ_CASE_INSENSITIVE, None, None)
        kind_flag = _FILE_DIRECTORY_FILE if directory else _FILE_NON_DIRECTORY_FILE
        options = _FILE_OPEN_REPARSE_POINT | _FILE_SYNCHRONOUS_IO_NONALERT | kind_flag
        h_out, iosb = ctypes.c_void_p(), _IoStatusBlock()
        br = ctypes.byref
        nt_open = self.nt.NtOpenFile
        access = _GENERIC_READ | _SYNCHRONIZE
        st_raw = nt_open(br(h_out), access, br(oa), br(iosb), _FILE_SHARE_READ | _FILE_SHARE_WRITE, options)
        st = int(getattr(st_raw, "value", st_raw)) & 0xFFFFFFFF
        if st != 0:
            for codes, exc_type, err_no in _OPEN_STATUS_ERRORS:
                if st in codes:
                    raise exc_type(err_no, os.strerror(err_no), name)
            winerr = self._dos_error(st)
            raise OSError(winerr or errno.EIO, f"NtOpenFile 失败 status=0x{st:08x}", name)
        return self._verify_and_own(int(h_out.value or 0), directory=directory, allow_hardlinks=allow_hardlinks)

    def read_child_file(self, parent: int, name: str, *, allow_hardlinks: bool) -> bytes:
        """Read a regular child file, transferring HANDLE ownership to the CRT fd."""
        handle = self.open_child(parent, name, directory=False, allow_hardlinks=allow_hardlinks)
        raw_handle, fd = handle, None
        try:
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0)
            fd = int(self.msvcrt.open_osfhandle(handle, flags))
            raw_handle = None  # CRT fd now owns the Win32 HANDLE; never close it twice
            return b"".join(iter(lambda: os.read(fd, _READ_CHUNK), b""))
        finally:
            if fd is not None:
                os.close(fd)
            if raw_handle is not None:
                self.close_handle(raw_handle)

    def list_dir_entries(self, handle: int) -> list[TreeEntry]:
        """Enumerate a directory handle fail-closed using FileDirectoryInformation (1)."""
        buf = ctypes.create_string_buffer(_ENUM_BUFFER_BYTES)
        buf_addr, entries, restart, br = ctypes.addressof(buf), [], 1, ctypes.byref
        query = self.nt.NtQueryDirectoryFile
        while True:
            iosb = _IoStatusBlock()
            st_raw = query(
                handle,
                None,
                None,
                None,
                br(iosb),
                buf,
                _ENUM_BUFFER_BYTES,
                _FILE_DIRECTORY_INFORMATION,
                0,
                None,
                restart,
            )
            restart = 0  # later pages continue from the handle-bound enumeration cursor
            st = int(getattr(st_raw, "value", st_raw)) & 0xFFFFFFFF
            if st == _STATUS_NO_MORE_FILES:
                break
            if st != 0:
                raise OSError(self._dos_error(st) or errno.EIO, f"目录枚举失败 status=0x{st:08x}")
            limit = int(iosb.Information)
            if limit <= 0 or limit > _ENUM_BUFFER_BYTES:
                raise OSError(errno.EIO, "目录枚举返回长度异常")
            offset = 0
            while offset < limit:
                remaining = limit - offset
                if remaining < _DIR_NAME_OFFSET:
                    raise OSError(errno.EIO, "目录枚举记录越界")
                base = buf_addr + offset
                next_off = int(ctypes.c_uint32.from_address(base).value)
                attrs = int(ctypes.c_uint32.from_address(base + _DIR_ATTR_OFFSET).value)
                name_len = int(ctypes.c_uint32.from_address(base + _DIR_NAME_LEN_OFFSET).value)
                if next_off:
                    if next_off < _DIR_NAME_OFFSET or next_off > remaining:
                        raise OSError(errno.EIO, "目录枚举记录越界")
                    span = next_off
                else:
                    span = remaining
                if name_len % 2 or _DIR_NAME_OFFSET + name_len > span:
                    raise OSError(errno.EIO, "目录枚举记录越界")
                name = ctypes.string_at(base + _DIR_NAME_OFFSET, name_len).decode("utf-16-le", errors="surrogatepass")
                if name not in {".", ".."}:
                    entries.append(TreeEntry(name, bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)))
                if not next_off:
                    break
                offset += next_off
        return entries


_WIN_NATIVE: _WinNative | None = None


def _os_name() -> str:
    return os.name


def _posix_tree_supported() -> bool:
    return (
        _os_name() == "posix"
        and os.open in os.supports_dir_fd
        and hasattr(os, "O_DIRECTORY")
        and hasattr(os, "O_NOFOLLOW")
    )


def open_tree_root(path: Path) -> TreeDir:
    """Open the configured root directory without following a symlink/reparse point.

    Boundary: only the final configured ``path`` component is opened with no-follow;
    ancestor components of that root path are trusted. All untrusted descendants must
    be reached through handle-relative ``TreeDir`` operations.
    """
    if _os_name() == "nt":
        global _WIN_NATIVE
        if _WIN_NATIVE is None:
            _WIN_NATIVE = _WinNative.load()
        return TreeDir(_WIN_NATIVE.open_root(str(path)), _WIN_NATIVE)
    if _posix_tree_supported():
        return TreeDir(os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW))
    raise ScopeDeniedError("当前平台缺少句柄级 no-follow 目录读取能力，拒绝加载 Pack/Skill")
