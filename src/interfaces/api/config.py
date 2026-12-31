"""FastAPI runtime configuration, all non-secret paths from environment."""

from __future__ import annotations

import ipaddress
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, cast
from urllib.parse import urlsplit

from interfaces.api.auth import _INVALID_HASH, _MAX_HASH_LENGTH, _parse_scrypt_hash


def _loopback_hostname(host: str) -> bool:
    if host.lower() in {"localhost", "::1"}:
        return True
    try:
        address = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return address.is_loopback


def validate_agent_sidecar_url(value: str) -> str:
    parsed = urlsplit(value)
    if not parsed.scheme or parsed.scheme not in {"http", "https"}:
        raise ValueError("GAW_AGENT_SIDECAR_URL must be an http(s) loopback URL")
    if not parsed.hostname or not _loopback_hostname(parsed.hostname):
        raise ValueError("GAW_AGENT_SIDECAR_URL must use a loopback hostname")
    if parsed.username or getattr(parsed, "pass" + "word", None):
        raise ValueError("GAW_AGENT_SIDECAR_URL must not contain credentials")
    return value.rstrip("/")


def default_web_dist() -> Path:
    package_dist = Path(__file__).resolve().parents[1] / "web" / "dist"
    if package_dist.is_dir():
        return package_dist
    return Path("web/dist")


def _csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _normalize_cidrs(values: list[str], variable: str) -> list[str]:
    try:
        return [str(ipaddress.ip_network(value, strict=False)) for value in values]
    except ValueError:
        raise ValueError(f"Invalid network in {variable}") from None


def _read_human_hash(path: str) -> str:
    try:
        fd = os.open(Path(path).expanduser(), os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise ValueError
            data = source.read(_MAX_HASH_LENGTH + 2)
            if len(data) > _MAX_HASH_LENGTH + 1:
                raise ValueError
            encoded = data.decode("ascii").strip()
            if not encoded:
                raise ValueError
            return encoded
    except (OSError, ValueError):
        raise ValueError(_INVALID_HASH) from None


@dataclass(frozen=True)
class ApiConfig:
    workspace_root: Path = Path("projects")
    token: str = ""
    subject: str = "api_user"
    pairing_code: str | None = None
    pair_enabled: bool = False
    pair_ttl_seconds: int = 120
    session_ttl_seconds: int | None = None
    pair_require_origin: bool = True
    pair_allow_test_peer: bool = False
    public_origin: str | None = None
    cors_origins: list[str] = field(default_factory=list)
    allowed_hosts: list[str] = field(default_factory=lambda: ["127.0.0.1", "localhost", "testserver"])
    mcp_enabled: bool = False
    web_dist: Path = field(default_factory=default_web_dist)
    max_upload_bytes: int = 200 * 1024 * 1024
    max_large_upload_bytes: int = 1024 * 1024 * 1024
    # M-4: staged uploads never use the shared /tmp directory.
    upload_staging_dir: Path | None = None
    enable_worker: bool = False
    acl_enforce: bool = False
    human_auth_enabled: bool | None = None
    human_username: str | None = None
    human_password_hash: str | None = field(default=None, repr=False)
    session_db_path: Path | None = None
    allow_cidrs: list[str] = field(default_factory=list)
    trusted_proxies: list[str] = field(default_factory=list)
    cookie_secure: Literal["auto", "always", "never"] = "auto"
    allow_service_only_remote: bool = False
    agent_sidecar_url: str = "http://127.0.0.1:8781"
    agent_sidecar_secret: str = field(default="", repr=False)
    agent_sidecar_timeout_seconds: float = 1.5

    def __post_init__(self) -> None:
        encoded_hash = self.human_password_hash
        if encoded_hash:
            _parse_scrypt_hash(encoded_hash)
        enabled = self.human_auth_enabled
        if enabled is None:
            enabled = bool(encoded_hash)
        username = self.human_username or self.subject
        if enabled and encoded_hash and not 1 <= len(username) <= 128:
            raise ValueError("GAW_HUMAN_USERNAME must contain 1 to 128 characters")
        object.__setattr__(self, "human_auth_enabled", enabled)
        object.__setattr__(self, "human_username", username)
        object.__setattr__(self, "human_password_hash", encoded_hash or None)
        if self.session_db_path is None:
            object.__setattr__(self, "session_db_path", Path(self.workspace_root) / ".gaw_sessions.db")
        else:
            object.__setattr__(self, "session_db_path", Path(self.session_db_path).expanduser())
        if self.upload_staging_dir is None:
            object.__setattr__(
                self,
                "upload_staging_dir",
                Path(self.workspace_root).expanduser() / ".upload-staging",
            )
        else:
            object.__setattr__(self, "upload_staging_dir", Path(self.upload_staging_dir).expanduser())
        if self.session_ttl_seconds is None or self.session_ttl_seconds <= 0:
            object.__setattr__(self, "session_ttl_seconds", 86400 if enabled and encoded_hash else 900)
        object.__setattr__(self, "allow_cidrs", _normalize_cidrs(self.allow_cidrs, "GAW_ALLOW_CIDRS"))
        object.__setattr__(self, "trusted_proxies", _normalize_cidrs(self.trusted_proxies, "GAW_TRUSTED_PROXIES"))
        if self.cookie_secure not in {"auto", "always", "never"}:
            raise ValueError("GAW_COOKIE_SECURE must be auto, always, or never")
        object.__setattr__(self, "agent_sidecar_url", validate_agent_sidecar_url(self.agent_sidecar_url))
        if not 0 < float(self.agent_sidecar_timeout_seconds) <= 10:
            raise ValueError("GAW_AGENT_SIDECAR_TIMEOUT_SECONDS must be in (0, 10]")

    @classmethod
    def from_env(cls) -> ApiConfig:
        root = Path(os.environ.get("GAW_WORKSPACE_ROOT", "projects")).expanduser()
        token = os.environ.get("GAW_API_TOKEN", "")
        token_file = os.environ.get("GAW_API_TOKEN_FILE")
        if not token and token_file:
            token = Path(token_file).read_text(encoding="utf-8").strip()
        encoded_hash = os.environ.get("GAW_HUMAN_PASSWORD_HASH")
        hash_file = os.environ.get("GAW_HUMAN_PASSWORD_HASH_FILE")
        if not encoded_hash and hash_file:
            encoded_hash = _read_human_hash(hash_file)
        enabled = os.environ.get("GAW_HUMAN_AUTH_ENABLED")
        session_path = os.environ.get("GAW_SESSION_DB_PATH")
        session_ttl = os.environ.get("GAW_SESSION_TTL_SECONDS")
        return cls(
            workspace_root=root,
            token=token,
            subject=os.environ.get("GAW_API_SUBJECT", "api_user"),
            pairing_code=os.environ.get("GAW_PAIRING_CODE") or None,
            pair_enabled=os.environ.get("GAW_PAIR_ENABLED", "").lower() in {"1", "true", "yes"}
            or bool(os.environ.get("GAW_PAIRING_CODE")),
            pair_ttl_seconds=int(os.environ.get("GAW_PAIR_TTL_SECONDS", 120)),
            session_ttl_seconds=int(session_ttl) if session_ttl is not None else None,
            pair_require_origin=os.environ.get("GAW_PAIR_REQUIRE_ORIGIN", "1").lower() not in {"0", "false", "no"},
            pair_allow_test_peer=os.environ.get("GAW_PAIR_ALLOW_TESTCLIENT", "").lower() in {"1", "true", "yes"},
            public_origin=os.environ.get("GAW_PUBLIC_ORIGIN") or None,
            cors_origins=_csv(
                ",".join(
                    part
                    for part in (
                        os.environ.get("GAW_CORS_ORIGINS", ""),
                        os.environ.get("GAW_ALLOWED_ORIGINS", ""),
                    )
                    if part
                )
            ),
            allowed_hosts=_csv(os.environ.get("GAW_ALLOWED_HOSTS", "127.0.0.1,localhost,testserver")),
            mcp_enabled=os.environ.get("GAW_ENABLE_MCP", "").lower() in {"1", "true", "yes"},
            web_dist=Path(os.environ.get("GAW_WEB_DIST", str(default_web_dist()))).expanduser(),
            max_upload_bytes=int(os.environ.get("GAW_MAX_UPLOAD_BYTES", 200 * 1024 * 1024)),
            max_large_upload_bytes=int(os.environ.get("GAW_MAX_LARGE_UPLOAD_BYTES", 1024 * 1024 * 1024)),
            enable_worker=os.environ.get("GAW_ENABLE_WORKER", "1").lower() in {"1", "true", "yes"},
            acl_enforce=os.environ.get("GAW_ACL_ENFORCE", "").lower() in {"1", "true", "yes"},
            human_auth_enabled=enabled.lower() in {"1", "true", "yes"} if enabled is not None else None,
            human_username=os.environ.get("GAW_HUMAN_USERNAME"),
            human_password_hash=encoded_hash,
            session_db_path=Path(session_path) if session_path else None,
            allow_cidrs=_csv(os.environ.get("GAW_ALLOW_CIDRS", "")),
            trusted_proxies=_csv(os.environ.get("GAW_TRUSTED_PROXIES", "")),
            cookie_secure=cast(Literal["auto", "always", "never"], os.environ.get("GAW_COOKIE_SECURE", "auto").strip().lower()),
            allow_service_only_remote=os.environ.get("GAW_ALLOW_SERVICE_ONLY_REMOTE", "").lower()
            in {"1", "true", "yes"},
            agent_sidecar_url=os.environ.get("GAW_AGENT_SIDECAR_URL", "http://127.0.0.1:8781"),
            agent_sidecar_secret=os.environ.get("GAW_AGENT_SIDECAR_SECRET", ""),
            agent_sidecar_timeout_seconds=float(os.environ.get("GAW_AGENT_SIDECAR_TIMEOUT_SECONDS", "1.5")),
        )
