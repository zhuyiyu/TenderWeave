"""Handle-bound Windows lot-file store for ``02_work``, ``03_outputs`` and ``05_artifacts``.

The project/root chain, project directory, base directory, lot directory and any
nested sub-directory are opened as pinned handles without delete sharing.  New
files are created exclusively as private temp files whose real identity is
recorded from the handle, written and flushed through that same handle, and
published with a source-handle rename to a full extended target path built from
the validated pinned directory-handle chain (``RootDirectory=NULL``,
``ReplaceIfExists=FALSE``).  Same-name conflicts leave both the existing target
and the owned temp file intact.  Reads stream through a verified read-only
handle (reparse/hardlink/private-ACL checks plus pinned-ancestor revalidation);
missing reads create no files or directories.

Work-file ownership records are issued only by ``publish_new`` and bind the
recorded scope identities, target name, file identity and an opaque owner token.
Deletion requires a matching ownership record and is executed through a single
handle opened with ``DELETE|FILE_READ_ATTRIBUTES|READ_CONTROL`` that is
verified (identity, ACL, reparse/hardlink checks) before marking it for delete
on that same handle.  No path-based delete or check-then-overwrite exists.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from core.errors import InvalidInputError, ScopeDeniedError
from core.storage.platform import windows_settings, windows_sqlite

_LOGGER = logging.getLogger(__name__)
_FileIdentity = tuple[int, int]
_OUTPUT_BASES = frozenset({"03_outputs", "05_artifacts"})
_COMPAT_READ_LIMIT = 16 * 1024 * 1024
_READ_CHUNK = 1024 * 1024


@dataclass(frozen=True)
class OwnedWorkFile:
    project_id: str
    lot_id: str
    name: str
    identity: _FileIdentity
    scope_identities: tuple[_FileIdentity, ...]
    owner_token: str


_OWNED_LOCK = threading.Lock()
_OWNED_FILES: dict[str, OwnedWorkFile] = {}


def _register_owned(record: OwnedWorkFile) -> None:
    with _OWNED_LOCK:
        _OWNED_FILES[record.owner_token] = record


def _claim_owned(record: OwnedWorkFile) -> bool:
    with _OWNED_LOCK:
        return _OWNED_FILES.get(record.owner_token) == record


def _forget_owned(record: OwnedWorkFile) -> None:
    with _OWNED_LOCK:
        if _OWNED_FILES.get(record.owner_token) == record:
            del _OWNED_FILES[record.owner_token]


class _WorkScope:
    def __init__(self, native: Any, raw_root: Path, root_chain: list[int], lot_path: Path) -> None:
        self.native = native
        self.lot_path = lot_path
        self.lot_handle = 0
        self.lot_exists = False
        self.handles = list(root_chain)
        self._dirs: list[tuple[Path, int, _FileIdentity, bool]] = []
        prefixes = windows_sqlite._prefix_paths(raw_root)
        if len(prefixes) != len(root_chain):
            raise ScopeDeniedError("项目根目录守卫句柄数量不一致", field="path")
        for path, handle in zip(prefixes, root_chain, strict=True):
            self._dirs.append((path, handle, windows_sqlite._meta(native, handle, directory=True), False))
        self._closed = False

    def open_dir(self, path: Path, *, create: bool, label: str, required: bool = False) -> int | None:
        native = self.native
        try:
            handle = windows_sqlite._open_dir(native, path, label=label)
            created = False
        except FileNotFoundError:
            if not create:
                if required:
                    raise ScopeDeniedError(f"{label}不存在", field="path") from None
                return None
            created = windows_sqlite._create_dir_native(native, path)
            try:
                handle = windows_sqlite._open_dir(native, path, label=label)
            except FileNotFoundError as exc:
                raise ScopeDeniedError(f"{label}创建后不可见", field="path") from exc
        try:
            windows_sqlite._check_acl(native, handle, require_protected=created, label=label)
            identity = windows_sqlite._meta(native, handle, directory=True)
        except BaseException:
            native.close(handle)
            raise
        self.handles.append(handle)
        self._dirs.append((path, handle, identity, True))
        return handle

    def open_subdirs(self, parts: tuple[str, ...], *, create: bool, label: str, field: str = "name") -> int | None:
        if not self.lot_exists:
            return None
        current_handle, current_path = self.lot_handle, self.lot_path
        for part in parts:
            windows_sqlite.validate_component(part, field=field)
            current_path = current_path / part
            handle = self.open_dir(current_path, create=create, label=label)
            if handle is None:
                return None
            current_handle = handle
        return current_handle

    def revalidate(self) -> None:
        native = self.native
        for _path, handle, identity, check_acl in self._dirs:
            if windows_sqlite._meta(native, handle, directory=True) != identity:
                raise ScopeDeniedError("工作目录守卫句柄身份发生变化", field="path")
            if check_acl:
                windows_sqlite._check_acl(native, handle, require_protected=False, label="工作目录")

    def scope_identities(self) -> tuple[_FileIdentity, ...]:
        return tuple(identity for _path, _handle, identity, _acl in self._dirs)

    def extended_target_path(self, name: str, *, directory: Path | None = None) -> Path:
        windows_sqlite.validate_component(name, field="name")
        paths = [path for path, _handle, _identity, _acl in self._dirs]
        parent = self.lot_path if directory is None else directory
        if not paths or paths[-1] != parent:
            raise ScopeDeniedError("工作目录路径链与固定句柄不一致", field="path")
        for ancestor, child in zip(paths[:-1], paths[1:], strict=True):
            if child.parent != ancestor:
                raise ScopeDeniedError("工作目录路径链不连续", field="path")
        target = parent / name
        if target.parent != parent or not target.is_absolute():
            raise ScopeDeniedError("工作文件目标路径不完整", field="name")
        return target

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        handles, self.handles = self.handles, []
        windows_settings._close_owned_handles(self.native, handles)


@contextmanager
def _lot_scope(paths: Any, base_name: str, lot_id: str, *, create: bool, label: str) -> Iterator[_WorkScope]:
    windows_sqlite.validate_component(lot_id, field="lot_id")
    if base_name != "02_work" and base_name not in _OUTPUT_BASES:
        raise ScopeDeniedError("不支持的标包存储目录", field="path")
    raw_root, root, project = windows_sqlite._layout(paths)
    native = windows_sqlite._native()
    try:
        chain = windows_sqlite._open_root_chain_handles(native, raw_root, root, create=create)
    except FileNotFoundError as exc:
        raise ScopeDeniedError("项目根目录不存在", field="path") from exc
    try:
        scope = _WorkScope(native, raw_root, chain, project / base_name / lot_id)
    except BaseException:
        windows_sqlite._close_all(native, chain)
        raise
    try:
        scope.open_dir(project, create=create, label="项目目录", required=True)
        if scope.open_dir(project / base_name, create=create, label=base_name) is not None:
            lot_handle = scope.open_dir(project / base_name / lot_id, create=create, label=label)
            if lot_handle is not None:
                scope.lot_handle = lot_handle
                scope.lot_exists = True
        yield scope
    finally:
        scope.close()


def _delete_owned_handle(native: Any, handle: int, identity: _FileIdentity) -> None:
    if windows_sqlite._meta(native, handle, directory=False) != identity:
        raise ScopeDeniedError("工作临时文件身份发生变化，拒绝删除", field="name")
    windows_sqlite._check_acl(native, handle, require_protected=False, label="工作临时文件")
    native.delete_handle(handle)


def publish_new(paths: Any, lot_id: str, name: str, data: bytes) -> OwnedWorkFile:
    """Create, flush and atomically publish a new private work file without overwrite."""
    windows_sqlite.validate_component(name, field="name")
    with _lot_scope(paths, "02_work", lot_id, create=True, label="标包工作目录") as scope:
        native = scope.native
        temp_name = f".tmp-{uuid.uuid4().hex}"
        temp_path = scope.lot_path / temp_name
        try:
            handle = native.create_file(temp_path, write=True, create_new=True, delete_access=True)
        except FileExistsError as exc:
            if not windows_sqlite._is_already_exists(exc):
                raise ScopeDeniedError("工作文件临时文件创建竞态错误不可识别", field="name") from exc
            raise InvalidInputError("工作文件临时名冲突，拒绝覆盖已存在目录项", field="name") from exc
        except OSError as exc:
            raise ScopeDeniedError("工作文件临时文件不可安全创建", field="name") from exc
        temp_identity: _FileIdentity | None = None
        published = False
        preserve_temp = False
        try:
            temp_identity = windows_sqlite._meta(native, handle, directory=False)
            windows_sqlite._check_acl(native, handle, require_protected=True, label=name)
            try:
                native.write_handle(handle, data)
                native.flush(handle)
            except OSError as exc:
                raise ScopeDeniedError("工作文件写入失败", field="name") from exc
            if windows_sqlite._meta(native, handle, directory=False) != temp_identity:
                raise ScopeDeniedError("工作文件临时句柄身份发生变化", field="name")
            scope.revalidate()
            if not scope.lot_handle:
                raise ScopeDeniedError("标包工作目录未固定", field="path")
            try:
                native.rename_handle(handle, scope.extended_target_path(name), replace=False)
            except FileExistsError as exc:
                if not windows_sqlite._is_already_exists(exc):
                    raise ScopeDeniedError("工作文件发布冲突错误不可识别", field="name") from exc
                preserve_temp = True
                raise InvalidInputError("工作文件目标已存在，禁止覆盖", field="name") from exc
            except OSError as exc:
                raise ScopeDeniedError("工作文件原子发布失败", field="name") from exc
            published = True
            if windows_sqlite._meta(native, handle, directory=False) != temp_identity:
                raise ScopeDeniedError("工作文件发布后句柄身份不一致", field="name")
            record = OwnedWorkFile(
                project_id=paths.project_id,
                lot_id=lot_id,
                name=name,
                identity=temp_identity,
                scope_identities=scope.scope_identities(),
                owner_token=uuid.uuid4().hex,
            )
            _register_owned(record)
            return record
        except BaseException:
            if not published and not preserve_temp and temp_identity is not None:
                try:
                    _delete_owned_handle(native, handle, temp_identity)
                except Exception as cleanup_exc:
                    _LOGGER.warning(
                        "windows work temp cleanup refused (%s: %s)", type(cleanup_exc).__name__, cleanup_exc
                    )
            raise
        finally:
            native.close(handle)


def delete_owned_file(paths: Any, record: OwnedWorkFile) -> bool:
    """Delete only a file whose ownership record, scope and handle identity all match."""
    if not isinstance(record, OwnedWorkFile) or not _claim_owned(record):
        raise ScopeDeniedError("无法证明工作文件归属，拒绝删除", field="name")
    windows_sqlite.validate_component(record.name, field="name")
    if record.project_id != paths.project_id:
        raise ScopeDeniedError("工作文件归属项目不一致，拒绝删除", field="name")
    with _lot_scope(paths, "02_work", record.lot_id, create=False, label="标包工作目录") as scope:
        if not scope.lot_exists:
            return False
        if scope.scope_identities() != record.scope_identities:
            raise ScopeDeniedError("工作文件作用域身份不一致，拒绝删除", field="name")
        native = scope.native
        target = scope.lot_path / record.name
        try:
            handle = native.create_file(target, write=False, create_new=False, attributes_only=True, delete_access=True)
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise ScopeDeniedError("工作文件删除句柄不可安全打开", field="name") from exc
        try:
            if windows_sqlite._meta(native, handle, directory=False) != record.identity:
                raise ScopeDeniedError("工作文件身份不一致，拒绝删除", field="name")
            windows_sqlite._check_acl(native, handle, require_protected=False, label=record.name)
            try:
                native.delete_handle(handle)
            except OSError as exc:
                raise ScopeDeniedError("工作文件删除失败", field="name") from exc
            _forget_owned(record)
        finally:
            native.close(handle)
    return True


def _iter_handle_chunks(native: Any, handle: int, chunk_size: int) -> Iterator[bytes]:
    reader = getattr(native, "read_handle_chunk", None)
    if reader is not None:
        while True:
            chunk = reader(handle, chunk_size)
            if not chunk:
                return
            yield chunk
    data = native.read_handle(handle, _COMPAT_READ_LIMIT)
    for offset in range(0, len(data), chunk_size):
        yield data[offset : offset + chunk_size]


def _read_all(native: Any, handle: int) -> bytes:
    return b"".join(_iter_handle_chunks(native, handle, _READ_CHUNK))


def _open_guarded_file(scope: _WorkScope, path: Path, label: str, *, field: str = "name") -> tuple[int, _FileIdentity]:
    native = scope.native
    try:
        handle = native.create_file(path, write=False, create_new=False)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ScopeDeniedError(f"{label} 不可安全打开或为链接", field=field) from exc
    try:
        identity = windows_sqlite._meta(native, handle, directory=False)
        windows_sqlite._check_acl(native, handle, require_protected=False, label=label)
        scope.revalidate()
        if windows_sqlite._probe_file(native, path, label, require_protected=False) != identity:
            raise ScopeDeniedError(f"{label} 目录项身份发生变化或被替换", field=field)
        return handle, identity
    except BaseException:
        native.close(handle)
        raise


def read_work_bytes(paths: Any, lot_id: str, name: str) -> bytes | None:
    """Read an existing work file through a verified handle; missing reads do not write."""
    windows_sqlite.validate_component(name, field="name")
    with _lot_scope(paths, "02_work", lot_id, create=False, label="标包工作目录") as scope:
        if not scope.lot_exists:
            return None
        try:
            handle, _identity = _open_guarded_file(scope, scope.lot_path / name, name)
        except FileNotFoundError:
            return None
        try:
            try:
                return _read_all(scope.native, handle)
            except OSError as exc:
                raise ScopeDeniedError("工作文件读取失败", field="name") from exc
        finally:
            scope.native.close(handle)


def read_work_nested_bytes(paths: Any, lot_id: str, segments: list[str]) -> bytes | None:
    """Read an existing nested work file through pinned directory handles."""
    *dirs, name = segments
    windows_sqlite.validate_component(name, field="name")
    for segment in dirs:
        windows_sqlite.validate_component(segment, field="name")
    with _lot_scope(paths, "02_work", lot_id, create=False, label="标包工作目录") as scope:
        if scope.open_subdirs(tuple(dirs), create=False, label="工作子目录") is None:
            return None
        try:
            handle, _identity = _open_guarded_file(scope, scope.lot_path.joinpath(*dirs, name), name)
        except FileNotFoundError:
            return None
        try:
            try:
                return _read_all(scope.native, handle)
            except OSError as exc:
                raise ScopeDeniedError("工作子目录文件读取失败", field="name") from exc
        finally:
            scope.native.close(handle)


def stat_and_hash_work_file(
    paths: Any, lot_id: str, name: str, *, chunk_size: int = _READ_CHUNK
) -> tuple[Path, int, str]:
    """Verify and hash an existing work file in constant memory via handle chunks."""
    if chunk_size <= 0:
        raise InvalidInputError("分块大小非法", field="chunk_size")
    windows_sqlite.validate_component(name, field="name")
    with _lot_scope(paths, "02_work", lot_id, create=False, label="标包工作目录") as scope:
        if not scope.lot_exists:
            raise InvalidInputError("任务输入文件缺失或已被清理", code="TASK_INPUT_MISSING", field="file")
        try:
            handle, _identity = _open_guarded_file(scope, scope.lot_path / name, name)
        except FileNotFoundError as exc:
            raise InvalidInputError("任务输入文件缺失或已被清理", code="TASK_INPUT_MISSING", field="file") from exc
        try:
            digest = hashlib.sha256()
            size = 0
            try:
                for chunk in _iter_handle_chunks(scope.native, handle, chunk_size):
                    size += len(chunk)
                    digest.update(chunk)
            except OSError as exc:
                raise ScopeDeniedError("工作文件读取失败", field="name") from exc
            return paths.work_lot(lot_id) / name, size, digest.hexdigest()
        finally:
            scope.native.close(handle)


def _output_parts(relative: str) -> tuple[str, ...]:
    parts = PurePosixPath(relative).parts
    if not parts:
        raise InvalidInputError("导出路径缺少文件名", field="out")
    for part in parts:
        windows_sqlite.validate_component(part, field="out")
    return parts


def _output_kind(base_name: str) -> str:
    if base_name not in _OUTPUT_BASES:
        raise ScopeDeniedError("不支持的标包输出目录", field="path")
    return "产物" if base_name == "05_artifacts" else "导出"


def write_lot_file(paths: Any, base_name: str, lot_id: str, relative: str, data: bytes) -> None:
    """Atomically publish a new private output/artifact file without overwrite."""
    kind = _output_kind(base_name)
    parts = _output_parts(relative)
    with _lot_scope(paths, base_name, lot_id, create=True, label=f"标包{kind}目录") as scope:
        native = scope.native
        dir_handle = scope.open_subdirs(parts[:-1], create=True, label=f"{kind}子目录", field="out")
        if dir_handle is None or not scope.lot_exists:
            raise ScopeDeniedError(f"{kind}目录未固定", field="path")
        target_dir = scope.lot_path.joinpath(*parts[:-1])
        temp_path = target_dir / f".tmp-{uuid.uuid4().hex}"
        try:
            handle = native.create_file(temp_path, write=True, create_new=True, delete_access=True)
        except FileExistsError as exc:
            if not windows_sqlite._is_already_exists(exc):
                raise ScopeDeniedError(f"{kind}临时文件创建竞态错误不可识别", field="out") from exc
            raise InvalidInputError(f"{kind}临时文件重名，拒绝覆盖已存在目录项", field="out") from exc
        except OSError as exc:
            raise ScopeDeniedError(f"{kind}临时文件不可安全创建", field="out") from exc
        temp_identity: _FileIdentity | None = None
        published = False
        try:
            temp_identity = windows_sqlite._meta(native, handle, directory=False)
            windows_sqlite._check_acl(native, handle, require_protected=True, label=parts[-1])
            try:
                native.write_handle(handle, data)
                native.flush(handle)
            except OSError as exc:
                raise ScopeDeniedError(f"{kind}文件写入失败", field="out") from exc
            if windows_sqlite._meta(native, handle, directory=False) != temp_identity:
                raise ScopeDeniedError(f"{kind}临时句柄身份发生变化", field="out")
            scope.revalidate()
            try:
                native.rename_handle(handle, scope.extended_target_path(parts[-1], directory=target_dir), replace=False)
            except FileExistsError as exc:
                if not windows_sqlite._is_already_exists(exc):
                    raise ScopeDeniedError(f"{kind}发布冲突错误不可识别", field="out") from exc
                raise InvalidInputError(f"{kind}目标已存在，禁止覆盖", field="out") from exc
            except OSError as exc:
                raise ScopeDeniedError(f"{kind}文件原子发布失败", field="out") from exc
            published = True
            if windows_sqlite._meta(native, handle, directory=False) != temp_identity:
                raise ScopeDeniedError(f"{kind}发布后句柄身份不一致", field="out")
        except BaseException:
            if not published and temp_identity is not None:
                try:
                    _delete_owned_handle(native, handle, temp_identity)
                except Exception as cleanup_exc:
                    _LOGGER.warning(
                        "windows %s temp cleanup refused (%s: %s)",
                        kind,
                        type(cleanup_exc).__name__,
                        cleanup_exc,
                    )
            raise
        finally:
            native.close(handle)


def read_lot_file(paths: Any, base_name: str, lot_id: str, relative: str) -> bytes:
    """Read an existing output/artifact file via pinned handles; missing reads do not write."""
    kind = _output_kind(base_name)
    parts = _output_parts(relative)
    with _lot_scope(paths, base_name, lot_id, create=False, label=f"标包{kind}目录") as scope:
        if not scope.lot_exists:
            raise FileNotFoundError(f"{kind}目录不存在")
        if scope.open_subdirs(parts[:-1], create=False, label=f"{kind}子目录", field="out") is None:
            raise FileNotFoundError(f"{kind}目录不存在")
        handle, _identity = _open_guarded_file(scope, scope.lot_path.joinpath(*parts), parts[-1], field="out")
        try:
            try:
                return _read_all(scope.native, handle)
            except OSError as exc:
                raise ScopeDeniedError(f"{kind}文件读取失败", field="out") from exc
        finally:
            scope.native.close(handle)
