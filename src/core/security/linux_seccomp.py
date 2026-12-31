"""Native Linux socket restrictions shared by office and document workers."""

from __future__ import annotations

import ctypes
import errno
import platform
import socket
import struct
import sys

_LOAD = 0x20
_EQUALS = 0x15
_BIT_SET = 0x45
_RETURN = 0x06
_ALLOW = 0x7FFF0000
_DENY = 0x00050000 | errno.EPERM
_KILL_PROCESS = 0x80000000
_X32_SYSCALL_BIT = 0x40000000
_IO_URING_SETUP = 425

_X86 = (0xC000003E, 41, 53, (41, 42, 43, 44, 45, 46, 47, 48, 49, 50, 53, 288, 299, 307))
_ARM = (0xC00000B7, 198, 199, (198, 199, 200, 201, 202, 203, 206, 207, 210, 211, 212, 242, 243, 269))
_ABI = {"x86_64": _X86, "amd64": _X86, "aarch64": _ARM, "arm64": _ARM}


def socket_filter(*, allow_unix: bool) -> bytes | None:
    if sys.platform != "linux" or sys.byteorder != "little":
        return None
    abi = _ABI.get(platform.machine().lower())
    if abi is None:
        return None
    arch, socket_nr, socketpair_nr, network_syscalls = abi
    instructions = [
        (_LOAD, 0, 0, 4),  # seccomp_data.arch
        (_EQUALS, 1, 0, arch),
        (_RETURN, 0, 0, _KILL_PROCESS),
        (_LOAD, 0, 0, 0),  # seccomp_data.nr
    ]
    if abi is _X86:
        instructions.extend([(_BIT_SET, 0, 1, _X32_SYSCALL_BIT), (_RETURN, 0, 0, _DENY)])
    blocked = (_IO_URING_SETUP,) if allow_unix else (*network_syscalls, _IO_URING_SETUP)
    for number in blocked:
        instructions.extend([(_EQUALS, 0, 1, number), (_RETURN, 0, 0, _DENY)])
    if allow_unix:
        instructions.extend([
            (_EQUALS, 1, 0, socket_nr),
            (_EQUALS, 0, 3, socketpair_nr),
            (_LOAD, 0, 0, 16),  # low word of the first argument (socket domain)
            (_EQUALS, 1, 0, socket.AF_UNIX),
            (_RETURN, 0, 0, _DENY),
        ])
    instructions.append((_RETURN, 0, 0, _ALLOW))
    return b"".join(struct.pack("=HBBI", *instruction) for instruction in instructions)


def install_socket_filter(*, allow_unix: bool) -> bool:
    instructions = socket_filter(allow_unix=allow_unix)
    if instructions is None:
        return False

    class _FilterProgram(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ushort), ("instructions", ctypes.c_void_p)]

    buffer = ctypes.create_string_buffer(instructions)
    program = _FilterProgram(len(instructions) // 8, ctypes.addressof(buffer))
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        return (
            libc.prctl(38, 1, 0, 0, 0) == 0  # PR_SET_NO_NEW_PRIVS
            and libc.prctl(22, 2, ctypes.byref(program), 0, 0) == 0  # PR_SET_SECCOMP
        )
    except (AttributeError, OSError):
        return False
