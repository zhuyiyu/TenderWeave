"""Safe export writer restricted to `03_outputs/<lot_id>/`.

The writer never reuses a caller-supplied absolute path for opening.  It
resolves/validates the requested path, walks from the lot output directory with
`O_NOFOLLOW`, creates missing sub-directories, and commits the final file with
`O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW` so existing files, symlinks and hard
links can never be overwritten.
"""

from __future__ import annotations

import errno
import os
import stat as stat_module
from pathlib import Path, PurePosixPath

from core.errors import InvalidInputError, ScopeDeniedError, map_os_error
from core.storage.db import ProjectPaths, open_project_dir_fd
from core.storage.platform import windows_sqlite

_O_DIR = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_O_FILE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)


def _strip_lot_prefix(lot_id: str, parts: tuple[str, ...]) -> tuple[str, ...]:
    if parts and parts[0] == "03_outputs":
        if len(parts) < 3 or parts[1] != lot_id:
            raise ScopeDeniedError("导出路径必须位于当前标包的 03_outputs/<lot_id>/ 内")
        return parts[2:]
    return parts


def resolve_output_relative(paths: ProjectPaths, lot_id: str, out_path: str) -> str:
    if not out_path or "\x00" in out_path or "\\" in out_path:
        raise InvalidInputError("导出路径为空或含非法字符", field="out")
    try:
        raw = Path(out_path).expanduser()
        if raw.is_absolute():
            if raw.is_symlink():
                raise ScopeDeniedError("导出路径不允许符号链接", field="out")
            outputs_root = paths.outputs_lot(lot_id)
            try:
                relative = raw.relative_to(outputs_root)
            except ValueError as exc:
                raise ScopeDeniedError(
                    "导出路径逃逸当前标包 03_outputs/<lot_id>/", field="out"
                ) from exc
            parts = relative.parts
            if any(part in {"", ".", ".."} for part in parts):
                raise ScopeDeniedError("导出路径不允许 . / .. 或空组件", field="out")
        else:
            pure = PurePosixPath(out_path)
            if pure.is_absolute():
                raise ScopeDeniedError("导出路径不允许绝对路径", field="out")
            parts = pure.parts
            if any(part in {"", ".", ".."} for part in parts):
                raise ScopeDeniedError("导出路径不允许 . / .. 或空组件", field="out")
            if parts and parts[0] == "01_originals":
                raise ScopeDeniedError("导出路径不得指向 01_originals/", field="out")
            parts = _strip_lot_prefix(lot_id, parts)
    except OSError as exc:
        raise map_os_error(exc, operation="解析导出路径", field="out") from exc
    if not parts:
        raise InvalidInputError("导出路径缺少文件名", field="out")
    if parts[0] == "01_originals":
        raise ScopeDeniedError("导出路径不得指向 01_originals/", field="out")
    if windows_sqlite.is_windows():
        for part in parts:
            windows_sqlite.validate_component(part, field="out")
    return "/".join(parts)


def write_lot_bytes(
    paths: ProjectPaths, lot_id: str, out_path: str, data: bytes
) -> str:
    relative = resolve_output_relative(paths, lot_id, out_path)
    if windows_sqlite.is_windows():
        from core.storage.platform import windows_work

        windows_work.write_lot_file(paths, "03_outputs", lot_id, relative, data)
        return f"03_outputs/{lot_id}/{relative}"
    parts = PurePosixPath(relative).parts
    project_fd = None
    outputs_fd = None
    lot_fd = None
    dir_fd = None
    try:
        project_fd = open_project_dir_fd(paths)
        outputs_fd = _open_or_create_dir(project_fd, "03_outputs", "打开 03_outputs/")
        lot_fd = _open_or_create_dir(outputs_fd, lot_id, "打开标包输出目录")
        dir_fd = lot_fd
        for component in parts[:-1]:
            next_fd = _open_or_create_dir(dir_fd, component, "打开导出子目录")
            if dir_fd != lot_fd:
                os.close(dir_fd)
            dir_fd = next_fd
        try:
            file_fd = os.open(parts[-1], _O_FILE, 0o600, dir_fd=dir_fd)
        except FileExistsError as exc:
            raise InvalidInputError("导出目标已存在，禁止覆盖", field="out") from exc
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ScopeDeniedError("导出目标为符号链接，已拒绝", field="out") from exc
            raise map_os_error(exc, operation="创建导出文件", field="out") from exc
        try:
            stat_result = os.fstat(file_fd)
            if not stat_module.S_ISREG(stat_result.st_mode):
                raise ScopeDeniedError("导出目标不是常规文件", field="out")
            if stat_result.st_nlink != 1:
                raise ScopeDeniedError("导出目标存在硬链接，已拒绝", field="out")
            written = 0
            while written < len(data):
                written += os.write(file_fd, data[written:])
            os.fsync(file_fd)
        except BaseException:
            # This call created the file exclusively.  Remove a partial write
            # only while the directory entry still identifies that inode.
            try:
                current = os.stat(parts[-1], dir_fd=dir_fd, follow_symlinks=False)
                created = os.fstat(file_fd)
                if (current.st_dev, current.st_ino) == (created.st_dev, created.st_ino):
                    os.unlink(parts[-1], dir_fd=dir_fd)
            except FileNotFoundError:
                pass
            raise
        finally:
            os.close(file_fd)
    finally:
        if dir_fd is not None and dir_fd != lot_fd:
            os.close(dir_fd)
        if lot_fd is not None:
            os.close(lot_fd)
        if outputs_fd is not None:
            os.close(outputs_fd)
        if project_fd is not None:
            os.close(project_fd)
    return f"03_outputs/{lot_id}/{relative}"


def _open_or_create_dir(parent_fd: int, name: str, operation: str) -> int:
    try:
        return os.open(name, _O_DIR, dir_fd=parent_fd)
    except FileNotFoundError:
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
        except OSError as exc:
            raise map_os_error(exc, operation=f"{operation}（创建）", field="out") from exc
        try:
            return os.open(name, _O_DIR, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                raise ScopeDeniedError("导出目录为符号链接或非目录，已拒绝", field="out") from exc
            raise map_os_error(exc, operation=operation, field="out") from exc
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise ScopeDeniedError("导出目录为符号链接或非目录，已拒绝", field="out") from exc
        raise map_os_error(exc, operation=operation, field="out") from exc


def write_lot_text(
    paths: ProjectPaths, lot_id: str, out_path: str, text: str
) -> str:
    return write_lot_bytes(paths, lot_id, out_path, text.encode("utf-8"))


def read_lot_bytes(paths: ProjectPaths, lot_id: str, relative_path: str) -> bytes:
    """Read a regular artifact from 03_outputs/<lot_id>/ with no symlink escape."""
    relative = resolve_output_relative(paths, lot_id, relative_path)
    if windows_sqlite.is_windows():
        from core.storage.platform import windows_work

        return windows_work.read_lot_file(paths, "03_outputs", lot_id, relative)
    parts = PurePosixPath(relative).parts
    project_fd = open_project_dir_fd(paths)
    outputs_fd = None
    lot_fd = None
    dir_fd = None
    try:
        outputs_fd = _open_or_create_dir(project_fd, "03_outputs", "打开 03_outputs/")
        lot_fd = _open_or_create_dir(outputs_fd, lot_id, "打开标包输出目录")
        dir_fd = lot_fd
        for component in parts[:-1]:
            next_fd = _open_or_create_dir(dir_fd, component, "打开导出子目录")
            if dir_fd != lot_fd:
                os.close(dir_fd)
            dir_fd = next_fd
        fd = os.open(
            parts[-1],
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
            dir_fd=dir_fd,
        )
        try:
            info = os.fstat(fd)
            if not stat_module.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ScopeDeniedError("产物必须是常规文件且无硬链接", field="out")
            chunks: list[bytes] = []
            while True:
                chunk = os.read(fd, 1024 * 1024)
                if not chunk:
                    break
                chunks.append(chunk)
            return b"".join(chunks)
        finally:
            os.close(fd)
    finally:
        if dir_fd is not None and dir_fd != lot_fd:
            os.close(dir_fd)
        if lot_fd is not None:
            os.close(lot_fd)
        if outputs_fd is not None:
            os.close(outputs_fd)
        os.close(project_fd)


def write_lot_artifact_bytes(paths: ProjectPaths, lot_id: str, out_path: str, data: bytes) -> str:
    """Write a Phase 2b artifact under trusted ``05_artifacts/<lot_id>/``."""
    relative = resolve_output_relative(paths, lot_id, out_path)
    if windows_sqlite.is_windows():
        from core.storage.platform import windows_work

        windows_work.write_lot_file(paths, "05_artifacts", lot_id, relative, data)
        return f"05_artifacts/{lot_id}/{relative}"
    parts = PurePosixPath(relative).parts
    project_fd = None
    base_fd = None
    lot_fd = None
    dir_fd = None
    try:
        project_fd = open_project_dir_fd(paths)
        base_fd = _open_or_create_dir(project_fd, "05_artifacts", "打开 05_artifacts/")
        lot_fd = _open_or_create_dir(base_fd, lot_id, "打开标包产物目录")
        dir_fd = lot_fd
        for component in parts[:-1]:
            next_fd = _open_or_create_dir(dir_fd, component, "打开产物子目录")
            if dir_fd != lot_fd:
                os.close(dir_fd)
            dir_fd = next_fd
        try:
            file_fd = os.open(parts[-1], _O_FILE, 0o600, dir_fd=dir_fd)
        except FileExistsError as exc:
            raise InvalidInputError("产物目标已存在，禁止覆盖", field="out") from exc
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ScopeDeniedError("产物目标为符号链接，已拒绝", field="out") from exc
            raise map_os_error(exc, operation="写入产物", field="out") from exc
        try:
            view = memoryview(data)
            while view:
                written = os.write(file_fd, view)
                view = view[written:]
            os.fsync(file_fd)
        finally:
            os.close(file_fd)
        return f"05_artifacts/{lot_id}/{relative}"
    finally:
        if dir_fd is not None and dir_fd != lot_fd:
            os.close(dir_fd)
        if lot_fd is not None:
            os.close(lot_fd)
        if base_fd is not None:
            os.close(base_fd)
        if project_fd is not None:
            os.close(project_fd)


def read_lot_artifact_bytes(paths: ProjectPaths, lot_id: str, relative_path: str) -> bytes:
    relative = resolve_output_relative(paths, lot_id, relative_path)
    if windows_sqlite.is_windows():
        from core.storage.platform import windows_work

        return windows_work.read_lot_file(paths, "05_artifacts", lot_id, relative)
    parts = PurePosixPath(relative).parts
    project_fd = open_project_dir_fd(paths)
    base_fd = None
    lot_fd = None
    dir_fd = None
    try:
        base_fd = _open_or_create_dir(project_fd, "05_artifacts", "打开 05_artifacts/")
        lot_fd = _open_or_create_dir(base_fd, lot_id, "打开标包产物目录")
        dir_fd = lot_fd
        for component in parts[:-1]:
            next_fd = _open_or_create_dir(dir_fd, component, "打开产物子目录")
            if dir_fd != lot_fd:
                os.close(dir_fd)
            dir_fd = next_fd
        fd = os.open(parts[-1], os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=dir_fd)
        try:
            info = os.fstat(fd)
            if not stat_module.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ScopeDeniedError("产物必须是常规文件且无硬链接", field="out")
            chunks = []
            while True:
                chunk = os.read(fd, 1024 * 1024)
                if not chunk:
                    break
                chunks.append(chunk)
            return b"".join(chunks)
        finally:
            os.close(fd)
    finally:
        if dir_fd is not None and dir_fd != lot_fd:
            os.close(dir_fd)
        if lot_fd is not None:
            os.close(lot_fd)
        if base_fd is not None:
            os.close(base_fd)
        os.close(project_fd)
