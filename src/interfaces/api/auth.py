"""Authentication for local pairing, human login, and session verification."""

from __future__ import annotations

import base64
import errno
import hashlib
import hmac
import ipaddress
import math
import os
import secrets
import sqlite3
import stat
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from core.errors import InvalidInputError, RateLimitError, ScopeDeniedError, UnauthenticatedError

SessionChannel = Literal["pair", "password"]

_SCRYPT_DEFAULTS = (2**15, 8, 3)
_SCRYPT_MAX_MEMORY = 64 * 1024 * 1024
_SCRYPT_MAX_WORK = 2**20
# Bound concurrent KDF memory use across clients and verifier instances.
_SCRYPT_WORKERS = threading.BoundedSemaphore(4)
_SCRYPT_SALT_BYTES = 16
_SCRYPT_DIGEST_BYTES = 32
_MAX_HASH_LENGTH = 256
_INVALID_HASH = "Invalid human password hash configuration"


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _decode_scrypt_part(value: str, *, minimum: int) -> bytes:
    raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    standard = base64.b64encode(raw).decode("ascii")
    urlsafe = base64.urlsafe_b64encode(raw).decode("ascii")
    if not minimum <= len(raw) <= 64 or value not in {
        standard,
        standard.rstrip("="),
        urlsafe,
        urlsafe.rstrip("="),
    }:
        raise ValueError
    return raw


def _parse_scrypt_hash(encoded_hash: str) -> tuple[tuple[int, int, int], bytes, bytes]:
    if not isinstance(encoded_hash, str) or len(encoded_hash) > _MAX_HASH_LENGTH or not encoded_hash.isascii():
        raise ValueError(_INVALID_HASH)
    try:
        algorithm, n_text, r_text, p_text, salt_text, digest_text = encoded_hash.split("$")
        if algorithm != "scrypt" or not all(value.isdecimal() for value in (n_text, r_text, p_text)):
            raise ValueError
        n, r, p = int(n_text), int(r_text), int(p_text)
        if (
            n < 2**14
            or n & (n - 1)
            or not 1 <= r <= 16
            or not 1 <= p <= 8
            or n >= 2 ** (16 * r)
            or 128 * n * r > _SCRYPT_MAX_MEMORY
            or n * r * p > _SCRYPT_MAX_WORK
        ):
            raise ValueError
        salt = _decode_scrypt_part(salt_text, minimum=_SCRYPT_SALT_BYTES)
        digest = _decode_scrypt_part(digest_text, minimum=_SCRYPT_DIGEST_BYTES)
    except ValueError:
        raise ValueError(_INVALID_HASH) from None
    return (n, r, p), salt, digest


def _derive_scrypt(
    value: str,
    params: tuple[int, int, int],
    salt: bytes,
    *,
    digest_bytes: int = _SCRYPT_DIGEST_BYTES,
) -> bytes:
    n, r, p = params
    with _SCRYPT_WORKERS:
        return hashlib.scrypt(
            value.encode("utf-8", errors="surrogatepass"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            maxmem=_SCRYPT_MAX_MEMORY + 1024 * 1024,
            dklen=digest_bytes,
        )


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(_SCRYPT_SALT_BYTES)
    digest = _derive_scrypt(password, _SCRYPT_DEFAULTS, salt)
    n, r, p = _SCRYPT_DEFAULTS
    return f"scrypt${n}${r}${p}${_b64url(salt)}${_b64url(digest)}"


class PasswordVerifier:
    def __init__(self, encoded_hash: str) -> None:
        self._params, self._salt, self._digest = _parse_scrypt_hash(encoded_hash)
        self._dummy_salt = secrets.token_bytes(len(self._salt))
        self._dummy_digest = secrets.token_bytes(len(self._digest))

    def verify(self, password: str, *, known_user: bool = True) -> bool:
        salt = self._salt if known_user else self._dummy_salt
        expected = self._digest if known_user else self._dummy_digest
        actual = _derive_scrypt(password, self._params, salt, digest_bytes=len(expected))
        return hmac.compare_digest(actual, expected) and known_user


def generate_pair_code() -> str:
    return _b64url(secrets.token_bytes(16))


def generate_session_token() -> str:
    return _b64url(secrets.token_bytes(32))


@dataclass(frozen=True)
class Principal:
    subject_id: str
    actor_type: Literal["human", "service", "agent"] = "human"
    channel: str = "http"
    capabilities: tuple[str, ...] = ()
    org_id: str = "default"
    delegated_by: str | None = None
    scoped_project_id: str | None = None
    scoped_lot_id: str | None = None


@dataclass
class _PairGrant:
    code_digest: str
    subject_id: str
    instance_id: str
    expires_at: float
    consumed_at: float | None = None


@dataclass
class _Session:
    digest: str
    subject_id: str
    instance_id: str
    expires_at: float
    channel: str
    org_id: str = "default"


@dataclass(frozen=True)
class _AgentRunToken:
    digest: str
    subject_id: str
    run_id: str
    delegated_by: str
    org_id: str
    project_id: str
    lot_id: str
    expires_at: float


def _is_private_group(gid: int, trusted_uids: set[int]) -> bool:
    import grp
    import pwd

    try:
        group = grp.getgrgid(gid)
    except KeyError:
        return False
    users = pwd.getpwall()
    trusted_names = {user.pw_name for user in users if user.pw_uid in trusted_uids}
    return set(group.gr_mem) <= trusted_names and all(
        user.pw_gid != gid or user.pw_uid in trusted_uids for user in users
    )


def _check_session_directory(fd: int, *, parent: bool, trusted_uids: set[int], private_groups: dict[int, bool]) -> None:
    info = os.fstat(fd)
    if info.st_uid not in trusted_uids:
        raise ScopeDeniedError("Unsafe session database directory")
    if not parent and info.st_mode & stat.S_ISVTX:
        return  # A sticky ancestor protects its service-owned child entry.
    if info.st_mode & stat.S_IWOTH:
        raise ScopeDeniedError("Unsafe session database directory")
    if info.st_mode & stat.S_IWGRP:
        if info.st_gid not in private_groups:
            private_groups[info.st_gid] = _is_private_group(info.st_gid, trusted_uids)
        if not private_groups[info.st_gid] or not hasattr(os, "getxattr"):
            raise ScopeDeniedError("Unsafe session database directory")
        try:
            os.getxattr(fd, "system.posix_acl_access")
        except OSError as exc:
            if exc.errno in {errno.ENODATA, errno.ENOTSUP}:
                return
            raise
        raise ScopeDeniedError("Unsafe session database directory")


def _check_session_file(parent_fd: int, name: str, *, uid: int, create: bool = False, optional: bool = False) -> None:
    def check(info: os.stat_result) -> None:
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != uid:
            raise ScopeDeniedError("Unsafe session database file")

    try:
        check(os.stat(name, dir_fd=parent_fd, follow_symlinks=False))
    except FileNotFoundError:
        if optional:
            return
        if not create:
            raise
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    if create:
        flags |= os.O_CREAT
    try:
        fd = os.open(name, flags, 0o600, dir_fd=parent_fd)
    except FileNotFoundError:
        if optional:
            return
        raise
    try:
        info = os.fstat(fd)
        if optional and info.st_nlink == 0:
            return  # Another process committed and removed this journal.
        check(info)
        if stat.S_IMODE(info.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


class SqliteSessionStore:
    """Persistent human sessions with digest-only tokens and fixed expiry."""

    # POSIX record locks are process-wide. Closing a validation descriptor for
    # this inode while another store connection is active can release its locks.
    _connection_lock = threading.Lock()

    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time) -> None:
        if os.name != "posix":
            raise ScopeDeniedError("Session database requires POSIX file protections")
        path = Path(path).expanduser()
        if not path.name or ".." in path.parts:
            raise ScopeDeniedError("Unsafe session database path")
        self.path = path.absolute()
        self._clock = clock
        with self._connection(create=True) as connection:
            if connection.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
                raise ScopeDeniedError("Unable to initialize session database")
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS sessions (
                    token_digest TEXT PRIMARY KEY NOT NULL CHECK (
                        typeof(token_digest) = 'text'
                        AND length(CAST(token_digest AS BLOB)) = 64
                        AND length(token_digest) = 64
                        AND token_digest NOT GLOB '*[^0-9a-f]*'
                    ),
                    subject_id TEXT NOT NULL,
                    actor_type TEXT NOT NULL CHECK (actor_type = 'human'),
                    channel TEXT NOT NULL CHECK (channel IN ('pair', 'password')),
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    revoked_at REAL,
                    last_seen_at REAL NOT NULL,
                    org_id TEXT
                );
                CREATE INDEX IF NOT EXISTS sessions_subject
                    ON sessions (subject_id) WHERE revoked_at IS NULL;
            """)
            columns = {row[1] for row in connection.execute("PRAGMA table_info(sessions)").fetchall()}
            if "org_id" not in columns:
                # Old session rows must remain org_id IS NULL (fail-closed on resolve).
                connection.execute("ALTER TABLE sessions ADD COLUMN org_id TEXT")

    def _prepare_path(self, *, create: bool) -> None:
        # Protect each ancestor against replacement by other users before
        # passing the pathname to SQLite, which opens its own DB and journals.
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        uid = os.geteuid()
        trusted_uids = {uid, 0}
        private_groups: dict[int, bool] = {}
        dir_fd = os.open(self.path.anchor, flags)
        try:
            for part in self.path.parts[1:-1]:
                _check_session_directory(dir_fd, parent=False, trusted_uids=trusted_uids, private_groups=private_groups)
                try:
                    child_fd = os.open(part, flags, dir_fd=dir_fd)
                except FileNotFoundError:
                    if not create:
                        raise
                    try:
                        os.mkdir(part, 0o700, dir_fd=dir_fd)
                    except FileExistsError:
                        pass
                    child_fd = os.open(part, flags, dir_fd=dir_fd)
                os.close(dir_fd)
                dir_fd = child_fd
            _check_session_directory(dir_fd, parent=True, trusted_uids=trusted_uids, private_groups=private_groups)
            for suffix in ("-journal", "-wal", "-shm"):
                _check_session_file(dir_fd, self.path.name + suffix, optional=True, uid=uid)
            _check_session_file(dir_fd, self.path.name, create=create, uid=uid)
        finally:
            os.close(dir_fd)

    @contextmanager
    def _connection(self, *, create: bool = False) -> Iterator[sqlite3.Connection]:
        with self._connection_lock:
            try:
                self._prepare_path(create=create)
            except OSError:
                raise ScopeDeniedError("Unable to open session database safely") from None
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True)) as connection:
                with connection:
                    yield connection

    def issue(self, token: str, subject_id: str, *, channel: SessionChannel, ttl: int, org_id: str = "default") -> None:
        clean_org = str(org_id or "").strip()
        if not clean_org:
            raise InvalidInputError("会话组织标识不能为空", field="org_id")
        with self._connection() as connection:
            now = self._clock()
            connection.execute(
                """INSERT INTO sessions (
                       token_digest, subject_id, actor_type, channel,
                       created_at, expires_at, revoked_at, last_seen_at, org_id
                   ) VALUES (?, ?, 'human', ?, ?, ?, NULL, ?, ?)""",
                (_digest(token), subject_id, channel, now, now + ttl, now, clean_org),
            )

    def resolve(self, token: str) -> Principal | None:
        with self._connection() as connection:
            now = self._clock()
            row = connection.execute(
                """UPDATE sessions SET last_seen_at = MAX(last_seen_at, ?)
                   WHERE token_digest = ? AND revoked_at IS NULL AND expires_at > ?
                     AND org_id IS NOT NULL AND length(trim(org_id)) > 0
                   RETURNING subject_id, actor_type, channel, org_id""",
                (now, _digest(token), now),
            ).fetchone()
        return (
            Principal(subject_id=row[0], actor_type=row[1], channel=row[2], org_id=str(row[3]).strip()) if row else None
        )

    def revoke_subject(self, subject_id: str) -> int:
        with self._connection() as connection:
            return connection.execute(
                """UPDATE sessions SET revoked_at = ?
                   WHERE subject_id = ? AND revoked_at IS NULL""",
                (self._clock(), subject_id),
            ).rowcount

    def revoke_token(self, token: str) -> int:
        with self._connection() as connection:
            return connection.execute(
                """UPDATE sessions SET revoked_at = ?
                   WHERE token_digest = ? AND revoked_at IS NULL""",
                (self._clock(), _digest(token)),
            ).rowcount

    def revoke_all(self) -> int:
        with self._connection() as connection:
            return connection.execute(
                "UPDATE sessions SET revoked_at = ? WHERE revoked_at IS NULL",
                (self._clock(),),
            ).rowcount


class AuthRegistry:
    def __init__(
        self,
        *,
        master_token: str,
        master_subject: str,
        instance_id: str = "local",
        pair_ttl_seconds: int = 120,
        session_ttl_seconds: int = 900,
        clock: Callable[[], float] = time.monotonic,
        session_store: SqliteSessionStore | None = None,
    ) -> None:
        self.master_token = master_token
        self.master_subject = master_subject
        self.instance_id = instance_id
        self.pair_ttl_seconds = pair_ttl_seconds
        self.session_ttl_seconds = session_ttl_seconds
        self.clock = clock
        self.session_store = session_store
        self._lock = threading.RLock()
        self._grants: dict[str, _PairGrant] = {}
        self._sessions: dict[str, _Session] = {}
        self._agent_runs: dict[str, _AgentRunToken] = {}
        self._attempts: dict[str, list[float]] = {}
        self._instance_attempts: list[float] = []

    def issue_agent_run_token(
        self,
        subject_id: str,
        *,
        org_id: str,
        project_id: str,
        lot_id: str,
        delegated_by: str,
        run_id: str = "",
        ttl: int = 900,
    ) -> str:
        clean_org = str(org_id or "").strip()
        clean_project = str(project_id or "").strip()
        clean_lot = str(lot_id or "").strip()
        clean_delegated = str(delegated_by or "").strip()
        if not clean_org or not clean_project or not clean_lot or not clean_delegated:
            raise InvalidInputError("Run-Scoped Token 必须绑定组织、项目、标包与发起人", field="agent_scope")
        if ttl <= 0 or ttl > 3600:
            raise InvalidInputError("Run-Scoped Token TTL 必须在 1..3600 秒", field="ttl")
        token = "gaw_agent_" + generate_session_token()
        digest = _digest(token)
        with self._lock:
            self._agent_runs[digest] = _AgentRunToken(
                digest=digest,
                subject_id=subject_id,
                run_id=str(run_id or ""),
                delegated_by=clean_delegated,
                org_id=clean_org,
                project_id=clean_project,
                lot_id=clean_lot,
                expires_at=self.clock() + ttl,
            )
        return token

    def revoke_agent_run(self, run_id: str) -> int:
        with self._lock:
            keys = [key for key, value in self._agent_runs.items() if value.run_id and value.run_id == run_id]
            for key in keys:
                self._agent_runs.pop(key, None)
            return len(keys)

    def issue_pair_grant(self, code: str, subject_id: str) -> None:
        now = self.clock()
        with self._lock:
            self._grants[_digest(code)] = _PairGrant(
                code_digest=_digest(code),
                subject_id=subject_id,
                instance_id=self.instance_id,
                expires_at=now + self.pair_ttl_seconds,
            )

    def _rate_limit(self, peer: str, now: float) -> None:
        attempts = [stamp for stamp in self._attempts.get(peer, []) if now - stamp < 60]
        instance = [stamp for stamp in self._instance_attempts if now - stamp < 60]
        if len(attempts) >= 5 or len(instance) >= 20:
            raise RateLimitError("配对尝试过于频繁")
        attempts.append(now)
        instance.append(now)
        self._attempts[peer] = attempts
        self._instance_attempts = instance

    def consume_pair(self, code: str, *, peer: str) -> Principal:
        now = self.clock()
        with self._lock:
            self._rate_limit(peer, now)
            grant = self._grants.get(_digest(code))
            if (
                grant is None
                or grant.instance_id != self.instance_id
                or grant.consumed_at is not None
                or grant.expires_at <= now
            ):
                raise UnauthenticatedError("配对码无效或已过期")
            grant.consumed_at = now
            return Principal(grant.subject_id, actor_type="human", channel="pair")

    def issue_session(self, subject_id: str, *, channel: SessionChannel = "pair", org_id: str = "default") -> str:
        clean_org = str(org_id or "").strip()
        if not clean_org:
            raise InvalidInputError("会话组织标识不能为空", field="org_id")
        token = generate_session_token()
        with self._lock:
            if self.session_store is not None:
                self.session_store.issue(
                    token,
                    subject_id,
                    channel=channel,
                    ttl=self.session_ttl_seconds,
                    org_id=clean_org,
                )
            else:
                digest = _digest(token)
                self._sessions[digest] = _Session(
                    digest=digest,
                    subject_id=subject_id,
                    instance_id=self.instance_id,
                    expires_at=self.clock() + self.session_ttl_seconds,
                    channel=channel,
                    org_id=clean_org,
                )
        return token

    def resolve(self, token: str) -> Principal | None:
        if not token:
            return None
        if self.master_token and secrets.compare_digest(token.encode(), self.master_token.encode()):
            return Principal(self.master_subject, actor_type="service", channel="master")
        if token.startswith("gaw_agent_"):
            digest = _digest(token)
            with self._lock:
                agent_token = self._agent_runs.get(digest)
                if agent_token is None or agent_token.expires_at <= self.clock():
                    self._agent_runs.pop(digest, None)
                    return None
                return Principal(
                    subject_id=agent_token.subject_id,
                    actor_type="agent",
                    channel="agent_run",
                    org_id=agent_token.org_id,
                    delegated_by=agent_token.delegated_by,
                    scoped_project_id=agent_token.project_id,
                    scoped_lot_id=agent_token.lot_id,
                )
        if self.session_store is not None:
            return self.session_store.resolve(token)
        digest = _digest(token)
        with self._lock:
            session = self._sessions.get(digest)
            if session is None or session.expires_at <= self.clock():
                self._sessions.pop(digest, None)
                return None
            return Principal(session.subject_id, actor_type="human", channel=session.channel, org_id=session.org_id)

    def revoke_token(self, token: str) -> int:
        digest = _digest(token)
        with self._lock:
            agent_count = int(self._agent_runs.pop(digest, None) is not None)
            if self.session_store is not None:
                return self.session_store.revoke_token(token) + agent_count
            return int(self._sessions.pop(digest, None) is not None) + agent_count

    def revoke_subject(self, subject_id: str) -> None:
        with self._lock:
            if self.session_store is not None:
                self.session_store.revoke_subject(subject_id)
            for digest, session in list(self._sessions.items()):
                if session.subject_id == subject_id:
                    self._sessions.pop(digest, None)
            for digest, agent_token in list(self._agent_runs.items()):
                if agent_token.subject_id == subject_id or agent_token.delegated_by == subject_id:
                    self._agent_runs.pop(digest, None)
            for digest, grant in list(self._grants.items()):
                if grant.subject_id == subject_id:
                    self._grants.pop(digest, None)


@dataclass
class _LoginWindow:
    failures: deque[float] = field(default_factory=deque)
    pending: int = 0


class LoginRateLimiter:
    _LIMIT = 5
    _WINDOW_SECONDS = 60

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._windows: dict[tuple[str, ...], _LoginWindow] = {}
        self._failures: deque[tuple[float, tuple[str, ...], tuple[str, ...]]] = deque()

    def _discard_empty_window(self, key: tuple[str, ...], window: _LoginWindow) -> None:
        if not window.failures and not window.pending:
            del self._windows[key]

    def attempt(self, client_ip: str, username: str, verify: Callable[[], bool]) -> bool:
        keys = ((client_ip,), (client_ip, username))
        with self._lock:
            now = self._clock()
            cutoff = now - self._WINDOW_SECONDS
            while self._failures and self._failures[0][0] <= cutoff:
                _, ip_key, user_key = self._failures.popleft()
                for key in (ip_key, user_key):
                    window = self._windows[key]
                    window.failures.popleft()
                    self._discard_empty_window(key, window)
            retry_after = 0
            for key in keys:
                window = self._windows.get(key)
                if window is not None and len(window.failures) + window.pending >= self._LIMIT:
                    wait = math.ceil(window.failures[0] - cutoff) if window.failures else 1
                    retry_after = max(retry_after, wait)
            if retry_after:
                raise RateLimitError("登录尝试过于频繁", details={"retry_after": retry_after})
            for key in keys:
                if key not in self._windows:
                    self._windows[key] = _LoginWindow()
                self._windows[key].pending += 1

        verified = None
        try:
            verified = bool(verify())
            return verified
        finally:
            with self._lock:
                if verified is False:
                    failed_at = self._clock()
                    self._failures.append((failed_at, *keys))
                for key in keys:
                    window = self._windows[key]
                    window.pending -= 1
                    if verified is False:
                        window.failures.append(failed_at)
                    self._discard_empty_window(key, window)


def is_loopback_peer(peer: str, *, allow_test_peer: bool = False) -> bool:
    if allow_test_peer and peer == "testclient":
        return True
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return address.is_loopback
