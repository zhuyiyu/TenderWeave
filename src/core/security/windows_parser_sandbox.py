"""Native Windows sandbox for untrusted document parsing.

Zero-capability AppContainer (network/filesystem isolation, low integrity) + Job Object limits
(memory/CPU/process quota, child-process restriction, kill-on-close) + read/execute runtime ACEs and
per-run scratch cleanup; any native failure fails closed with PARSER_UNAVAILABLE.
"""

from __future__ import annotations

import ctypes
import os
import stat
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from typing import Any

_MAX_PROCESS_MEMORY = _MAX_JOB_MEMORY = 2 * 1024 * 1024 * 1024
_MAX_OUTPUT_BYTES, _MAX_CPU_SECONDS, _MAX_PARSE_TIMEOUT = 128 * 1024 * 1024, 120, 120.0
_CPU_TICKS = _MAX_CPU_SECONDS * 10_000_000
_APPCONTAINER_NAME = "GeneralAgentWorkflow.DocumentParser"
_PROFILE_RIGHTS = 0x001200A9  # FILE_GENERIC_READ | FILE_GENERIC_EXECUTE
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_INVALID_HANDLE = ctypes.c_void_p(-1).value or 0
_JOB_LIMIT_FLAGS = 0x2 | 0x4 | 0x8 | 0x100 | 0x200 | 0x400 | 0x2000
_MAX_TOKEN_INFO_BYTES = 4096
_ERROR_INSUFFICIENT_BUFFER = 122
_MAX_RUNTIME_TARGETS = 8192


class WindowsParserSandboxError(RuntimeError):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code, self.detail = code, detail


def _os_name() -> str:
    return os.name


def is_windows() -> bool:
    return _os_name() == "nt"


def _struct(name: str, *fields: tuple[str, object]) -> type[ctypes.Structure]:
    return type(name, (ctypes.Structure,), {"_fields_": list(fields)})


_StartupInfo = _struct("_StartupInfo", ("cb", ctypes.c_uint32), ("lpReserved", ctypes.c_void_p), ("lpDesktop", ctypes.c_void_p), ("lpTitle", ctypes.c_void_p), ("dwX", ctypes.c_uint32), ("dwY", ctypes.c_uint32), ("dwXSize", ctypes.c_uint32), ("dwYSize", ctypes.c_uint32), ("dwXCountChars", ctypes.c_uint32), ("dwYCountChars", ctypes.c_uint32), ("dwFillAttribute", ctypes.c_uint32), ("dwFlags", ctypes.c_uint32), ("wShowWindow", ctypes.c_uint16), ("cbReserved2", ctypes.c_uint16), ("lpReserved2", ctypes.c_void_p), ("hStdInput", ctypes.c_void_p), ("hStdOutput", ctypes.c_void_p), ("hStdError", ctypes.c_void_p))
_StartupInfoEx = _struct("_StartupInfoEx", ("StartupInfo", _StartupInfo), ("lpAttributeList", ctypes.c_void_p))
_ProcessInformation = _struct("_ProcessInformation", ("hProcess", ctypes.c_void_p), ("hThread", ctypes.c_void_p), ("dwProcessId", ctypes.c_uint32), ("dwThreadId", ctypes.c_uint32))
_SecurityCapabilities = _struct("_SecurityCapabilities", ("AppContainerSid", ctypes.c_void_p), ("Capabilities", ctypes.c_void_p), ("CapabilityCount", ctypes.c_uint32), ("Reserved", ctypes.c_uint32))
_JobBasicLimitInformation = _struct("_JobBasicLimitInformation", ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64), ("LimitFlags", ctypes.c_uint32), ("MinimumWorkingSetSize", ctypes.c_size_t), ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", ctypes.c_uint32), ("Affinity", ctypes.c_size_t), ("PriorityClass", ctypes.c_uint32), ("SchedulingClass", ctypes.c_uint32))
_IoCounters = _struct("_IoCounters", ("Values", ctypes.c_uint64 * 6))
_JobExtendedLimitInformation = _struct("_JobExtendedLimitInformation", ("BasicLimitInformation", _JobBasicLimitInformation), ("IoInfo", _IoCounters), ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t))
_TrusteeW = _struct("_TrusteeW", ("pMultipleTrustee", ctypes.c_void_p), ("MultipleTrusteeOperation", ctypes.c_int), ("TrusteeForm", ctypes.c_int), ("TrusteeType", ctypes.c_int), ("ptstrName", ctypes.c_void_p))
_ExplicitAccessW = _struct("_ExplicitAccessW", ("grfAccessPermissions", ctypes.c_uint32), ("grfAccessMode", ctypes.c_int), ("grfInheritance", ctypes.c_uint32), ("Trustee", _TrusteeW))
_AclSizeInformation = _struct("_AclSizeInformation", ("AceCount", ctypes.c_uint32), ("AclBytesInUse", ctypes.c_uint32), ("AclBytesFree", ctypes.c_uint32))
_FileTime = _struct("_FileTime", ("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32))
_ByHandleFileInformation = _struct("_ByHandleFileInformation", ("dwFileAttributes", ctypes.c_uint32), ("ftCreationTime", _FileTime), ("ftLastAccessTime", _FileTime), ("ftLastWriteTime", _FileTime), ("dwVolumeSerialNumber", ctypes.c_uint32), ("nFileSizeHigh", ctypes.c_uint32), ("nFileSizeLow", ctypes.c_uint32), ("nNumberOfLinks", ctypes.c_uint32), ("nFileIndexHigh", ctypes.c_uint32), ("nFileIndexLow", ctypes.c_uint32))


def job_limit_spec() -> dict[str, int]:
    return {"flags": _JOB_LIMIT_FLAGS, "process_memory": _MAX_PROCESS_MEMORY, "job_memory": _MAX_JOB_MEMORY,
            "active_processes": 1, "cpu_ticks": _CPU_TICKS}


def _cleanup_token(operation: str, exc: BaseException) -> str:
    code = getattr(exc, "errno", None)
    if code is None:
        code = getattr(exc, "winerror", None)
    suffix = str(int(code)) if isinstance(code, int) and code else type(exc).__name__
    return f"{operation}:{suffix}"


def _ptr_int(value: ctypes.c_void_p) -> int:
    pointer = value.value
    if pointer is None:
        raise OSError("null pointer")
    return int(pointer)


def _valid_sid(sid: str) -> bool:
    return bool(sid) and sid.startswith("S-") and 3 <= len(sid) <= 184 and all(c in "0123456789-" for c in sid[2:])


def build_sandbox_sddl(user_sid: str, container_sid: str) -> str:
    if not _valid_sid(user_sid) or not _valid_sid(container_sid):
        raise ValueError("SID 格式非法")
    return f"D:P(A;OICI;FA;;;{user_sid})(A;OICI;FA;;;{container_sid})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"


def encode_environment(env: Mapping[str, str]) -> bytes:
    entries: list[tuple[str, str, str]] = []
    for key, value in env.items():
        text = str(value)
        if not key or "=" in key or "\x00" in key or "\x00" in text:
            raise ValueError("环境变量含非法字符")
        entries.append((key.upper(), key, text))
    entries.sort(key=lambda item: (item[0], item[1]))
    return ("".join(f"{key}={value}\0" for _, key, value in entries) + "\0").encode("utf-16-le")


class _Win32:
    def __getattr__(self, name: str) -> Any:
        raise AttributeError(name)

    def __init__(self) -> None:
        if not is_windows() or ctypes.sizeof(ctypes.c_void_p) != 8:
            raise OSError("Windows x64 required")
        from ctypes import wintypes as wt

        self.wt = wt
        k32, adv, usr, ole = (ctypes.WinDLL("kernel32", use_last_error=True), ctypes.WinDLL("advapi32", use_last_error=True), ctypes.WinDLL("userenv", use_last_error=True), ctypes.WinDLL("ole32", use_last_error=True))
        P, PD, PB, SZ = ctypes.c_void_p, ctypes.POINTER(wt.DWORD), ctypes.POINTER(wt.BOOL), ctypes.c_size_t
        bindings = (
            (k32, "CreateProcessW", [wt.LPCWSTR, wt.LPWSTR, P, P, wt.BOOL, wt.DWORD, P, wt.LPCWSTR, ctypes.POINTER(_StartupInfoEx), ctypes.POINTER(_ProcessInformation)], wt.BOOL), (k32, "InitializeProcThreadAttributeList", [P, wt.DWORD, wt.DWORD, ctypes.POINTER(SZ)], wt.BOOL), (k32, "UpdateProcThreadAttribute", [P, wt.DWORD, SZ, P, SZ, P, P], wt.BOOL), (k32, "DeleteProcThreadAttributeList", [P], None), (k32, "CreateJobObjectW", [P, wt.LPCWSTR], P), (k32, "SetInformationJobObject", [P, wt.DWORD, ctypes.POINTER(_JobExtendedLimitInformation), wt.DWORD], wt.BOOL), (k32, "TerminateJobObject", [P, wt.UINT], wt.BOOL), (k32, "TerminateProcess", [P, wt.UINT], wt.BOOL), (k32, "WaitForSingleObject", [P, wt.DWORD], wt.DWORD), (k32, "GetExitCodeProcess", [P, PD], wt.BOOL), (k32, "CloseHandle", [P], wt.BOOL), (k32, "LocalFree", [P], P), (k32, "GetCurrentProcess", [], P), (k32, "GetFileType", [P], wt.DWORD), (k32, "GetFileInformationByHandle", [P, ctypes.POINTER(_ByHandleFileInformation)], wt.BOOL), (k32, "CreateFileW", [wt.LPCWSTR, wt.DWORD, wt.DWORD, P, wt.DWORD, wt.DWORD, P], P), (adv, "OpenProcessToken", [P, wt.DWORD, ctypes.POINTER(P)], wt.BOOL), (adv, "GetTokenInformation", [P, wt.DWORD, P, wt.DWORD, PD], wt.BOOL), (adv, "ConvertSidToStringSidW", [P, ctypes.POINTER(P)], wt.BOOL), (adv, "ConvertStringSidToSidW", [wt.LPCWSTR, ctypes.POINTER(P)], wt.BOOL),
            (adv, "ConvertStringSecurityDescriptorToSecurityDescriptorW", [wt.LPCWSTR, wt.DWORD, ctypes.POINTER(P), P], wt.BOOL), (adv, "GetSecurityDescriptorDacl", [P, PB, ctypes.POINTER(P), PB], wt.BOOL), (adv, "GetNamedSecurityInfoW", [wt.LPCWSTR, wt.DWORD, wt.DWORD, P, P, ctypes.POINTER(P), P, ctypes.POINTER(P)], wt.DWORD), (adv, "SetNamedSecurityInfoW", [wt.LPWSTR, wt.DWORD, wt.DWORD, P, P, P, P], wt.DWORD), (adv, "SetEntriesInAclW", [wt.ULONG, ctypes.POINTER(_ExplicitAccessW), P, ctypes.POINTER(P)], wt.DWORD), (adv, "GetAclInformation", [P, P, wt.DWORD, wt.DWORD], wt.BOOL), (adv, "GetAce", [P, wt.DWORD, ctypes.POINTER(P)], wt.BOOL), (adv, "EqualSid", [P, P], wt.BOOL), (adv, "FreeSid", [P], P), (usr, "CreateAppContainerProfile", [wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, P, wt.DWORD, ctypes.POINTER(P)], ctypes.c_int32), (usr, "DeriveAppContainerSidFromAppContainerName", [wt.LPCWSTR, ctypes.POINTER(P)], ctypes.c_int32), (usr, "GetAppContainerFolderPath", [wt.LPCWSTR, ctypes.POINTER(P)], ctypes.c_int32), (ole, "CoTaskMemFree", [P], None),
        )
        for lib, name, args, restype in bindings:
            fn = getattr(lib, name)
            fn.argtypes, fn.restype = args, restype
            setattr(self, name, fn)

    def _local_free(self, pointer) -> None:
        if self.LocalFree(pointer):
            raise OSError("LocalFree failed")

    def _free_sid(self, sid) -> None:
        pointer = sid if isinstance(sid, ctypes.c_void_p) else ctypes.c_void_p(sid)
        if self.FreeSid(pointer):
            raise OSError("FreeSid failed")

    def _sid_to_string(self, sid: int) -> str:
        out = ctypes.c_void_p()
        if not self.ConvertSidToStringSidW(ctypes.c_void_p(sid), ctypes.byref(out)) or not out.value:
            raise OSError(ctypes.get_last_error(), "ConvertSidToStringSidW failed")
        try:
            return str(ctypes.wstring_at(_ptr_int(out)))
        finally:
            self._local_free(out)

    def current_user_sid(self) -> str:
        token = ctypes.c_void_p()
        if not self.OpenProcessToken(self.GetCurrentProcess(), 0x0008, ctypes.byref(token)) or not token.value:
            raise OSError(ctypes.get_last_error(), "OpenProcessToken failed")
        try:
            needed = self.wt.DWORD(0)
            self.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))
            if not needed.value:
                raise OSError(ctypes.get_last_error(), "GetTokenInformation size failed")
            buf = ctypes.create_string_buffer(needed.value)
            if not self.GetTokenInformation(token, 1, buf, needed.value, ctypes.byref(needed)):
                raise OSError(ctypes.get_last_error(), "GetTokenInformation failed")
            sid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
            user_sid = self._sid_to_string(sid) if sid else ""
            if not _valid_sid(user_sid):
                raise OSError("invalid token user SID")
            return user_sid
        finally:
            if not self.CloseHandle(token):
                error = ctypes.get_last_error()
                raise OSError(error, "CloseHandle failed")

    def open_profile(self) -> SimpleNamespace:
        sid = ctypes.c_void_p()
        allocated = False
        try:
            hr = self.CreateAppContainerProfile(_APPCONTAINER_NAME, "GAW Document Parser", "GAW sandboxed parser", None, 0, ctypes.byref(sid))
            if int(hr) < 0:
                if (int(hr) & 0xFFFFFFFF) != 0x800700B7:
                    raise OSError(int(hr) & 0xFFFFFFFF, "CreateAppContainerProfile failed")
                hr = self.DeriveAppContainerSidFromAppContainerName(_APPCONTAINER_NAME, ctypes.byref(sid))
                if int(hr) < 0 or not sid.value:
                    raise OSError(int(hr) & 0xFFFFFFFF, "DeriveAppContainerSidFromAppContainerName failed")
            allocated = bool(sid.value)
            sid_value = _ptr_int(sid)
            sid_str = self._sid_to_string(sid_value)
            if not sid_str.startswith("S-1-15-2-"):
                raise OSError("unexpected AppContainer SID")
            path_ptr = ctypes.c_void_p()
            hr = self.GetAppContainerFolderPath(sid_str, ctypes.byref(path_ptr))
            if int(hr) < 0 or not path_ptr.value:
                raise OSError("GetAppContainerFolderPath failed")
            try:
                folder = Path(str(ctypes.wstring_at(_ptr_int(path_ptr))))
            finally:
                self.CoTaskMemFree(path_ptr)
            info = os.lstat(folder)
            attrs = int(getattr(info, "st_file_attributes", 0) or 0)
            if not folder.is_absolute() or not stat.S_ISDIR(info.st_mode) or attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
                raise OSError("unsafe AppContainer profile folder")
            return SimpleNamespace(sid=sid_value, sid_str=sid_str, folder=folder)
        except Exception as exc:
            if allocated:
                try:
                    self._free_sid(sid)
                except Exception as free_exc:
                    detail = _cleanup_token("free_profile_sid", free_exc)
                    raise WindowsParserSandboxError("PARSER_UNAVAILABLE", f"解析隔离不可用；清理失败({detail})") from exc
            raise

    def close_profile(self, profile: SimpleNamespace) -> None:
        self._free_sid(profile.sid)

    def _acl_grants(self, dacl: ctypes.c_void_p, sid_ptr: ctypes.c_void_p) -> bool:
        info = _AclSizeInformation()
        if not self.GetAclInformation(dacl, ctypes.cast(ctypes.byref(info), ctypes.c_void_p), ctypes.sizeof(info), 2) or info.AceCount > 4096:
            raise OSError(ctypes.get_last_error(), "GetAclInformation failed")
        for index in range(info.AceCount):
            ace = ctypes.c_void_p()
            if not self.GetAce(dacl, index, ctypes.byref(ace)) or not ace.value:
                raise OSError(ctypes.get_last_error(), "GetAce failed")
            base = _ptr_int(ace)
            if ctypes.c_ubyte.from_address(base).value == 0 and (ctypes.c_uint32.from_address(base + 4).value & _PROFILE_RIGHTS) == _PROFILE_RIGHTS and self.EqualSid(ctypes.c_void_p(base + 8), sid_ptr):
                return True
        return False

    def _ensure_profile_ace(self, path: Path, sid_ptr: ctypes.c_void_p) -> None:
        info = os.lstat(path)
        attrs = int(getattr(info, "st_file_attributes", 0) or 0)
        if attrs & _FILE_ATTRIBUTE_REPARSE_POINT or stat.S_ISLNK(info.st_mode):
            raise OSError("unsafe runtime access target")
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise OSError("unsupported runtime access target")
        dacl, sd = ctypes.c_void_p(), ctypes.c_void_p()
        rc = self.GetNamedSecurityInfoW(str(path), 1, 4, None, None, ctypes.byref(dacl), None, ctypes.byref(sd))
        if rc != 0 or not sd.value:
            raise OSError(int(rc), "GetNamedSecurityInfoW failed")
        try:
            if not dacl.value:
                raise OSError(int(rc), "GetNamedSecurityInfoW missing DACL")
            if self._acl_grants(dacl, sid_ptr):
                return
            entry = _ExplicitAccessW(_PROFILE_RIGHTS, 1, 0, _TrusteeW(None, 0, 0, 0, _ptr_int(sid_ptr)))
            new_acl = ctypes.c_void_p()
            rc = self.SetEntriesInAclW(1, ctypes.byref(entry), dacl, ctypes.byref(new_acl))
            if rc != 0 or not new_acl.value:
                raise OSError(int(rc), "SetEntriesInAclW failed")
            try:
                self._set_dacl(path, new_acl, 4, "SetNamedSecurityInfoW failed")
            finally:
                self._local_free(new_acl)
        finally:
            self._local_free(sd)

    def _set_dacl(self, path: Path, dacl, flags: int, message: str) -> None:
        buf = ctypes.create_unicode_buffer(str(path))
        rc = self.SetNamedSecurityInfoW(ctypes.cast(buf, ctypes.c_wchar_p), 1, flags, None, None, dacl, None)
        if rc != 0:
            raise OSError(int(rc), message)

    def grant_runtime_access(self, profile: SimpleNamespace, user_sid: str, targets) -> None:
        sid_ptr = ctypes.c_void_p(profile.sid)
        for path in targets:
            self._ensure_profile_ace(Path(path), sid_ptr)

    def apply_sandbox_acl(self, profile: SimpleNamespace, user_sid: str, directory: Path) -> None:
        sd = ctypes.c_void_p()
        sddl = build_sandbox_sddl(user_sid, profile.sid_str)
        if not self.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(sd), None) or not sd.value:
            raise OSError(ctypes.get_last_error(), "SDDL conversion failed")
        try:
            present, defaulted, dacl = self.wt.BOOL(False), self.wt.BOOL(False), ctypes.c_void_p()
            if not self.GetSecurityDescriptorDacl(sd, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)) or not dacl.value:
                raise OSError(ctypes.get_last_error(), "GetSecurityDescriptorDacl failed")
            self._set_dacl(directory, dacl, 4 | 0x80000000, "sandbox DACL apply failed")
        finally:
            self._local_free(sd)

    def create_job(self) -> int:
        job = self.CreateJobObjectW(None, None)
        if not job or job == _INVALID_HANDLE:
            raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
        spec, info = job_limit_spec(), _JobExtendedLimitInformation()
        basic = info.BasicLimitInformation
        basic.PerProcessUserTimeLimit, basic.PerJobUserTimeLimit = spec["cpu_ticks"], spec["cpu_ticks"]
        basic.LimitFlags, basic.ActiveProcessLimit = spec["flags"], spec["active_processes"]
        info.ProcessMemoryLimit, info.JobMemoryLimit = spec["process_memory"], spec["job_memory"]
        if not self.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            error = ctypes.get_last_error()
            self.CloseHandle(job)
            raise OSError(error, "SetInformationJobObject failed")
        return int(job)

    def launch(self, profile: SimpleNamespace, argv: list[str], env: Mapping[str, str], cwd: Path, job: int) -> int:
        sec = _SecurityCapabilities(ctypes.c_void_p(profile.sid), None, 0, 0)
        child_policy = ctypes.c_uint32(0x01)  # PROCESS_CREATION_CHILD_PROCESS_RESTRICTED
        job_list = (ctypes.c_void_p * 1)(ctypes.c_void_p(job))
        attrs = ((0x00020009, ctypes.cast(ctypes.byref(sec), ctypes.c_void_p), ctypes.sizeof(sec)), (0x0002000D, ctypes.cast(job_list, ctypes.c_void_p), ctypes.sizeof(job_list)), (0x0002000E, ctypes.cast(ctypes.byref(child_policy), ctypes.c_void_p), ctypes.sizeof(child_policy)))
        size = ctypes.c_size_t(0)
        self.InitializeProcThreadAttributeList(None, len(attrs), 0, ctypes.byref(size))
        if not size.value:
            raise OSError(ctypes.get_last_error(), "InitializeProcThreadAttributeList size failed")
        attr_buf = ctypes.create_string_buffer(size.value)
        attr_ptr = ctypes.cast(attr_buf, ctypes.c_void_p)
        if not self.InitializeProcThreadAttributeList(attr_ptr, len(attrs), 0, ctypes.byref(size)):
            raise OSError(ctypes.get_last_error(), "InitializeProcThreadAttributeList failed")
        try:
            for attr_id, value_ptr, cb_size in attrs:
                if not self.UpdateProcThreadAttribute(attr_ptr, 0, attr_id, value_ptr, cb_size, None, None):
                    raise OSError(ctypes.get_last_error(), "UpdateProcThreadAttribute failed")
            si, pi = _StartupInfoEx(), _ProcessInformation()
            si.StartupInfo.cb, si.lpAttributeList = ctypes.sizeof(si), attr_ptr
            cmdline = ctypes.create_unicode_buffer(subprocess.list2cmdline(argv))
            env_buf = ctypes.create_string_buffer(encode_environment(env))
            ok = self.CreateProcessW(
                argv[0], ctypes.cast(cmdline, ctypes.c_wchar_p), None, None, False,
                0x00080000 | 0x00000400 | 0x00000008,  # EXTENDED_STARTUPINFO | UNICODE_ENV | DETACHED_PROCESS
                ctypes.cast(env_buf, ctypes.c_void_p), str(cwd), ctypes.byref(si), ctypes.byref(pi))
            if not ok:
                raise OSError(ctypes.get_last_error(), "CreateProcessW failed")
            thread_handle = int(pi.hThread or 0)
            process_handle = int(pi.hProcess or 0)
            thread_error: int | None = None
            if thread_handle and not self.CloseHandle(ctypes.c_void_p(thread_handle)):
                thread_error = ctypes.get_last_error()
            if thread_error is not None:
                errors = [f"close_thread:{thread_error}"]
                if job:
                    try:
                        if not self.TerminateJobObject(ctypes.c_void_p(job), 1):
                            errors.append(f"terminate_job:{ctypes.get_last_error()}")
                    except Exception as exc:
                        errors.append(_cleanup_token("terminate_job", exc))
                if process_handle:
                    try:
                        if not self.TerminateProcess(ctypes.c_void_p(process_handle), 1):
                            errors.append(f"terminate_process:{ctypes.get_last_error()}")
                    except Exception as exc:
                        errors.append(_cleanup_token("terminate_process", exc))
                    try:
                        if not self.wait(process_handle, 2000):
                            errors.append("wait_process:timeout")
                    except Exception as exc:
                        errors.append(_cleanup_token("wait_process", exc))
                    try:
                        if not self.CloseHandle(ctypes.c_void_p(process_handle)):
                            errors.append(f"close_process:{ctypes.get_last_error()}")
                    except Exception as exc:
                        errors.append(_cleanup_token("close_process", exc))
                raise WindowsParserSandboxError("PARSER_CLEANUP_FAILED", "解析清理失败(" + ",".join(errors) + ")")
            if not process_handle:
                raise OSError("CreateProcessW missing process handle")
            return process_handle
        finally:
            self.DeleteProcThreadAttributeList(attr_ptr)

    def wait(self, process: int, timeout_ms: int) -> bool:
        result = self.WaitForSingleObject(ctypes.c_void_p(process), min(max(int(timeout_ms), 0), 0xFFFFFFFF))
        if result in (0, 258):
            return result == 0
        raise OSError(ctypes.get_last_error(), "WaitForSingleObject failed")

    def exit_code(self, process: int) -> int:
        code = self.wt.DWORD(0)
        if not self.GetExitCodeProcess(ctypes.c_void_p(process), ctypes.byref(code)):
            raise OSError(ctypes.get_last_error(), "GetExitCodeProcess failed")
        return int(code.value)

    def terminate(self, job: int, process: int) -> None:
        errors: list[str] = []
        primary_error: int | None = None
        if self.TerminateJobObject(ctypes.c_void_p(job), 1):
            try:
                if self.wait(process, 2000):
                    return
            except Exception as exc:
                errors.append(_cleanup_token("wait_process", exc))
        else:
            primary_error = ctypes.get_last_error()
            errors.append(f"terminate_job:{primary_error}")
        try:
            process_ok = bool(self.TerminateProcess(ctypes.c_void_p(process), 1))
        except Exception as exc:
            errors.append(_cleanup_token("terminate_process", exc))
            process_ok = True
        if not process_ok:
            process_error = ctypes.get_last_error()
            wait_ms = 2000 if primary_error is None and process_error == 5 else 0
            try:
                exited = self.wait(process, wait_ms)
            except Exception as exc:
                errors.append(_cleanup_token("wait_process", exc))
                exited = False
            if not exited:
                if primary_error is None:
                    primary_error = process_error
                errors.append(f"terminate_process:{process_error}")
        if errors:
            raise OSError(primary_error or 0, "terminate failed(" + ",".join(errors) + ")")

    def close_handle(self, handle: int) -> None:
        if not self.CloseHandle(ctypes.c_void_p(handle)):
            error = ctypes.get_last_error()
            raise OSError(error, "CloseHandle failed")

    def read_regular_file(self, path: Path, limit: int) -> bytes:
        handle = self.CreateFileW(str(path), 0x80000000, 0x1, None, 3, 0x00200000 | 0x08000000, None)
        handle_int = int(handle) if handle else 0
        if handle_int in (0, _INVALID_HANDLE):
            error = ctypes.get_last_error()
            if error in {2, 3}:
                raise FileNotFoundError(error, os.strerror(error), str(path))
            raise OSError(error, "CreateFileW failed", str(path))
        fd: int | None = None
        try:
            if self.GetFileType(ctypes.c_void_p(handle_int)) != 1:
                raise OSError("result is not a disk file")
            info = _ByHandleFileInformation()
            if not self.GetFileInformationByHandle(ctypes.c_void_p(handle_int), ctypes.byref(info)):
                raise OSError(ctypes.get_last_error(), "GetFileInformationByHandle failed")
            size = (int(info.nFileSizeHigh) << 32) | int(info.nFileSizeLow)
            if int(info.dwFileAttributes) & (_FILE_ATTRIBUTE_REPARSE_POINT | 0x10) or int(info.nNumberOfLinks) != 1 or size > limit:
                raise OSError("unsafe or oversized parser result")
            import msvcrt

            fd = msvcrt.open_osfhandle(handle_int, os.O_RDONLY | getattr(os, "O_BINARY", 0))
            handle_int = 0
            data = bytearray()
            while len(data) <= limit:
                chunk = os.read(fd, min(1024 * 1024, limit + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
            if len(data) > limit:
                raise OSError("parser result too large")
            return bytes(data)
        finally:
            if fd is not None:
                os.close(fd)
            elif handle_int and not self.CloseHandle(ctypes.c_void_p(handle_int)):
                error = ctypes.get_last_error()
                raise OSError(error, "CloseHandle failed")

    def _query_token_info(self, token: ctypes.c_void_p, info_class: int, *, min_size: int, max_size: int = _MAX_TOKEN_INFO_BYTES):
        needed = self.wt.DWORD(0)
        if self.GetTokenInformation(token, info_class, None, 0, ctypes.byref(needed)):
            return None
        if ctypes.get_last_error() != _ERROR_INSUFFICIENT_BUFFER:
            return None
        first_len = int(needed.value)
        if first_len < min_size or first_len > max_size:
            return None
        buf = ctypes.create_string_buffer(first_len)
        if not self.GetTokenInformation(token, info_class, ctypes.cast(buf, ctypes.c_void_p), first_len, ctypes.byref(needed)):
            return None
        second_len = int(needed.value)
        if second_len < min_size or second_len > first_len:
            return None
        return buf

    def token_is_appcontainer(self) -> bool:
        token = ctypes.c_void_p()
        if not self.OpenProcessToken(self.GetCurrentProcess(), 0x0008, ctypes.byref(token)) or not token.value:
            return False
        expected = ctypes.c_void_p()
        valid = False
        cleanup_failed = False
        try:
            flag_size = ctypes.sizeof(ctypes.c_uint32)
            flags = self._query_token_info(token, 29, min_size=flag_size, max_size=flag_size)
            if flags is not None and ctypes.c_uint32.from_buffer(flags).value != 0:
                caps = self._query_token_info(token, 30, min_size=ctypes.sizeof(ctypes.c_uint32))
                if caps is not None and ctypes.c_uint32.from_buffer(caps).value == 0:
                    sid_info = self._query_token_info(token, 31, min_size=ctypes.sizeof(ctypes.c_void_p))
                    if sid_info is not None:
                        sid = ctypes.c_void_p.from_buffer(sid_info).value
                        if sid:
                            hr = self.DeriveAppContainerSidFromAppContainerName(_APPCONTAINER_NAME, ctypes.byref(expected))
                            if int(hr) >= 0 and expected.value:
                                valid = bool(self.EqualSid(ctypes.c_void_p(sid), expected))
        except Exception:
            valid = False
        finally:
            if expected.value:
                try:
                    self._free_sid(expected)
                except Exception:
                    cleanup_failed = True
            if token.value:
                try:
                    if not self.CloseHandle(token):
                        ctypes.get_last_error()
                        cleanup_failed = True
                except Exception:
                    cleanup_failed = True
        return valid and not cleanup_failed


def _load_native() -> _Win32:
    if not is_windows():
        raise OSError("Windows only")
    return _Win32()


def current_process_is_appcontainer() -> bool:
    if not is_windows():
        return False
    try:
        return bool(_load_native().token_is_appcontainer())
    except Exception:
        return False


def read_worker_result_windows(path: Path, *, limit: int = 128 * 1024 * 1024) -> bytes:
    return _load_native().read_regular_file(Path(path), limit)


_STDLIB_EXCLUDED_DIRS = frozenset({"site-packages", "test", "tests", "idlelib", "tkinter", "turtledemo", "ensurepip", "venv", "lib2to3", "__pycache__"})


def _is_reparse(info: os.stat_result) -> bool:
    return bool(stat.S_ISLNK(info.st_mode) or int(getattr(info, "st_file_attributes", 0) or 0) & _FILE_ATTRIBUTE_REPARSE_POINT)


def _plain_stat(path: Path) -> os.stat_result:
    info = os.lstat(path)
    if _is_reparse(info):
        raise ValueError("runtime path is a link")
    return info


def _verify_plain_dir(path: Path, *, parent: Path | None = None) -> None:
    info = _plain_stat(path)
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("expected directory")
    if parent is not None and path.resolve().parent != parent.resolve():
        raise ValueError("directory escapes parent")


def _verify_plain_file(path: Path, *, parent: Path | None = None) -> None:
    info = _plain_stat(path)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("expected regular file")
    if parent is not None and path.resolve().parent != parent.resolve():
        raise ValueError("file escapes parent")


def _runtime_append(out: list[Path], seen: set[Path], path: Path) -> None:
    if path in seen:
        return
    if len(out) >= _MAX_RUNTIME_TARGETS:
        raise ValueError("runtime target limit exceeded")
    seen.add(path)
    out.append(path)


def _add_plain_dir(out: list[Path], seen: set[Path], path: Path, *, required: bool) -> bool:
    try:
        info = _plain_stat(path)
    except FileNotFoundError:
        if required:
            raise ValueError("missing runtime directory") from None
        return False
    if not stat.S_ISDIR(info.st_mode):
        if required:
            raise ValueError("runtime path is not a directory")
        return False
    _runtime_append(out, seen, path)
    return True


def _add_plain_file(out: list[Path], seen: set[Path], path: Path, *, required: bool) -> bool:
    try:
        info = _plain_stat(path)
    except FileNotFoundError:
        if required:
            raise ValueError("missing runtime file") from None
        return False
    if not stat.S_ISREG(info.st_mode):
        if required:
            raise ValueError("runtime path is not a regular file")
        return False
    _runtime_append(out, seen, path)
    return True


def _walk_runtime_tree(out: list[Path], seen: set[Path], root: Path, *, required: bool,
                       exclude_dirs: frozenset[str] = frozenset(),
                       allowed_suffixes: frozenset[str] | None = None) -> None:
    if not _add_plain_dir(out, seen, root, required=required):
        return
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                children = sorted(((entry.name, Path(entry.path)) for entry in entries), key=lambda item: item[0])
        except OSError as exc:
            raise ValueError("runtime directory unreadable") from exc
        for name, path in children:
            info = _plain_stat(path)
            if stat.S_ISDIR(info.st_mode):
                if name in exclude_dirs:
                    continue
                _runtime_append(out, seen, path)
                stack.append(path)
            elif stat.S_ISREG(info.st_mode):
                if allowed_suffixes is None or path.suffix.lower() in allowed_suffixes:
                    _runtime_append(out, seen, path)
            else:
                raise ValueError("unsupported runtime entry")


def _add_python_root(out: list[Path], seen: set[Path], root: Path, *, require_lib: bool) -> None:
    if len(root.parts) <= 1:
        raise ValueError("unsupported runtime root")
    _add_plain_dir(out, seen, root, required=True)
    try:
        with os.scandir(root) as entries:
            children = sorted(((entry.name, Path(entry.path)) for entry in entries), key=lambda item: item[0])
    except OSError as exc:
        raise ValueError("runtime root unreadable") from exc
    root_binaries = frozenset({".exe", ".dll", ".pyd"})
    root_extensions = 0
    for name, path in children:
        if name in {"DLLs", "Lib"}:
            continue
        lower = name.lower()
        suffix = path.suffix.lower()
        if suffix not in root_binaries and not (lower.startswith("python") and (suffix == ".zip" or lower.endswith("._pth"))):
            continue
        info = _plain_stat(path)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("unsupported runtime root entry")
        if suffix == ".pyd":
            root_extensions += 1
        _runtime_append(out, seen, path)
    dlls = root / "DLLs"
    try:
        dlls_info = _plain_stat(dlls)
    except FileNotFoundError:
        if root_extensions == 0:
            raise ValueError("missing runtime directory") from None
    else:
        if not stat.S_ISDIR(dlls_info.st_mode):
            raise ValueError("runtime path is not a directory")
        _walk_runtime_tree(out, seen, dlls, required=True, exclude_dirs=frozenset({"__pycache__"}), allowed_suffixes=frozenset({".pyd", ".dll", ".exe"}))
    _walk_runtime_tree(out, seen, root / "Lib", required=require_lib, exclude_dirs=_STDLIB_EXCLUDED_DIRS)


def _site_packages_for(prefix: Path) -> Path:
    return prefix / "Lib" / "site-packages"


def _is_standard_venv() -> bool:
    if getattr(sys, "frozen", False):
        return False
    prefix = Path(sys.prefix)
    return prefix != Path(sys.base_prefix) or (prefix / "pyvenv.cfg").is_file()


def _base_python_executable() -> Path:
    base_prefix = Path(sys.base_prefix)
    if not base_prefix.is_absolute() or len(base_prefix.parts) <= 1:
        raise ValueError("unsupported base prefix")
    exe = base_prefix / "python.exe"
    info = _plain_stat(exe)
    if not stat.S_ISREG(info.st_mode) or int(info.st_nlink) != 1:
        raise ValueError("unsafe base python executable")
    if exe.resolve().parent != base_prefix.resolve():
        raise ValueError("base python executable escapes base prefix")
    return exe


def _add_site_packages(out: list[Path], seen: set[Path], site_dirs: list[Path], required: tuple[str, ...],
                       optional: tuple[str, ...]) -> None:
    existing: list[Path] = []
    for site_dir in site_dirs:
        _add_plain_dir(out, seen, site_dir.parent, required=True)
        if _add_plain_dir(out, seen, site_dir, required=True):
            existing.append(site_dir)
    for site_dir in existing:
        try:
            with os.scandir(site_dir) as entries:
                root_entries = sorted(((entry.name, Path(entry.path)) for entry in entries), key=lambda item: item[0])
        except OSError as exc:
            raise ValueError("site-packages unreadable") from exc
        for name, path in root_entries:
            if name.endswith(".pth") or name in {"_virtualenv.py", "sitecustomize.py"} or name.startswith("_cffi_backend"):
                info = _plain_stat(path)
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("unsafe site-packages root entry")
                _runtime_append(out, seen, path)
    for package in required:
        found = False
        for site_dir in existing:
            for path in (site_dir / package, site_dir / f"{package}.py"):
                try:
                    info = _plain_stat(path)
                except FileNotFoundError:
                    continue
                found = True
                if stat.S_ISDIR(info.st_mode):
                    _walk_runtime_tree(out, seen, path, required=True, exclude_dirs=frozenset({"__pycache__"}))
                elif stat.S_ISREG(info.st_mode):
                    _runtime_append(out, seen, path)
                else:
                    raise ValueError("unsupported site package entry")
        if not found:
            raise ValueError("missing required site package")
    for package in optional:
        for site_dir in existing:
            for path in (site_dir / package, site_dir / f"{package}.py"):
                try:
                    info = _plain_stat(path)
                except FileNotFoundError:
                    continue
                if stat.S_ISDIR(info.st_mode):
                    _walk_runtime_tree(out, seen, path, required=True, exclude_dirs=frozenset({"__pycache__"}))
                elif stat.S_ISREG(info.st_mode):
                    _runtime_append(out, seen, path)
                else:
                    raise ValueError("unsupported site package entry")


def _runtime_access_targets(suffix: str = "") -> list[Path]:
    suffix = suffix.lower()
    base_prefix, base_exec_prefix = Path(sys.base_prefix), Path(sys.base_exec_prefix)
    prefix, exe = Path(sys.prefix), Path(sys.executable)
    for root in (base_prefix, prefix, base_exec_prefix):
        if len(root.parts) <= 1:
            raise ValueError("unsupported runtime root")
    out: list[Path] = []
    seen: set[Path] = set()
    core_pkg = Path(__file__).resolve().parents[1]
    _add_plain_dir(out, seen, core_pkg.parent, required=True)
    _walk_runtime_tree(out, seen, core_pkg, required=True, exclude_dirs=frozenset({"__pycache__"}))
    _add_plain_file(out, seen, exe, required=True)
    _add_plain_dir(out, seen, exe.parent, required=True)
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if not meipass:
            raise ValueError("missing frozen runtime")
        _walk_runtime_tree(out, seen, Path(meipass), required=True, exclude_dirs=frozenset({"__pycache__"}))
        return out
    _add_python_root(out, seen, base_prefix, require_lib=True)
    if base_exec_prefix != base_prefix:
        _add_python_root(out, seen, base_exec_prefix, require_lib=False)
    if _is_standard_venv():
        _runtime_append(out, seen, _base_python_executable())
    include_system_site = False
    if prefix != base_prefix:
        _add_plain_dir(out, seen, prefix, required=True)
        cfg = prefix / "pyvenv.cfg"
        if not _add_plain_file(out, seen, cfg, required=True):
            raise ValueError("missing venv config")
        try:
            cfg_text = cfg.read_text(encoding="utf-8", errors="strict")[:4096]
        except OSError as exc:
            raise ValueError("venv config unreadable") from exc
        for line in cfg_text.splitlines():
            key, _, value = line.partition("=")
            if key.strip().lower() == "include-system-site-packages":
                include_system_site = value.strip().lower() == "true"
    if suffix in {".docx", ".docm"}:
        required = ("pydantic", "pydantic_core", "annotated_types", "typing_inspection", "typing_extensions", "docx", "lxml")
        optional = ("defusedxml", "PIL", "pillow.libs", "lxml.libs")
    elif suffix == ".pdf":
        required = ("pydantic", "pydantic_core", "annotated_types", "typing_inspection", "typing_extensions", "pypdf")
        optional = ("PIL", "pillow.libs", "defusedxml", "cryptography", "cryptography.libs", "cffi", "pycparser")
    elif suffix in {".png", ".jpg", ".jpeg"}:
        required = ("pydantic", "pydantic_core", "annotated_types", "typing_inspection", "typing_extensions", "PIL")
        optional = ("pillow.libs", "defusedxml")
    else:
        required = ("pydantic", "pydantic_core", "annotated_types", "typing_inspection", "typing_extensions")
        optional = ("defusedxml",)
    site_dirs = [_site_packages_for(prefix)]
    if prefix == base_prefix:
        site_dirs = list(dict.fromkeys(site_dirs))
    elif include_system_site:
        site_dirs = list(dict.fromkeys([*site_dirs, _site_packages_for(base_prefix)]))
    _add_site_packages(out, seen, site_dirs, required, optional)
    return out


def _source_environment() -> Mapping[str, str]:
    return os.environ


def _worker_environment(temp_root: Path) -> dict[str, str]:
    source = _source_environment()
    system_root = str(source.get("SystemRoot") or source.get("SYSTEMROOT") or "")
    if not system_root:
        raise WindowsParserSandboxError("PARSER_UNAVAILABLE", "解析隔离不可用")
    scratch = str(temp_root)
    env = {
        "SystemRoot": system_root, "WINDIR": system_root, "LOCALAPPDATA": scratch, "APPDATA": scratch,
        "USERPROFILE": scratch, "PATH": str(source.get("PATH", "")), "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1", "GAW_PARSE_RESULT": str(temp_root / "result.json"),
        "TEMP": scratch, "TMP": scratch,
    }
    system_drive = PureWindowsPath(system_root).drive
    if system_drive:
        env["SystemDrive"] = system_drive
    if not getattr(sys, "frozen", False):
        entries = [str(Path(__file__).resolve().parents[2])]
        separator = os.pathsep
        if _os_name() == "nt":
            separator = ";"
            if _is_standard_venv():
                entries.append(str(_site_packages_for(Path(sys.prefix))))
        env["PYTHONPATH"] = separator.join(dict.fromkeys(entries))
    return env


def _worker_argv(display_name: str, input_path: Path, allow_external_hyperlinks: bool,
                 max_bytes: int, max_expanded_bytes: int, mode: str) -> list[str]:
    if mode not in {"units", "blocks"} or not sys.executable:
        raise WindowsParserSandboxError("PARSER_UNAVAILABLE", "解析隔离不可用")
    if getattr(sys, "frozen", False):
        argv = [str(sys.executable), "--parse-worker"]
    elif _os_name() == "nt" and _is_standard_venv():
        try:
            executable = str(_base_python_executable())
        except (OSError, ValueError) as exc:
            raise WindowsParserSandboxError("PARSER_UNAVAILABLE", "解析隔离不可用") from exc
        argv = [executable, "-m", "core.services.parser_worker"]
    else:
        argv = [str(sys.executable), "-m", "core.services.parser_worker"]
    argv.extend([display_name, str(input_path), "1" if allow_external_hyperlinks else "0", str(max_bytes), str(max_expanded_bytes)])
    if mode != "units":
        argv.append(mode)
    return argv


def _write_exclusive(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    try:
        view, written = memoryview(data), 0
        while written < len(view):
            count = os.write(fd, view[written:])
            if count <= 0:
                raise OSError("short write to parser input")
            written += count
        os.fsync(fd)
    finally:
        os.close(fd)


def _cleanup_sandbox_dir(root: Path, depth: int = 0) -> None:
    if depth > 4:
        raise OSError("sandbox cleanup depth exceeded")
    try:
        info = os.lstat(root)
    except FileNotFoundError:
        return
    if _is_reparse(info) or stat.S_ISLNK(info.st_mode):
        if stat.S_ISDIR(info.st_mode):
            os.rmdir(root)
        else:
            os.unlink(root)
        return
    if not stat.S_ISDIR(info.st_mode):
        os.unlink(root)
        return
    with os.scandir(root) as entries:
        children = sorted(((entry.name, Path(entry.path)) for entry in entries), key=lambda item: item[0])
    for _, path in children:
        _cleanup_sandbox_dir(path, depth + 1)
    os.rmdir(root)


def _cleanup_resources(native, process, job, profile, temp_root) -> list[str]:
    details: list[str] = []
    if native is not None:
        for operation, method_name, value in (
            ("close_process", "close_handle", process),
            ("close_job", "close_handle", job),
            ("free_profile_sid", "close_profile", profile),
        ):
            if value is None:
                continue
            try:
                getattr(native, method_name)(value)
            except Exception as exc:
                details.append(_cleanup_token(operation, exc))
    if temp_root is not None:
        try:
            _cleanup_sandbox_dir(temp_root)
        except Exception as exc:
            details.append(_cleanup_token("cleanup_temp", exc))
    return details


def _compose_cleanup_error(primary: WindowsParserSandboxError | None, details: list[str]) -> WindowsParserSandboxError | None:
    if not details:
        return primary
    suffix = "清理失败(" + ",".join(details) + ")"
    if primary is not None:
        return WindowsParserSandboxError(primary.code, f"{primary.detail}；{suffix}")
    return WindowsParserSandboxError("PARSER_CLEANUP_FAILED", suffix)


def run_isolated(
    display_name: str, suffix: str, data: bytes, *, allow_external_hyperlinks: bool, max_bytes: int,
    max_expanded_bytes: int, timeout: float | None = None, mode: str = "units",
) -> bytes:
    if not is_windows():
        raise WindowsParserSandboxError("PARSER_UNAVAILABLE", "当前平台不支持文档解析隔离")
    if timeout is not None and float(timeout) <= 0:
        raise WindowsParserSandboxError("PARSE_TIMEOUT", "解析超时")
    effective_timeout = min(_MAX_PARSE_TIMEOUT, float(timeout)) if timeout is not None else _MAX_PARSE_TIMEOUT
    native = profile = job = process = temp_root = None
    primary: WindowsParserSandboxError | None = None
    cleanup_details: list[str] = []
    try:
        try:
            native = _load_native()
            profile = native.open_profile()
            _verify_plain_dir(profile.folder)
            base = profile.folder / "Temp"
            try:
                os.lstat(base)
            except FileNotFoundError:
                base = profile.folder
            else:
                _verify_plain_dir(base, parent=profile.folder)
            candidate = Path(tempfile.mkdtemp(prefix="gaw-parse-", dir=str(base)))
            _verify_plain_dir(candidate, parent=base)
            temp_root = candidate
            user_sid = native.current_user_sid()
            native.grant_runtime_access(profile, user_sid, _runtime_access_targets(suffix))
            native.apply_sandbox_acl(profile, user_sid, temp_root)
            input_path = temp_root / f"input{suffix}"
            _write_exclusive(input_path, data)
            _verify_plain_file(input_path, parent=temp_root)
            job = native.create_job()
            argv = _worker_argv(display_name, input_path, allow_external_hyperlinks, max_bytes, max_expanded_bytes, mode)
            env = _worker_environment(temp_root)
            process = native.launch(profile, argv, env, temp_root, job)
            finished = native.wait(process, int(effective_timeout * 1000))
        except WindowsParserSandboxError as exc:
            primary = exc
            raise
        except Exception as exc:
            primary = WindowsParserSandboxError("PARSER_UNAVAILABLE", "解析隔离不可用")
            raise primary from exc
        if not finished:
            try:
                native.terminate(job, process)
            except Exception as exc:
                cleanup_details.append(_cleanup_token("terminate", exc))
            try:
                if not native.wait(process, 2000):
                    cleanup_details.append("wait_terminated:timeout")
            except Exception as exc:
                cleanup_details.append(_cleanup_token("wait_terminated", exc))
            primary = WindowsParserSandboxError("PARSE_TIMEOUT", "解析超时")
            raise primary
        try:
            code = native.exit_code(process)
        except Exception as exc:
            primary = WindowsParserSandboxError("PARSER_FAILED", "解析子进程异常退出")
            raise primary from exc
        if code != 0:
            primary = WindowsParserSandboxError("PARSER_FAILED", "解析子进程异常退出")
            raise primary
        try:
            raw = native.read_regular_file(temp_root / "result.json", _MAX_OUTPUT_BYTES)
        except WindowsParserSandboxError as exc:
            primary = exc
            raise
        except FileNotFoundError as exc:
            primary = WindowsParserSandboxError("PARSER_FAILED", "解析输出无效")
            raise primary from exc
        except OSError as exc:
            primary = WindowsParserSandboxError("PARSE_LIMIT_EXCEEDED", "解析输出超过上限")
            raise primary from exc
        if len(raw) > _MAX_OUTPUT_BYTES:
            primary = WindowsParserSandboxError("PARSE_LIMIT_EXCEEDED", "解析输出超过上限")
            raise primary
        return raw
    finally:
        cleanup_details.extend(_cleanup_resources(native, process, job, profile, temp_root))
        if cleanup_details:
            composed = _compose_cleanup_error(primary, cleanup_details)
            assert composed is not None
            raise composed from primary
