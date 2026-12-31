"""Handle-bound Windows private SQLite/file stores (settings, assets, style).

Reuses ``windows_sqlite`` private-root/directory verification and handle-bound
ACL/path checks.  No POSIX dir_fd/O_NOFOLLOW/renameat2 behavior is emulated by
path-only opens: the root and private-directory handles stay pinned for the
whole transaction, and every file handle is revalidated against its directory
entry.
"""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from core.errors import ScopeDeniedError
from core.storage.platform import windows_sqlite

_SETTINGS_DIR = ".settings"
_MASTER_KEY = "master.key"
_SHARE_READ = 0x1
_TEMP_CREATE_ATTEMPTS = 4
_MAX_PRIVATE_FILE_BYTES = 512 * 1024 * 1024


def _native() -> Any:
    return windows_sqlite._native()


class _PrivateFile:
    def __init__(self, native: Any, path: Path, name: str, handle: int, identity: tuple[int, int]) -> None:
        self.native = native
        self.path = path
        self.name = name
        self.handle = handle
        self.identity = identity
        self.handle_closed = False

    def close(self) -> None:
        if not self.handle_closed:
            self.handle_closed = True
            self.native.close(self.handle)

    def flush(self) -> None:
        self.native.flush(self.handle)

    def write(self, data: bytes) -> None:
        self.native.write_handle(self.handle, data)

    def read(self, max_bytes: int) -> bytes:
        return self.native.read_handle(self.handle, max_bytes)


def _open_file(
    native: Any,
    path: Path,
    name: str,
    *,
    write: bool,
    create_new: bool = False,
    share_read_only: bool = False,
) -> _PrivateFile:
    windows_sqlite.validate_component(name)
    if create_new and not write:
        raise ScopeDeniedError("只读守卫不能创建文件")
    handle, fresh = 0, False
    try:
        if create_new:
            try:
                handle = native.create_file(path, write=True, create_new=True)
                fresh = True
            except FileExistsError as exc:
                if not windows_sqlite._is_already_exists(exc):
                    raise ScopeDeniedError(f"{name} 独占创建竞态错误不可识别") from exc
                raise
        else:
            try:
                handle = native.create_file(
                    path,
                    write=write,
                    create_new=False,
                    allow_delete_share=False,
                    share_mode=_SHARE_READ if share_read_only else None,
                )
            except FileNotFoundError:
                raise
            except OSError as exc:
                raise ScopeDeniedError(f"{name} 不可安全打开或为链接") from exc
        identity = windows_sqlite._meta(native, handle, directory=False)
        windows_sqlite._check_acl(native, handle, require_protected=fresh, label=name)
        return _PrivateFile(native, path, name, handle, identity)
    except BaseException:
        if handle:
            native.close(handle)
        raise


def _verify_file(native: Any, guard: _PrivateFile, *, share_read_only: bool) -> None:
    if windows_sqlite._meta(native, guard.handle, directory=False) != guard.identity:
        raise ScopeDeniedError(f"{guard.name} 守卫句柄身份发生变化")
    windows_sqlite._check_acl(native, guard.handle, require_protected=False, label=guard.name)
    probed = windows_sqlite._probe_file(
        native,
        guard.path,
        guard.name,
        require_protected=False,
        share_read_only=share_read_only,
    )
    if probed != guard.identity:
        raise ScopeDeniedError(f"{guard.name} 目录项身份发生变化或被替换")


class _PrivateDirectory:
    def __init__(
        self,
        native: Any,
        raw_root: Path,
        resolved_root: Path,
        chain_handles: list[int],
        root_identity: tuple[int, int],
        dir_handle: int,
        dir_identity: tuple[int, int],
        *,
        directory_name: str = _SETTINGS_DIR,
        label: str = "设置",
    ) -> None:
        self.native = native
        self.raw_root = raw_root
        self.resolved_root = resolved_root
        self.chain_handles = chain_handles
        self.root_handle = chain_handles[-1]
        self.root_identity = root_identity
        self.dir_handle = dir_handle
        self.dir_identity = dir_identity
        self.path = raw_root / directory_name
        self.label = label
        self.closed = False

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        pending = [self.dir_handle, *reversed(self.chain_handles)]
        self.dir_handle = 0
        self.chain_handles.clear()
        _close_owned_handles(self.native, pending)

    def _take_handles(self) -> list[int]:
        if self.closed:
            raise ScopeDeniedError("私有目录守卫已释放")
        pending = ([self.dir_handle] if self.dir_handle else []) + list(reversed(self.chain_handles))
        self.dir_handle = 0
        self.chain_handles.clear()
        self.closed = True
        return pending

    def revalidate(self) -> None:
        native = self.native
        label = self.label
        try:
            probe_root = windows_sqlite._open_root_chain(native, self.raw_root, self.resolved_root, create=False)
        except FileNotFoundError as exc:
            raise ScopeDeniedError(f"{label}根目录路径在打开后不可见", field="path") from exc
        try:
            if windows_sqlite._meta(native, probe_root, directory=True) != self.root_identity:
                raise ScopeDeniedError(f"{label}根目录在 SQLite 打开后身份不一致")
            windows_sqlite._check_acl(native, probe_root, require_protected=False, label=f"{label}根目录")
        finally:
            native.close(probe_root)
        if windows_sqlite._meta(native, self.root_handle, directory=True) != self.root_identity:
            raise ScopeDeniedError(f"{label}根目录守卫句柄身份发生变化")
        windows_sqlite._check_acl(native, self.root_handle, require_protected=False, label=f"{label}根目录")
        try:
            probe_dir = windows_sqlite._open_existing_dir(native, self.path, label=f"{label}目录")
        except FileNotFoundError as exc:
            raise ScopeDeniedError(f"{label}目录在 SQLite 打开后不可见", field="path") from exc
        try:
            if windows_sqlite._meta(native, probe_dir, directory=True) != self.dir_identity:
                raise ScopeDeniedError(f"{label}目录在 SQLite 打开后身份不一致")
        finally:
            native.close(probe_dir)
        if windows_sqlite._meta(native, self.dir_handle, directory=True) != self.dir_identity:
            raise ScopeDeniedError(f"{label}目录守卫句柄身份发生变化")
        windows_sqlite._check_acl(native, self.dir_handle, require_protected=False, label=f"{label}目录")

    def probe_file(self, name: str, *, require_protected: bool = False) -> tuple[int, int] | None:
        windows_sqlite.validate_component(name)
        return windows_sqlite._probe_file(self.native, self.path / name, name, require_protected=require_protected)

    def check_sidecars(self, name: str) -> None:
        for suffix in ("-wal", "-shm", "-journal"):
            self.probe_file(f"{name}{suffix}")

    def read_master_key(self) -> bytes:
        guard = _open_file(self.native, self.path / _MASTER_KEY, _MASTER_KEY, write=False, share_read_only=True)
        return _read_key(guard)

    def create_new_file(self, name: str) -> _PrivateFile:
        windows_sqlite.validate_component(name)
        return _open_file(self.native, self.path / name, name, write=True, create_new=True)

    def read_file(self, name: str, *, max_bytes: int = _MAX_PRIVATE_FILE_BYTES) -> bytes:
        windows_sqlite.validate_component(name)
        guard = _open_file(self.native, self.path / name, name, write=False, share_read_only=True)
        try:
            _verify_file(self.native, guard, share_read_only=True)
            return guard.read(max_bytes)
        finally:
            guard.close()

    def _prepare_sqlite(
        self, guard: _PrivateFile, connection: sqlite3.Connection, *, write: bool, begin: bool = True
    ) -> None:
        self.revalidate()
        _verify_file(self.native, guard, share_read_only=not write)
        self.check_sidecars(guard.name)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        if write:
            connection.execute("PRAGMA synchronous = FULL")
        else:
            connection.execute("PRAGMA query_only = ON")
            row = connection.execute("PRAGMA query_only").fetchone()
            if row is None or int(row[0]) != 1:
                raise sqlite3.DatabaseError("read-only connection verification failed")
        if begin:
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")

    @contextmanager
    def _sqlite_session(self, guard: _PrivateFile, *, write: bool) -> Iterator[sqlite3.Connection]:
        self.check_sidecars(guard.name)
        connection: sqlite3.Connection | None = None
        try:
            mode = "rw" if write else "ro"
            target = guard.path.absolute().as_uri() + f"?mode={mode}"
            connection = sqlite3.connect(target, timeout=5.0, isolation_level=None, check_same_thread=True, uri=True)
            self._prepare_sqlite(guard, connection, write=write, begin=True)
            try:
                yield connection
                self.check_sidecars(guard.name)
                connection.commit()
            except BaseException:
                with suppress(sqlite3.Error):
                    connection.rollback()
                raise
        finally:
            if connection is not None:
                with suppress(sqlite3.Error):
                    connection.close()

    def open_persistent(self, name: str, *, write: bool, check_same_thread: bool = True) -> sqlite3.Connection:
        """Return a connection that owns all directory/file guards until ``close()``."""
        from core.storage.db import _ClosingSqliteConnection

        windows_sqlite.validate_component(name)
        self.check_sidecars(name)
        guard = _open_file(self.native, self.path / name, name, write=write, share_read_only=not write)
        connection: _ClosingSqliteConnection | None = None
        try:
            mode = "rw" if write else "ro"
            target = guard.path.absolute().as_uri() + f"?mode={mode}"
            connection = sqlite3.connect(
                target,
                timeout=5.0,
                isolation_level="IMMEDIATE" if write else None,
                check_same_thread=check_same_thread,
                uri=True,
                factory=_ClosingSqliteConnection,
            )
            self._prepare_sqlite(guard, connection, write=write, begin=not write)
        except BaseException:
            if connection is not None:
                with suppress(sqlite3.Error):
                    connection.close()
            guard.close()
            raise
        handles = [guard.handle, *self._take_handles()]
        guard.handle_closed = True
        pins = windows_sqlite._PinnedHandles(self.native, handles)
        connection._gaw_readonly_tx = not write
        connection._gaw_release_guard = pins.release
        return connection

    @contextmanager
    def open_sqlite(self, name: str, *, write: bool) -> Iterator[sqlite3.Connection]:
        windows_sqlite.validate_component(name)
        guard = _open_file(
            self.native,
            self.path / name,
            name,
            write=write,
            share_read_only=not write,
        )
        try:
            with self._sqlite_session(guard, write=write) as connection:
                yield connection
        finally:
            guard.close()

    @contextmanager
    def create_temp(self) -> Iterator[_TempFile]:
        # Only the process that wins native create_new may write, publish or clean this name.
        guard: _PrivateFile | None = None
        name = ""
        for _ in range(_TEMP_CREATE_ATTEMPTS):
            name = f".new-{uuid.uuid4().hex}"
            try:
                guard = _open_file(
                    self.native,
                    self.path / name,
                    name,
                    write=True,
                    create_new=True,
                )
            except FileExistsError:
                continue
            break
        if guard is None:
            raise ScopeDeniedError("暂存文件连续重名，拒绝复用既有文件")
        temp = _TempFile(self, guard)
        try:
            yield temp
        finally:
            temp.close()
            if not temp.moved:
                with suppress(FileNotFoundError):
                    self.native.delete_file(self.path / name)

    def target_path(self, destination: str) -> Path:
        windows_sqlite.validate_component(destination)
        return self.path / destination


class _TempFile:
    def __init__(self, directory: _PrivateDirectory, guard: _PrivateFile) -> None:
        self.directory = directory
        self.guard = guard
        self.moved = False

    def close(self) -> None:
        self.guard.close()

    def write(self, data: bytes) -> None:
        self.guard.write(data)

    def flush(self) -> None:
        self.guard.flush()

    @contextmanager
    def open_sqlite(self) -> Iterator[sqlite3.Connection]:
        with self.directory._sqlite_session(self.guard, write=True) as connection:
            yield connection

    def publish(self, destination: str) -> bool:
        target = self.directory.target_path(destination)
        self.guard.close()
        try:
            self.directory.native.move_noreplace(self.guard.path, target)
        except FileExistsError as exc:
            if not windows_sqlite._is_already_exists(exc):
                raise ScopeDeniedError("设置文件发布竞态错误不可识别") from exc
            return False
        except OSError as exc:
            raise ScopeDeniedError("设置文件原子发布失败") from exc
        self.moved = True
        return True


@contextmanager
def private_dir(
    root: Path,
    *,
    create: bool,
    directory_name: str = _SETTINGS_DIR,
    label: str = "设置",
) -> Iterator[_PrivateDirectory]:
    windows_sqlite.validate_component(directory_name, field="path")
    native = _native()
    raw_root = windows_sqlite._raw_abs(Path(root))
    resolved_root = windows_sqlite._resolve_root(raw_root)
    chain = windows_sqlite._open_root_chain_handles(native, raw_root, resolved_root, create=create)
    root_handle = chain[-1]
    dir_path = raw_root / directory_name
    dir_handle, directory = 0, None
    try:
        root_identity = windows_sqlite._meta(native, root_handle, directory=True)
        try:
            dir_handle = windows_sqlite._open_dir(native, dir_path, label=f"{label}目录")
            fresh = False
        except FileNotFoundError:
            if not create:
                raise
            fresh = windows_sqlite._create_dir_native(native, dir_path)
            dir_handle = windows_sqlite._open_dir(native, dir_path, label=f"{label}目录")
        windows_sqlite._check_acl(native, dir_handle, require_protected=fresh, label=f"{label}目录")
        directory = _PrivateDirectory(
            native,
            raw_root,
            resolved_root,
            chain,
            root_identity,
            dir_handle,
            windows_sqlite._meta(native, dir_handle, directory=True),
            directory_name=directory_name,
            label=label,
        )
        chain = []
        dir_handle = 0
        yield directory
    finally:
        if directory is not None:
            directory.close()
        else:
            pending = ([dir_handle] if dir_handle else []) + list(reversed(chain))
            dir_handle = 0
            chain = []
            _close_owned_handles(native, pending)


def _read_key(guard: _PrivateFile) -> bytes:
    try:
        data = guard.read(33)
    finally:
        guard.close()
    if len(data) != 32:
        raise ValueError("invalid master key length")
    return data


def _close_owned_handles(native: Any, handles: list[int]) -> None:
    pending = [handle for handle in handles if handle]
    handles.clear()
    error: BaseException | None = None
    for handle in pending:
        try:
            native.close(handle)
        except BaseException as exc:
            if error is None:
                error = exc
    if error is not None:
        raise error


def connect_private_sqlite(
    root: Path,
    name: str,
    *,
    directory_name: str = _SETTINGS_DIR,
    write: bool = True,
    label: str = "设置",
    check_same_thread: bool = True,
) -> sqlite3.Connection:
    """Open an existing private SQLite DB with guards pinned until connection close."""
    with private_dir(root, create=False, directory_name=directory_name, label=label) as directory:
        return directory.open_persistent(name, write=write, check_same_thread=check_same_thread)


def read_private_file(
    path: Path, *, max_bytes: int = _MAX_PRIVATE_FILE_BYTES, label: str = "私有文件"
) -> bytes:
    native = _native()
    raw_path = windows_sqlite._raw_abs(Path(path))
    parent = raw_path.parent
    if parent == raw_path:
        raise ScopeDeniedError("私有文件路径缺少父目录", field="path")
    chain = windows_sqlite._open_root_chain_handles(
        native, parent, windows_sqlite._resolve_root(parent), create=False
    )
    try:
        guard = _open_file(native, raw_path, label, write=False, share_read_only=True)
        try:
            _verify_file(native, guard, share_read_only=True)
            return guard.read(max_bytes)
        finally:
            guard.close()
    finally:
        _close_owned_handles(native, chain)


def read_master_key_file(path: Path) -> bytes:
    native = _native()
    raw_path = windows_sqlite._raw_abs(Path(path))
    parent = raw_path.parent
    if parent == raw_path:
        raise ScopeDeniedError("主密钥路径缺少父目录", field="path")
    chain = windows_sqlite._open_root_chain_handles(
        native,
        parent,
        windows_sqlite._resolve_root(parent),
        create=False,
    )
    try:
        guard = _open_file(native, raw_path, "主密钥", write=False, share_read_only=True)
        return _read_key(guard)
    finally:
        _close_owned_handles(native, chain)
