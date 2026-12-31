"""SQLite connection factory, project layout and transaction helpers."""

from __future__ import annotations

import ctypes
import errno
import os
import re
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path

from core.errors import InvalidInputError, InvalidStateError, NotFoundError, ScopeDeniedError, map_os_error
from core.storage.workbench_schema import BUSINESS_V25_SQL, BUSINESS_V8_SQL, BUSINESS_V9_SQL, BUSINESS_V10_SQL, BUSINESS_V11_SQL, BUSINESS_V12_SQL, BUSINESS_V13_SQL, BUSINESS_V14_SQL, BUSINESS_V15_SQL, BUSINESS_V16_SQL, BUSINESS_V17_SQL, BUSINESS_V18_SQL, BUSINESS_V19_SQL, BUSINESS_V20_SQL, BUSINESS_V21_SQL, BUSINESS_V22_SQL, BUSINESS_V23_SQL, BUSINESS_V24_SQL, REVIEW_QUOTE_CACHE_SQL
from core.storage.schema import (
    BUSINESS_V7_SQL,
    PHASE2_SCHEMA_SQL,
    PHASE2_V3_SQL,
    PHASE2_V4_SQL,
    PHASE2_V5_SQL,
    PHASE2_V6_SQL,
    SCHEMA_SQL,
    SCHEMA_VERSION,
)
from core.storage.platform import windows_sqlite
from core.storage.platform.sqlite_guard import require_project_sqlite_guard

_PROC_FD_ROOT = Path("/proc/self/fd")
_CONNECT_LOCK = threading.RLock()
_DB_LIFECYCLE_LOCK = threading.RLock()
# Serializes every short-lived fd probe (including verify_project_databases)
# with the before/after fd sampling window of a new SQLite open.  Without
# this, a same-inode probe fd can be opened and closed between `before_fds`
# and SQLite.connect(), have its descriptor number recycled by SQLite, and be
# subtracted as if it belonged to another connection -- the P3-DEF-01 false
# 403.  It is deliberately separate from the lifetime lock so existing
# connections do not block each other's sqlite operations.
_FD_PROBE_LOCK = threading.RLock()
_VERIFY_STATE = threading.local()
_MIGRATION_LOCKS: dict[tuple, threading.RLock] = {}
_MIGRATION_LOCKS_GUARD = threading.Lock()
_INIT_STAGING_RE = re.compile(r"^\.project\.db\.init-[0-9a-f]{32}$")
_PUBLISH_LOCKS: dict[tuple[str, str], threading.RLock] = {}
_PUBLISH_LOCKS_GUARD = threading.Lock()


class _TransientConnectRetry(Exception):
    """Private marker for a genuine transient SQLite/fd open race."""


def project_publish_lock(paths: ProjectPaths) -> threading.RLock:
    """Serialize publishing/first initialization for one project directory."""
    key = (os.path.realpath(paths.projects_root), paths.project_id)
    with _PUBLISH_LOCKS_GUARD:
        return _PUBLISH_LOCKS.setdefault(key, threading.RLock())


def _rename_noreplace(src_dir_fd: int, src: str, dst_dir_fd: int, dst: str) -> None:
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is None:
        raise OSError(errno.ENOTSUP, "renameat2 unavailable")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(src_dir_fd, os.fsencode(src), dst_dir_fd, os.fsencode(dst), 1):
        error = ctypes.get_errno()
        if error == errno.EEXIST:
            raise InvalidStateError("项目数据库已存在，拒绝覆盖", field="project_id")
        raise OSError(error, "atomic project publish failed")


class _ClosingSqliteConnection(sqlite3.Connection):
    """Serialize close with the fd-probe window to prevent fd recycling."""

    _gaw_readonly_tx: bool = False
    _gaw_closed: bool = False
    _gaw_release_guard: Callable[[], None] | None = None

    def close(self) -> None:
        # The lifetime lock is intentionally not held here (M-08).  The close
        # itself must still be serialized with fd sampling: otherwise a closing
        # descriptor can be recycled by another thread between connect() and
        # _verify_sqlite_fd(), producing a false ScopeDeniedError(403).
        with _FD_PROBE_LOCK:
            if self._gaw_closed:
                return
            try:
                if self._gaw_readonly_tx and self.in_transaction:
                    self.execute("ROLLBACK")
            finally:
                super().close()
                self._gaw_closed = True
                release = self._gaw_release_guard
                self._gaw_release_guard = None
                if release is not None:
                    release()


def utc_now() -> str:
    """UTC RFC 3339 with a `Z` suffix, as required by the DDL."""
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_utc(value: str | datetime | None) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def new_run_id() -> str:
    return f"RUN-{uuid.uuid4().hex[:20]}"


def new_decision_id() -> str:
    return f"DEC-{uuid.uuid4().hex[:20]}"


def new_plan_id() -> str:
    return f"PLAN-{uuid.uuid4().hex[:20]}"


def new_audit_id() -> str:
    return f"AUD-{uuid.uuid4().hex[:20]}"


def new_checkpoint_id(stage: int, run_id: str) -> str:
    suffix = run_id.removeprefix("RUN-")[:12]
    return f"CP{stage}-{suffix}"


def _configure_connection(conn: sqlite3.Connection) -> sqlite3.Connection:
    conn.row_factory = sqlite3.Row
    # busy_timeout must be first.  Avoid issuing journal_mode=WAL when the
    # database is already in WAL: repeating the PRAGMA can take a short write
    # lock on every concurrent open and reintroduce serialization.
    conn.execute("PRAGMA busy_timeout = 5000")
    current_journal = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    if current_journal != "wal":
        conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    busy = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
    sync = conn.execute("PRAGMA synchronous").fetchone()[0]
    fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
    if busy != 5000 or journal.lower() != "wal" or sync not in (1, "normal") or fk != 1:
        conn.close()
        raise sqlite3.DatabaseError(
            f"SQLite PRAGMA verification failed: busy_timeout={busy}, journal_mode={journal}, "
            f"synchronous={sync}, foreign_keys={fk}"
        )
    return conn


def _is_transient_sqlite_error(exc: sqlite3.Error) -> bool:
    """Classify only SQLITE_BUSY/LOCKED/PROTOCOL, never by message text."""
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int):
        return (code & 0xFF) in {5, 6, 15}
    name = getattr(exc, "sqlite_errorname", "")
    return name in {"SQLITE_BUSY", "SQLITE_LOCKED", "SQLITE_PROTOCOL"}


def _configure_connection_checked(conn: sqlite3.Connection) -> sqlite3.Connection:
    try:
        return _configure_connection(conn)
    except sqlite3.OperationalError as exc:
        if _is_transient_sqlite_error(exc):
            raise _TransientConnectRetry("transient SQLite lock") from exc
        raise


def connect(db_path: Path | str) -> sqlite3.Connection:
    """Generic path-based connection for non-project diagnostics/tests.

    Production project/checkpoint databases must use `connect_project_db`,
    which binds SQLite's actual open to the trusted project directory fd.
    """
    path = Path(db_path)
    if path.is_symlink():
        raise ScopeDeniedError(f"数据库文件不允许符号链接: {path.name}")
    try:
        if not path.parent.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=5.0, isolation_level=None, check_same_thread=False)
    except sqlite3.OperationalError as exc:
        raise ScopeDeniedError("无法打开数据库：路径或权限受限") from exc
    except OSError as exc:
        raise map_os_error(exc, operation="打开数据库") from exc
    try:
        return _configure_connection(conn)
    except BaseException:
        conn.close()
        raise


def _sidecar_names(db_name: str) -> tuple[str, ...]:
    return (f"{db_name}-wal", f"{db_name}-shm", f"{db_name}-journal")


def _check_sidecars(project_fd: int, db_name: str) -> None:
    import stat as stat_module
    import time

    for name in _sidecar_names(db_name):
        # SQLite creates/removes -shm/-wal files while another connection is
        # opening.  Retry a few times so a transient unlink (nlink=0) is not
        # turned into a false scope denial; a persistent unsafe inode still
        # fails closed.
        last_error: ScopeDeniedError | None = None
        for attempt in range(6):
            try:
                # Never open/close a live SQLite sidecar merely to inspect it:
                # closing any non-O_PATH fd for an inode releases all of this
                # process's POSIX fcntl locks on that inode (including the
                # WAL-index locks held by another connection). fstatat via
                # dir_fd is lock-free and still rejects links/non-regular files.
                info = os.stat(name, dir_fd=project_fd, follow_symlinks=False)
            except FileNotFoundError:
                last_error = None
                break
            except OSError:
                last_error = ScopeDeniedError(f"SQLite 附属文件不安全: {name}")
            else:
                if stat_module.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    last_error = None
                    break
                last_error = ScopeDeniedError(f"SQLite 附属文件必须是常规文件且无硬链接: {name}")
            if attempt < 5:
                time.sleep(0.002)
        if last_error is not None:
            raise last_error


def _verify_db_identity(project_fd: int, db_name: str, expected: os.stat_result) -> None:
    import stat as stat_module

    try:
        info = os.stat(db_name, dir_fd=project_fd, follow_symlinks=False)
    except OSError as exc:
        raise ScopeDeniedError(f"数据库在打开期间被移除或替换: {db_name}") from exc
    if (
        not stat_module.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_dev != expected.st_dev
        or info.st_ino != expected.st_ino
    ):
        raise ScopeDeniedError(f"数据库在打开期间被替换或链接化: {db_name}")


def _ensure_proc_fd() -> None:
    if not _PROC_FD_ROOT.is_dir():
        raise ScopeDeniedError(
            "当前平台不支持 /proc/self/fd，无法安全绑定 SQLite 实际文件描述符"
        )


def _list_open_fds() -> set[int]:
    _ensure_proc_fd()
    try:
        return {int(name) for name in os.listdir(_PROC_FD_ROOT) if name.isdigit()}
    except OSError as exc:
        raise ScopeDeniedError("无法读取 /proc/self/fd") from exc


def _verify_fd_identity(fd: int, expected: os.stat_result) -> None:
    import stat as stat_module

    try:
        info = os.fstat(fd)
    except OSError as exc:
        raise ScopeDeniedError("SQLite 主库 fd 已不可读取") from exc
    if (
        not stat_module.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_dev != expected.st_dev
        or info.st_ino != expected.st_ino
    ):
        raise ScopeDeniedError("SQLite 主库 fd 与预开 db_fd 的 inode 不一致")


def _matching_db_fds(
    fds: set[int], expected: os.stat_result, exclude_fds: set[int]
) -> set[int]:
    import stat as stat_module

    matches: set[int] = set()
    for fd in fds:
        if fd in exclude_fds:
            continue
        try:
            info = os.fstat(fd)
        except OSError:
            continue
        if (
            stat_module.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and info.st_dev == expected.st_dev
            and info.st_ino == expected.st_ino
        ):
            matches.add(fd)
    return matches


def _verify_sqlite_fd(
    project_fd: int,
    db_name: str,
    expected: os.stat_result,
    exclude_fds: set[int],
    before_matches: set[int] | None = None,
    before_fds: set[int] | None = None,
) -> int:
    """Find SQLite's main-db fd while supporting Linux pInode fd reuse.

    Linux SQLite keeps a closed fd in ``pInode->pUnused`` when another
    connection to the same database is alive.  A subsequent connect may reuse
    that fd without adding a new one, so ``after_matches - before_matches`` is
    legitimately empty.  We accept that case only when the process already had
    verified same-inode fds, no genuinely new fd appeared, and the directory
    entry still matches the pre-opened inode exactly.
    """
    import stat as stat_module
    import time

    before_fds = set(getattr(_VERIFY_STATE, "before_fds", before_fds or ()))
    before_matches = set(before_matches or ())
    after_fds: set[int] = set()
    after_matches: set[int] = set()
    new_matches: list[int] = []
    for attempt in range(12):
        after_fds = _list_open_fds()
        after_matches = _matching_db_fds(after_fds, expected, exclude_fds)
        new_matches = sorted(after_matches - before_matches)
        if new_matches:
            break
        if attempt < 11:
            time.sleep(0.001)

    if new_matches:
        matched_fd = new_matches[0]
    else:
        # Distinguish a pure fd-number recycling race from a genuine path
        # replacement.  The directory entry is checked first: any symlink,
        # hard link, FIFO, removal or inode swap fails closed immediately.
        try:
            path_info = os.stat(db_name, dir_fd=project_fd, follow_symlinks=False)
        except OSError as exc:
            raise ScopeDeniedError("SQLite 实际打开后数据库名已被替换") from exc
        if (
            not stat_module.S_ISREG(path_info.st_mode)
            or path_info.st_nlink != 1
            or path_info.st_dev != expected.st_dev
            or path_info.st_ino != expected.st_ino
        ):
            raise ScopeDeniedError("SQLite 实际打开后数据库名与预开 inode 不一致")
        # Exact Linux SQLite pInode->pUnused reuse path.  If no genuinely new
        # fd matched but the path is still the expected inode, this is a
        # transient fd-recycling shape and may be retried by the caller.
        new_fds = (after_fds - before_fds) - exclude_fds
        if not before_matches or not after_matches or new_fds:
            raise _TransientConnectRetry("SQLite fd recycling race")
        matched_fd = sorted(after_matches)[0]

    try:
        path_info = os.stat(db_name, dir_fd=project_fd, follow_symlinks=False)
    except OSError as exc:
        raise ScopeDeniedError("SQLite 实际打开后数据库名已被替换") from exc
    if (
        not stat_module.S_ISREG(path_info.st_mode)
        or path_info.st_nlink != 1
        or path_info.st_dev != expected.st_dev
        or path_info.st_ino != expected.st_ino
    ):
        raise ScopeDeniedError("SQLite 实际打开后数据库名与预开 inode 不一致")
    return matched_fd


def _check_new_sidecar_fds(
    project_fd: int, db_name: str, newly_opened: set[int]
) -> None:
    import stat as stat_module

    sidecars = set(_sidecar_names(db_name))
    for fd in sorted(newly_opened):
        try:
            target = os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            continue
        name = os.path.basename(target)
        if name not in sidecars:
            continue
        try:
            info = os.fstat(fd)
            path_info = os.stat(name, dir_fd=project_fd, follow_symlinks=False)
        except OSError as exc:
            raise ScopeDeniedError(f"SQLite 附属文件身份不可验证: {name}") from exc
        if (
            not stat_module.S_ISREG(info.st_mode)
            or not stat_module.S_ISREG(path_info.st_mode)
            or info.st_nlink != 1
            or path_info.st_nlink != 1
            or info.st_dev != path_info.st_dev
            or info.st_ino != path_info.st_ino
        ):
            raise ScopeDeniedError(
                f"SQLite 附属文件 fd 与目录项身份不一致或为链接: {name}"
            )


def _connect_project_db_windows(
    paths: ProjectPaths, db_name: str, *, must_exist: bool, read_only: bool
) -> sqlite3.Connection:
    import time

    deadline = time.monotonic() + 1.0
    while True:
        try:
            return windows_sqlite.connect_project_db(
                paths, db_name, must_exist=must_exist, read_only=read_only,
                configure=_configure_connection_checked,
            )
        except _TransientConnectRetry as exc:
            if time.monotonic() >= deadline:
                raise ScopeDeniedError("无法安全打开 SQLite 数据库") from exc
            time.sleep(0.02)


def connect_project_db(
    paths: ProjectPaths, db_name: str, *, must_exist: bool = False, read_only: bool = False
) -> sqlite3.Connection:
    require_project_sqlite_guard()
    if windows_sqlite.is_windows():
        return _connect_project_db_windows(paths, db_name, must_exist=must_exist, read_only=read_only)
    _ensure_proc_fd()
    import time

    # The lifecycle lock is held only for one open/probe attempt.  In
    # particular, no backoff sleep may happen while it is held: a corrupt
    # project must never freeze opens of unrelated healthy projects (T121
    # SEC-V111-001).
    deadline = time.monotonic() + 1.0
    transient: _TransientConnectRetry | None = None
    while True:
        _DB_LIFECYCLE_LOCK.acquire()
        try:
            with _CONNECT_LOCK, _FD_PROBE_LOCK:
                conn = _connect_project_db_locked(paths, db_name, must_exist=must_exist, read_only=read_only)
        except _TransientConnectRetry as exc:
            transient = exc
            conn = None
        except BaseException:
            _DB_LIFECYCLE_LOCK.release()
            raise
        else:
            _DB_LIFECYCLE_LOCK.release()
            return conn
        _DB_LIFECYCLE_LOCK.release()
        if time.monotonic() >= deadline:
            raise ScopeDeniedError("无法安全打开 SQLite 数据库") from transient
        time.sleep(0.02)


def _connect_project_db_locked(
    paths: ProjectPaths, db_name: str, *, must_exist: bool = False, read_only: bool = False
) -> sqlite3.Connection:
    """Open SQLite while binding the actual file to the trusted project fd.

    D010/D011/H2 mechanism, with explicit Phase 1 threat-model boundaries:
    - Linux `/proc/self/fd` is mandatory; unavailable platforms fail closed.
    - The project directory is opened fd-relative with O_NOFOLLOW, the main db
      is pre-opened and its inode recorded, and SQLite is opened through
      `/proc/self/fd/<project_fd>/<db_name>`.
    - Before any PRAGMA/WAL, the actual SQLite main-db fd must match the
      pre-opened `(st_dev, st_ino)`; sidecars are checked before and after WAL
      initialization, including fd-to-directory-entry identity.
    - This is defence in depth for the Phase 1 trusted single-machine operator
      model.  It does not claim to prove fd ownership against a hostile thread
      that races the SQLite C-level open(), nor does it replace OS/process
      isolation; those are registered D011 residual conditions.
    """
    if db_name not in {"project.db", "checkpoints.db", "review_checkpoints.sqlite"} and not _INIT_STAGING_RE.fullmatch(db_name):
        raise InvalidInputError("不支持的数据库文件名", field="db_name")
    project_fd = None
    db_fd = None
    conn = None
    try:
        project_fd = open_project_dir_fd(paths)
        import stat as stat_module

        if not getattr(os, "O_PATH", 0):
            raise ScopeDeniedError("当前平台不支持 O_PATH，无法安全绑定 SQLite 文件描述符")
        db_mode = 0o700 if db_name == "review_checkpoints.sqlite" else 0o600
        # Bind an existing database as an O_PATH fd.  Closing a regular
        # O_RDONLY/O_RDWR probe fd would release this process's POSIX record
        # locks on the same inode (including another thread's SQLite locks);
        # O_PATH close is lock-neutral while still pinning the inode and
        # refusing symlink targets.
        try:
            db_fd = os.open(
                db_name,
                getattr(os, "O_PATH", 0) | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=project_fd,
            )
        except FileNotFoundError as exc:
            if must_exist:
                raise NotFoundError(f"{db_name} 不存在", field="db_name") from exc
            create_flags = (
                os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            )
            try:
                created_fd = os.open(db_name, create_flags, db_mode, dir_fd=project_fd)
            except FileExistsError:
                # Another opener won the creation race; bind the published
                # inode with O_PATH rather than reopening it read/write.
                db_fd = os.open(
                    db_name,
                    getattr(os, "O_PATH", 0) | getattr(os, "O_NOFOLLOW", 0),
                    dir_fd=project_fd,
                )
            else:
                try:
                    fchmod = getattr(os, "fchmod", None)
                    if fchmod is not None:
                        fchmod(created_fd, db_mode)
                finally:
                    os.close(created_fd)
                db_fd = os.open(
                    db_name,
                    getattr(os, "O_PATH", 0) | getattr(os, "O_NOFOLLOW", 0),
                    dir_fd=project_fd,
                )
        except OSError as exc:
            raise ScopeDeniedError(f"数据库不可打开或为符号链接: {db_name}") from exc

        expected = os.fstat(db_fd)
        if not stat_module.S_ISREG(expected.st_mode) or expected.st_nlink != 1:
            raise ScopeDeniedError(f"数据库必须是常规文件且无硬链接: {db_name}")
        if db_name == "review_checkpoints.sqlite" and stat_module.S_IMODE(expected.st_mode) != 0o700:
            # O_PATH fds reject fchmod(2), and a path-based chmod could follow
            # a replacement symlink.  /proc/self/fd/<O_PATH fd> pins the
            # already-verified inode and is lock-neutral.
            _verify_db_identity(project_fd, db_name, expected)
            os.chmod(f"/proc/self/fd/{db_fd}", 0o700)
        _check_sidecars(project_fd, db_name)
        before_fds = _list_open_fds()
        before_matches = _matching_db_fds(
            before_fds, expected, {db_fd, project_fd}
        )
        connect_target = f"/proc/self/fd/{project_fd}/{db_name}"
        if read_only:
            # Standard read-only mode (never immutable=1 on a writable
            # database). WAL/SHM lifecycle is owned by SQLite itself.
            connect_target = f"file:{connect_target}?mode=ro"
        try:
            conn = sqlite3.connect(
                connect_target,
                timeout=5.0,
                isolation_level=None,
                check_same_thread=False,
                factory=_ClosingSqliteConnection,
                uri=read_only,
            )
        except sqlite3.OperationalError as exc:
            raise ScopeDeniedError("无法打开绑定项目目录的数据库") from exc
        # D010: prove the actual SQLite fd is the pre-opened inode BEFORE any
        # PRAGMA/SQL/WAL can write a byte.
        _VERIFY_STATE.before_fds = before_fds
        try:
            sqlite_fd = _verify_sqlite_fd(
                project_fd,
                db_name,
                expected,
                {db_fd, project_fd},
                before_matches,
            )
        finally:
            _VERIFY_STATE.before_fds = set()
        # Re-check the sidecar names immediately before any PRAGMA/WAL.  A
        # dynamic link planted after the pre-connect check must fail closed
        # before SQLite is allowed to initialize the database.
        _check_sidecars(project_fd, db_name)
        before_sidecars = _list_open_fds()
        try:
            if read_only:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA busy_timeout = 5000")
                conn.execute("PRAGMA query_only = ON")
                row = conn.execute("PRAGMA query_only").fetchone()
                if row is None or int(row[0]) != 1:
                    raise sqlite3.DatabaseError("read-only connection verification failed")
                # One explicit read transaction pins all queries in this
                # read-only scope to the same SQLite snapshot; close() rolls
                # it back without writing.
                conn.execute("BEGIN")
                conn._gaw_readonly_tx = True
            else:
                _configure_connection_checked(conn)
        except _TransientConnectRetry:
            raise
        except sqlite3.Error as exc:
            raise ScopeDeniedError("SQLite 初始化/WAL 建立失败，已拒绝连接") from exc
        after_sidecars = _list_open_fds()
        _check_new_sidecar_fds(
            project_fd, db_name, after_sidecars - before_sidecars
        )
        _verify_fd_identity(sqlite_fd, expected)
        _verify_db_identity(project_fd, db_name, expected)
        _check_sidecars(project_fd, db_name)
        if db_name == "review_checkpoints.sqlite":
            # The dedicated graph database was verified/chmod-ed above; every
            # SQLite sidecar is kept private independent of the ambient umask.
            # Bind each sidecar as O_PATH before chmod so a replacement symlink
            # can never redirect the mode change to an external target.
            for suffix in ("-wal", "-shm", "-journal"):
                sidecar_name = db_name + suffix
                try:
                    sidecar_fd = os.open(
                        sidecar_name,
                        getattr(os, "O_PATH", 0) | getattr(os, "O_NOFOLLOW", 0),
                        dir_fd=project_fd,
                    )
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    raise ScopeDeniedError(f"SQLite 附属文件不可安全打开: {sidecar_name}") from exc
                try:
                    sidecar_info = os.fstat(sidecar_fd)
                    if not stat_module.S_ISREG(sidecar_info.st_mode) or sidecar_info.st_nlink != 1:
                        raise ScopeDeniedError(f"SQLite 附属文件必须是常规文件且无硬链接: {sidecar_name}")
                    os.chmod(f"/proc/self/fd/{sidecar_fd}", 0o600)
                finally:
                    os.close(sidecar_fd)
        return conn
    except BaseException:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        raise
    finally:
        if db_fd is not None:
            os.close(db_fd)
        if project_fd is not None:
            os.close(project_fd)


def _migration_lock(conn: sqlite3.Connection) -> threading.RLock:
    rows = conn.execute("PRAGMA database_list").fetchall()
    path = rows[0][2] if rows and len(rows[0]) > 2 else ""
    if path:
        # One-shot init files are private and short-lived; a fresh lock avoids
        # retaining a permanent entry in _MIGRATION_LOCKS per created project.
        if _INIT_STAGING_RE.fullmatch(Path(path).name):
            return threading.RLock()
        try:
            info = os.stat(path)
            key = (os.path.realpath(path), info.st_dev, info.st_ino)
        except OSError:
            key = ("path", os.path.realpath(path))
    else:
        key = ("connection", id(conn))
    with _MIGRATION_LOCKS_GUARD:
        return _MIGRATION_LOCKS.setdefault(key, threading.RLock())


def _split_script(script: str) -> list[str]:
    statements: list[str] = []
    buffer = ""
    for line in script.splitlines(True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            statement = buffer.strip()
            if statement:
                statements.append(statement)
            buffer = ""
    if buffer.strip():
        statements.append(buffer.strip())
    return statements


def _semantic_prefix(statement: str) -> str:
    value = statement.lstrip()
    while value.startswith("--"):
        value = value.split("\n", 1)[1] if "\n" in value else ""
        value = value.lstrip()
    return value.upper()


def _migrate_script(conn: sqlite3.Connection, script: str, target_version: int) -> None:
    fk_off = False
    statements = _split_script(script)
    for statement in statements:
        normalized = _semantic_prefix(statement)
        if normalized.startswith("PRAGMA FOREIGN_KEYS") and "OFF" in normalized:
            fk_off = True
    try:
        if fk_off:
            conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("BEGIN EXCLUSIVE")
        current = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if current >= target_version:
            conn.execute("ROLLBACK")
            return
        if current != target_version - 1:
            raise sqlite3.DatabaseError(
                f"unexpected project.db user_version={current} while migrating to {target_version}"
            )
        for statement in statements:
            normalized = _semantic_prefix(statement)
            if normalized.startswith("PRAGMA USER_VERSION"):
                continue
            if normalized.startswith("PRAGMA FOREIGN_KEYS"):
                continue
            try:
                conn.execute(statement)
            except sqlite3.OperationalError as exc:
                message = str(exc).lower()
                if "duplicate column name" in message:
                    continue
                if target_version == 25 and "no such table" in message:
                    continue
                raise
        conn.execute(f"PRAGMA user_version = {target_version}")
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        if fk_off:
            conn.execute("PRAGMA foreign_keys = ON")


def _check_llm_invocation_outbox_fk(conn: sqlite3.Connection) -> None:
    violations = conn.execute("PRAGMA foreign_key_check(llm_invocation_outbox)").fetchall()
    if violations:
        raise sqlite3.DatabaseError(
            f"llm_invocation_outbox foreign key check failed: {len(violations)} violation(s)")


def ensure_project_schema(conn: sqlite3.Connection) -> None:
    """Migrate strictly monotonically, serialized per database file.

    ``executescript`` commits implicitly and can let a worker observe a
    half-migrated database; each version is therefore replayed as controlled
    statements inside ``BEGIN EXCLUSIVE``.
    """
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version == SCHEMA_VERSION:
        try:
            conn.execute(REVIEW_QUOTE_CACHE_SQL)
        except sqlite3.OperationalError:
            pass
        conn.execute(
            "CREATE TRIGGER IF NOT EXISTS workspace_events_no_update "
            "BEFORE UPDATE ON workspace_events BEGIN "
            "SELECT RAISE(ABORT, 'workspace_events is append-only'); END")
        conn.execute(
            "CREATE TRIGGER IF NOT EXISTS workspace_events_no_delete "
            "BEFORE DELETE ON workspace_events BEGIN "
            "SELECT RAISE(ABORT, 'workspace_events is append-only'); END")
        _check_llm_invocation_outbox_fk(conn)
        return
    if version > SCHEMA_VERSION:
        raise sqlite3.DatabaseError(
            f"unsupported project.db user_version={version} (expected {SCHEMA_VERSION})"
        )
    lock = _migration_lock(conn)
    with lock:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version == SCHEMA_VERSION:
            return
        if version > SCHEMA_VERSION:
            raise sqlite3.DatabaseError(
                f"unsupported project.db user_version={version} (expected {SCHEMA_VERSION})"
            )
        steps = (
            (0, SCHEMA_SQL, 1),
            (1, PHASE2_SCHEMA_SQL, 2),
            (2, PHASE2_V3_SQL, 3),
            (3, PHASE2_V4_SQL, 4),
            (4, PHASE2_V5_SQL, 5),
            (5, PHASE2_V6_SQL, 6),
            (6, BUSINESS_V7_SQL, 7),
            (7, BUSINESS_V8_SQL, 8),
            (8, BUSINESS_V9_SQL, 9),
            (9, BUSINESS_V10_SQL, 10),
            (10, BUSINESS_V11_SQL, 11),
            (11, BUSINESS_V12_SQL, 12),
            (12, BUSINESS_V13_SQL, 13),
            (13, BUSINESS_V14_SQL, 14),
            (14, BUSINESS_V15_SQL, 15),
            (15, BUSINESS_V16_SQL, 16),
            (16, BUSINESS_V17_SQL, 17),
            (17, BUSINESS_V18_SQL, 18),
            (18, BUSINESS_V19_SQL, 19),
            (19, BUSINESS_V20_SQL, 20),
            (20, BUSINESS_V21_SQL, 21),
            (21, BUSINESS_V22_SQL, 22),
            (22, BUSINESS_V23_SQL, 23),
            (23, BUSINESS_V24_SQL, 24),
            (24, BUSINESS_V25_SQL, 25),
        )
        for expected, script, target in steps:
            if version != expected:
                continue
            if expected == 9:
                columns = {
                    row[1] for row in conn.execute("PRAGMA table_info(deviation_imports)").fetchall()
                }
                tables = {row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()}
                if "source_version" in columns and "deviation_current" in tables:
                    conn.execute("BEGIN EXCLUSIVE")
                    try:
                        conn.execute("PRAGMA user_version = 10")
                        conn.execute("COMMIT")
                    except BaseException:
                        conn.execute("ROLLBACK")
                        raise
                else:
                    _migrate_script(conn, script, target)
            elif expected == 8:
                columns = {
                    row[1] for row in conn.execute("PRAGMA table_info(workbench_tasks)").fetchall()
                }
                if "owner_epoch" in columns:
                    # A test/copy may carry v9 physical tables with an older
                    # user_version; never replay non-idempotent ALTER TABLE.
                    conn.execute("BEGIN EXCLUSIVE")
                    try:
                        if int(conn.execute("PRAGMA user_version").fetchone()[0]) >= 9:
                            conn.execute("ROLLBACK")
                            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
                            continue
                        conn.execute("PRAGMA user_version = 9")
                        conn.execute("COMMIT")
                    except BaseException:
                        conn.execute("ROLLBACK")
                        raise
                else:
                    _migrate_script(conn, script, target)
            elif expected == 2:
                columns = {
                    row[1] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()
                }
                if "export_profile_id" not in columns:
                    _migrate_script(conn, script, target)
                else:
                    # This release's PHASE2_SCHEMA_SQL already contains the
                    # v3 columns; only advance the version without re-adding.
                    conn.execute("BEGIN EXCLUSIVE")
                    try:
                        current = int(conn.execute("PRAGMA user_version").fetchone()[0])
                        if current >= 3:
                            conn.execute("ROLLBACK")
                            version = current
                            continue
                        if current != 2:
                            raise sqlite3.DatabaseError(
                                f"unexpected project.db user_version={current} while migrating to 3"
                            )
                        conn.execute("PRAGMA user_version = 3")
                        conn.execute("COMMIT")
                    except BaseException:
                        conn.execute("ROLLBACK")
                        raise
            else:
                _migrate_script(conn, script, target)
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version < target:
                raise sqlite3.DatabaseError(
                    f"project.db migration {expected}->{target} did not commit version"
                )
        if version != SCHEMA_VERSION:
            raise sqlite3.DatabaseError(
                f"unsupported project.db user_version={version} (expected {SCHEMA_VERSION})"
            )
        _check_llm_invocation_outbox_fk(conn)

def _cleanup_project_staging(paths: ProjectPaths, staging_name: str) -> None:
    """Remove a failed staging database using the trusted project dir fd."""
    if windows_sqlite.is_windows():
        windows_sqlite.cleanup_project_staging(paths, staging_name)
        return
    try:
        project_fd = open_project_dir_fd(paths)
    except Exception:
        return
    try:
        for candidate in (staging_name, *(staging_name + suffix for suffix in ("-wal", "-shm", "-journal"))):
            try:
                os.unlink(candidate, dir_fd=project_fd)
            except FileNotFoundError:
                pass
            except OSError:
                pass
    finally:
        os.close(project_fd)


def _publish_project_staging(paths: ProjectPaths, staging_name: str) -> None:
    """Fsync and atomically publish a private staging database by dir fd."""
    import stat as stat_module

    if windows_sqlite.is_windows():
        windows_sqlite.publish_project_staging(paths, staging_name)
        return
    project_fd = open_project_dir_fd(paths)
    try:
        try:
            staging_fd = os.open(
                staging_name,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
                dir_fd=project_fd,
            )
        except OSError as exc:
            raise ScopeDeniedError("暂存数据库不可安全打开") from exc
        try:
            info = os.fstat(staging_fd)
            if not stat_module.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ScopeDeniedError("暂存数据库必须是常规文件且无硬链接")
            os.fsync(staging_fd)
        finally:
            os.close(staging_fd)
        try:
            os.stat("project.db", dir_fd=project_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise InvalidStateError("项目数据库已存在，拒绝覆盖", field="project_id")
        _rename_noreplace(project_fd, staging_name, project_fd, "project.db")
        os.fsync(project_fd)
    finally:
        os.close(project_fd)


def init_project_db(paths: ProjectPaths) -> None:
    paths.ensure()
    if paths.project_db.is_symlink():
        raise InvalidStateError("项目数据库不允许符号链接", field="project_id")
    with project_publish_lock(paths):
        if paths.project_db.exists():
            conn = connect_project_db(paths, "project.db", must_exist=True)
            try:
                ensure_project_schema(conn)
            finally:
                conn.close()
            return
        staging_name = f".project.db.init-{uuid.uuid4().hex}"
        conn = None
        try:
            conn = connect_project_db(paths, staging_name)
            ensure_project_schema(conn)
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("PRAGMA journal_mode = DELETE")
            conn.close()
            conn = None
            _publish_project_staging(paths, staging_name)
        except BaseException:
            if conn is not None:
                conn.close()
            _cleanup_project_staging(paths, staging_name)
            raise


def init_checkpoint_db(paths: ProjectPaths) -> None:
    """The saver owns checkpoint DDL; this only validates the connection."""
    paths.ensure()
    conn = connect_project_db(paths, "checkpoints.db")
    conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


@dataclass(frozen=True)
class ProjectPaths:
    projects_root: Path
    project_id: str
    root: Path
    project_db: Path
    checkpoints_db: Path
    original_projects_root: Path | None = None

    @classmethod
    def for_project(cls, projects_root: Path, project_id: str) -> ProjectPaths:
        if not project_id or "/" in project_id or "\\" in project_id or project_id in {".", ".."}:
            raise InvalidInputError("project_id 含非法路径字符", field="project_id")
        if windows_sqlite.is_windows():
            windows_sqlite.validate_component(project_id, field="project_id")
        expanded = projects_root.expanduser()
        raw_root = expanded if expanded.is_absolute() else Path.cwd() / expanded
        root_base = raw_root.resolve(strict=False)
        candidate = root_base / project_id
        if candidate.is_symlink():
            raise ScopeDeniedError("项目根目录不允许符号链接", field="project_id")
        root = candidate.resolve(strict=False)
        if (
            root.name != project_id
            or root.parent != root_base
            or not root.is_relative_to(root_base)
        ):
            raise ScopeDeniedError("项目根目录逃逸受信 projects_root", field="project_id")
        return cls(
            projects_root=root_base,
            project_id=project_id,
            root=root,
            project_db=root / "project.db",
            checkpoints_db=root / "checkpoints.db",
            original_projects_root=raw_root,
        )

    @property
    def originals_root(self) -> Path:
        return self.root / "01_originals"

    def originals_lot(self, lot_id: str) -> Path:
        _validate_lot_dir(lot_id)
        return self.originals_root / lot_id

    def work_lot(self, lot_id: str) -> Path:
        _validate_lot_dir(lot_id)
        return self.root / "02_work" / lot_id

    def outputs_lot(self, lot_id: str) -> Path:
        _validate_lot_dir(lot_id)
        return self.root / "03_outputs" / lot_id

    def ensure(self) -> None:
        if windows_sqlite.is_windows():
            windows_sqlite.ensure_project_directories(
                self,
                (
                    self.root,
                    self.originals_root,
                    self.root / "02_work",
                    self.root / "03_outputs",
                ),
            )
            return
        for path in (
            self.root,
            self.originals_root,
            self.root / "02_work",
            self.root / "03_outputs",
        ):
            _mkdir_no_symlink(path)

    def lot_dirs(self, lot_id: str) -> None:
        if windows_sqlite.is_windows():
            windows_sqlite.ensure_project_directories(
                self,
                (self.originals_lot(lot_id), self.work_lot(lot_id), self.outputs_lot(lot_id)),
            )
            return
        _mkdir_no_symlink(self.originals_lot(lot_id))
        _mkdir_no_symlink(self.work_lot(lot_id))
        _mkdir_no_symlink(self.outputs_lot(lot_id))


def _validate_lot_dir(lot_id: str) -> None:
    if not lot_id or "/" in lot_id or "\\" in lot_id or lot_id in {".", ".."}:
        raise InvalidInputError("lot_id 含非法路径字符", field="lot_id")


def _mkdir_no_symlink(path: Path) -> None:
    if path.is_symlink():
        raise ScopeDeniedError(f"拒绝使用符号链接目录: {path.name}")
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise map_os_error(exc, operation="创建项目目录") from exc
    if path.is_symlink() or not path.is_dir():
        raise ScopeDeniedError(f"目录不安全或不是目录: {path.name}")


def open_project_dir_fd(paths: ProjectPaths) -> int:
    """Open `<projects_root>/<project_id>` with O_DIRECTORY|O_NOFOLLOW."""
    if windows_sqlite.is_windows():
        raise ScopeDeniedError("Windows 原生模式使用句柄绑定接口，不支持 POSIX 目录描述符")
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    root_fd = None
    try:
        root_fd = os.open(paths.projects_root, flags)
        project_fd = os.open(paths.project_id, flags, dir_fd=root_fd)
        return project_fd
    except OSError as exc:
        raise ScopeDeniedError(
            "项目根目录不可打开、不是目录或为符号链接", field="project_id"
        ) from exc
    finally:
        if root_fd is not None:
            os.close(root_fd)


def verify_project_databases(paths: ProjectPaths) -> None:
    require_project_sqlite_guard()
    if windows_sqlite.is_windows():
        windows_sqlite.verify_project_databases(paths)
        return
    # fstatat(AT_SYMLINK_NOFOLLOW) is lock-neutral.  Keep the directory probe
    # serialized with connect_project_db()'s fd-diff sampling so a replacement
    # cannot race the identity check.
    with _FD_PROBE_LOCK:
        _verify_project_databases_locked(paths)


def _verify_project_databases_locked(paths: ProjectPaths) -> None:
    project_fd = open_project_dir_fd(paths)
    try:
        import stat as stat_module

        for name in ("project.db", "checkpoints.db"):
            try:
                # fstatat is intentionally used instead of open+fstat+close.
                # Closing a same-inode probe fd can silently release another
                # thread's POSIX fcntl locks, corrupting a live WAL database.
                info = os.stat(name, dir_fd=project_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise map_os_error(exc, operation=f"校验 {name}", field=name) from exc
            if not stat_module.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ScopeDeniedError(f"{name} 必须是常规文件且无硬链接")
    finally:
        os.close(project_fd)


def open_project(projects_root: Path, project_id: str) -> tuple[ProjectPaths, sqlite3.Connection]:
    paths = ProjectPaths.for_project(projects_root, project_id)
    if paths.project_db.is_symlink() or paths.checkpoints_db.is_symlink():
        raise ScopeDeniedError("项目数据库文件不允许符号链接")
    if not paths.project_db.is_file():
        raise NotFoundError(f"项目不存在: {project_id}", field="project_id")
    verify_project_databases(paths)
    conn = connect_project_db(paths, "project.db", must_exist=True)
    ensure_project_schema(conn)
    row = conn.execute("SELECT project_id FROM projects LIMIT 1").fetchone()
    if row is None or row["project_id"] != project_id:
        conn.close()
        raise ScopeDeniedError("project.db 内项目标识与目录不一致")
    return paths, conn


def open_project_readonly(projects_root: Path, project_id: str) -> tuple[ProjectPaths, sqlite3.Connection]:
    """Open an existing project without migrations or filesystem side effects."""
    paths = ProjectPaths.for_project(projects_root, project_id)
    if paths.project_db.is_symlink() or paths.checkpoints_db.is_symlink():
        raise ScopeDeniedError("项目数据库文件不允许符号链接")
    if not paths.project_db.is_file():
        raise NotFoundError(f"项目不存在: {project_id}", field="project_id")
    if not windows_sqlite.is_windows():
        verify_project_databases(paths)
    conn = connect_project_db(paths, "project.db", must_exist=True, read_only=True)
    try:
        row = conn.execute("SELECT project_id FROM projects LIMIT 1").fetchone()
        if row is None or row["project_id"] != project_id:
            raise ScopeDeniedError("project.db 内项目标识与目录不一致")
    except BaseException:
        conn.close()
        raise
    return paths, conn
