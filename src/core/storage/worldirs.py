"""Trusted directory-fd helpers for `02_work/<lot_id>/` (D009/H1).

All work files and the per-lot lock are opened relative to the project
directory fd, never by a path that could be redirected through a symlinked
`02_work`/lot directory.
"""

from __future__ import annotations

import errno
import os
import stat as stat_module
import uuid
from contextlib import contextmanager
from collections.abc import Iterator
from pathlib import Path

from core.errors import InvalidInputError, ScopeDeniedError, map_os_error
from core.storage.db import ProjectPaths, open_project_dir_fd
from core.storage.platform import windows_sqlite

_O_DIR = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


def _validate_name(name: str) -> None:
    if not name or name in {".", ".."} or "/" in name or "\\" in name or "\x00" in name:
        raise InvalidInputError("工作目录文件名非法", field="name")


def _open_or_create_dir(parent_fd: int, name: str, operation: str) -> int:
    try:
        return os.open(name, _O_DIR, dir_fd=parent_fd)
    except FileNotFoundError:
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
        except OSError as exc:
            raise map_os_error(exc, operation=f"{operation}（创建）") from exc
        try:
            return os.open(name, _O_DIR, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                raise ScopeDeniedError(f"{operation}不是安全目录") from exc
            raise map_os_error(exc, operation=operation) from exc
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise ScopeDeniedError(f"{operation}不是安全目录") from exc
        raise map_os_error(exc, operation=operation) from exc


@contextmanager
def open_work_lot_fds(paths: ProjectPaths, lot_id: str) -> Iterator[tuple[int, int]]:
    """Yield `(work_fd, lot_fd)` for `02_work` and `02_work/<lot_id>`."""
    paths.work_lot(lot_id)  # validates lot_id
    project_fd = None
    work_fd = None
    lot_fd = None
    try:
        project_fd = open_project_dir_fd(paths)
        work_fd = _open_or_create_dir(project_fd, "02_work", "打开 02_work")
        lot_fd = _open_or_create_dir(work_fd, lot_id, "打开标包工作目录")
        yield work_fd, lot_fd
    finally:
        if lot_fd is not None:
            os.close(lot_fd)
        if work_fd is not None:
            os.close(work_fd)
        if project_fd is not None:
            os.close(project_fd)


def read_work_bytes(paths: ProjectPaths, lot_id: str, name: str) -> bytes | None:
    _validate_name(name)
    if windows_sqlite.is_windows():
        from core.storage.platform import windows_work

        return windows_work.read_work_bytes(paths, lot_id, name)
    with open_work_lot_fds(paths, lot_id) as (_, lot_fd):
        try:
            fd = os.open(
                name,
                os.O_RDONLY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_NONBLOCK", 0),
                dir_fd=lot_fd,
            )
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ScopeDeniedError(f"工作文件不允许符号链接: {name}") from exc
        try:
            info = os.fstat(fd)
            if not stat_module.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ScopeDeniedError(f"工作文件必须是常规文件且无硬链接: {name}")
            chunks: list[bytes] = []
            while True:
                chunk = os.read(fd, 1024 * 1024)
                if not chunk:
                    break
                chunks.append(chunk)
            return b"".join(chunks)
        finally:
            os.close(fd)


_ONE_GIB = 1024 ** 3
_TWO_GIB = 2 * _ONE_GIB
_FOUR_GIB = 4 * _ONE_GIB


def ensure_storage_quota(paths: ProjectPaths, lot_id: str, incoming_bytes: int) -> None:
    """Reserve against the per-volume spool budget before writing bytes."""
    import shutil

    from core.errors import UploadStorageQuotaExceededError

    if incoming_bytes < 0 or incoming_bytes > _TWO_GIB:
        raise UploadStorageQuotaExceededError("单个上传任务超过 2 GiB 工作副本上限")
    try:
        usage = shutil.disk_usage(paths.root)
    except OSError as exc:
        raise UploadStorageQuotaExceededError("无法读取上传暂存卷剩余空间") from exc
    existing = 0
    work_root = paths.root / "02_work"
    if work_root.is_dir():
        for path in work_root.rglob("*"):
            try:
                if path.is_file() and not path.is_symlink():
                    existing += path.stat().st_size
            except OSError:
                continue
    if existing + incoming_bytes > _FOUR_GIB or usage.free - incoming_bytes < _ONE_GIB:
        raise UploadStorageQuotaExceededError(
            "上传暂存空间不足（单卷池 4 GiB、保留 1 GiB 可用空间）",
            details={"incoming_bytes": incoming_bytes, "existing_bytes": existing,
                     "free_bytes": usage.free},
        )


def write_work_bytes_atomic(
    paths: ProjectPaths, lot_id: str, name: str, data: bytes
) -> None:
    """Atomically replace a regular work file inside the trusted lot fd."""
    _validate_name(name)
    if windows_sqlite.is_windows():
        from core.storage.platform.factory import get_fs_adapter

        get_fs_adapter().write_file_atomic(
            paths.work_lot(lot_id), name, data, overwrite=True
        )
        return
    with open_work_lot_fds(paths, lot_id) as (_, lot_fd):
        try:
            existing = os.stat(name, dir_fd=lot_fd, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        except OSError as exc:
            raise map_os_error(exc, operation="检查工作文件") from exc
        if existing is not None and (
            not stat_module.S_ISREG(existing.st_mode) or existing.st_nlink != 1
        ):
            raise ScopeDeniedError(f"工作文件为软链/硬链，拒绝覆盖: {name}")
        temp = f".tmp-{uuid.uuid4().hex}"
        fd = None
        created = False
        committed = False
        try:
            fd = os.open(
                temp,
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_NOFOLLOW", 0),
                0o600,
                dir_fd=lot_fd,
            )
            created = True
            written = 0
            while written < len(data):
                written += os.write(fd, data[written:])
            os.fsync(fd)
            os.close(fd)
            fd = None
            os.replace(temp, name, src_dir_fd=lot_fd, dst_dir_fd=lot_fd)
            committed = True
        except FileExistsError as exc:
            raise InvalidInputError(
                "工作文件临时名冲突，拒绝覆盖已存在目录项", field="name"
            ) from exc
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                raise ScopeDeniedError(f"工作文件提交被链接重定向: {name}") from exc
            raise map_os_error(exc, operation="提交工作文件") from exc
        finally:
            if fd is not None:
                os.close(fd)
            if created and not committed:
                try:
                    os.unlink(temp, dir_fd=lot_fd)
                except FileNotFoundError:
                    pass
                except OSError:
                    pass
        try:
            final = os.stat(name, dir_fd=lot_fd, follow_symlinks=False)
        except OSError as exc:
            raise ScopeDeniedError(f"工作文件提交后不可验证: {name}") from exc
        if not stat_module.S_ISREG(final.st_mode) or final.st_nlink != 1:
            raise ScopeDeniedError(f"工作文件提交后不是常规文件: {name}")


def write_work_bytes_new(paths: ProjectPaths, lot_id: str, name: str, data: bytes) -> tuple[int, int]:
    """Publish a new 0600 work file without overwriting any existing name."""
    _validate_name(name)
    ensure_storage_quota(paths, lot_id, len(data))
    if windows_sqlite.is_windows():
        from core.storage.platform import windows_work

        return windows_work.publish_new(paths, lot_id, name, data).identity
    with open_work_lot_fds(paths, lot_id) as (_, lot_fd):
        temporary = f".tmp-{uuid.uuid4().hex}"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                     0o600, dir_fd=lot_fd)
        linked = False
        info = None
        try:
            info = os.fstat(fd)
            written = 0
            while written < len(data):
                count = os.write(fd, data[written:])
                if count <= 0:
                    raise OSError("work file write made no progress")
                written += count
            os.fsync(fd)
            try:
                os.link(temporary, name, src_dir_fd=lot_fd, dst_dir_fd=lot_fd, follow_symlinks=False)
            except FileExistsError as exc:
                raise InvalidInputError("工作文件目标已存在，禁止覆盖", field="name") from exc
            linked = True
            os.unlink(temporary, dir_fd=lot_fd)
            os.fsync(lot_fd)
            return info.st_dev, info.st_ino
        except BaseException:
            if linked and info is not None:
                try:
                    current = os.stat(name, dir_fd=lot_fd, follow_symlinks=False)
                    if (current.st_dev, current.st_ino) == (info.st_dev, info.st_ino):
                        os.unlink(name, dir_fd=lot_fd)
                except FileNotFoundError:
                    pass
            raise
        finally:
            os.close(fd)
            try:
                os.unlink(temporary, dir_fd=lot_fd)
            except FileNotFoundError:
                pass


def read_section_index(paths: ProjectPaths, lot_id: str) -> dict[str, str]:
    raw = read_work_bytes(paths, lot_id, "section_index.json")
    if raw is None:
        return {}
    import json

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    return {str(key): str(value) for key, value in payload.items()}


def write_section_index(paths: ProjectPaths, lot_id: str, mapping: dict[str, str]) -> None:
    import json

    payload = json.dumps(mapping, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    write_work_bytes_atomic(paths, lot_id, "section_index.json", payload)


def _validate_segment(name: str) -> None:
    _validate_name(name)


@contextmanager
def open_work_subdir_fds(paths: ProjectPaths, lot_id: str, segments: list[str]):
    """Open/create a trusted nested directory below ``02_work/<lot_id>``."""
    for segment in segments:
        _validate_segment(segment)
    fds: list[int] = []
    with open_work_lot_fds(paths, lot_id) as (_, lot_fd):
        current = lot_fd
        try:
            for segment in segments:
                current = _open_or_create_dir(current, segment, f"打开工作子目录 {segment}")
                fds.append(current)
            yield fds[-1] if fds else lot_fd
        finally:
            for fd in reversed(fds):
                try:
                    os.close(fd)
                except OSError:
                    pass


def read_work_nested_bytes(paths: ProjectPaths, lot_id: str, segments: list[str]) -> bytes | None:
    *dirs, name = segments
    _validate_segment(name)
    if windows_sqlite.is_windows():
        from core.storage.platform import windows_work

        return windows_work.read_work_nested_bytes(paths, lot_id, segments)
    try:
        with open_work_subdir_fds(paths, lot_id, dirs) as dir_fd:
            fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=dir_fd)
            try:
                info = os.fstat(fd)
                if not stat_module.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ScopeDeniedError(f"工作子目录文件必须是常规文件: {name}")
                chunks = []
                while True:
                    chunk = os.read(fd, 1024 * 1024)
                    if not chunk:
                        break
                    chunks.append(chunk)
                return b"".join(chunks)
            finally:
                os.close(fd)
    except FileNotFoundError:
        return None


def write_work_nested_bytes_atomic(
    paths: ProjectPaths, lot_id: str, segments: list[str], data: bytes,
) -> None:
    *dirs, name = segments
    _validate_segment(name)
    with open_work_subdir_fds(paths, lot_id, dirs) as dir_fd:
        existing = None
        try:
            existing = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        if existing is not None and (
            not stat_module.S_ISREG(existing.st_mode) or existing.st_nlink != 1
        ):
            raise ScopeDeniedError(f"工作子目录文件为软链/硬链，拒绝覆盖: {name}")
        temp = f".tmp-{uuid.uuid4().hex}"
        fd = os.open(
            temp,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=dir_fd,
        )
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.replace(temp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except BaseException:
            try:
                os.unlink(temp, dir_fd=dir_fd)
            except OSError:
                pass
            raise


def stat_and_hash_work_file(
    paths: ProjectPaths, lot_id: str, name: str, *, chunk_size: int = 1024 * 1024,
) -> tuple[Path, int, str]:
    """Verify a private work file via O_NOFOLLOW and hash it in constant memory."""
    import hashlib

    _validate_name(name)
    if chunk_size <= 0:
        raise InvalidInputError("分块大小非法", field="chunk_size")
    if windows_sqlite.is_windows():
        from core.storage.platform import windows_work

        return windows_work.stat_and_hash_work_file(paths, lot_id, name, chunk_size=chunk_size)
    with open_work_lot_fds(paths, lot_id) as (_, lot_fd):
        try:
            fd = os.open(
                name,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
                dir_fd=lot_fd,
            )
        except FileNotFoundError as exc:
            raise InvalidInputError("任务输入文件缺失或已被清理", code="TASK_INPUT_MISSING",
                                    field="file") from exc
        except OSError as exc:
            raise ScopeDeniedError(f"工作文件不允许符号链接: {name}") from exc
        try:
            info = os.fstat(fd)
            if not stat_module.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ScopeDeniedError(f"工作文件必须是常规文件且无硬链接: {name}")
            digest = hashlib.sha256()
            size = 0
            while True:
                chunk = os.read(fd, chunk_size)
                if not chunk:
                    break
                size += len(chunk)
                digest.update(chunk)
            return paths.work_lot(lot_id) / name, size, digest.hexdigest()
        finally:
            os.close(fd)


def copy_work_file_atomic(
    paths: ProjectPaths, lot_id: str, src_path: str | Path, dest_name: str,
    *, chunk_size: int = 1024 * 1024,
) -> int:
    """Chunk-copy a regular source file into a 0600 work file with atomic replace."""
    from pathlib import Path

    _validate_name(dest_name)
    if chunk_size <= 0:
        raise InvalidInputError("分块大小非法", field="chunk_size")
    source = Path(src_path)
    with open_work_lot_fds(paths, lot_id) as (_, lot_fd):
        try:
            src_fd = os.open(
                source,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
            )
        except OSError as exc:
            raise ScopeDeniedError("源工作文件不可读取或路径不安全") from exc
        temp = f".cp-{uuid.uuid4().hex}"
        dst_fd = -1
        created = False
        committed = False
        try:
            src_info = os.fstat(src_fd)
            if not stat_module.S_ISREG(src_info.st_mode) or src_info.st_nlink != 1:
                raise ScopeDeniedError("源工作文件必须是常规文件且无硬链接")
            ensure_storage_quota(paths, lot_id, int(src_info.st_size))
            dst_fd = os.open(
                temp,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
                dir_fd=lot_fd,
            )
            created = True
            if os.name != "nt":
                os.fchmod(dst_fd, 0o600)
            total = 0
            while True:
                chunk = os.read(src_fd, chunk_size)
                if not chunk:
                    break
                offset = 0
                while offset < len(chunk):
                    written = os.write(dst_fd, chunk[offset:])
                    if written <= 0:
                        raise OSError("work file copy made no progress")
                    offset += written
                total += len(chunk)
            os.fsync(dst_fd)
            os.close(dst_fd)
            dst_fd = -1
            existing = None
            try:
                existing = os.stat(dest_name, dir_fd=lot_fd, follow_symlinks=False)
            except FileNotFoundError:
                existing = None
            if existing is not None and (
                not stat_module.S_ISREG(existing.st_mode) or existing.st_nlink != 1
            ):
                raise ScopeDeniedError(f"工作文件目标不安全: {dest_name}")
            os.replace(temp, dest_name, src_dir_fd=lot_fd, dst_dir_fd=lot_fd)
            committed = True
            return total
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                raise ScopeDeniedError("工作文件复制被链接重定向") from exc
            raise map_os_error(exc, operation="复制工作文件") from exc
        finally:
            try:
                os.close(src_fd)
            except OSError:
                pass
            if dst_fd >= 0:
                try:
                    os.close(dst_fd)
                except OSError:
                    pass
            if created and not committed:
                try:
                    os.unlink(temp, dir_fd=lot_fd)
                except OSError:
                    pass
