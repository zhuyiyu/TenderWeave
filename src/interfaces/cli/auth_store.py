"""Human CLI session store with fail-closed file permissions.

Layout: ``{"<server-origin>": {"token": "...", "subject": "...",
"actor_type": "human", "expires_at": <epoch seconds>}}``.

The directory is forced to ``0700`` and the file is opened with
``O_NOFOLLOW`` and ``0600``; tokens are never echoed to stdout/stderr.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from core.errors import ScopeDeniedError
from interfaces.cli.client import CliError, EXIT_INTERNAL, EXIT_SECURITY, normalize_origin


def session_path(override: Path | None = None) -> Path:
    if override is not None:
        return override.expanduser()
    configured = os.environ.get("GAW_SESSION_FILE")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".config" / "gaw" / "cli-sessions.json"


def _open_flags(base: int) -> int:
    return base | getattr(os, "O_NOFOLLOW", 0)


def _ensure_directory(directory: Path) -> None:
    if os.name == "nt":
        from core.storage.platform import windows_acl

        try:
            windows_acl.ensure_private_directory(directory)
        except ScopeDeniedError as exc:
            raise CliError("会话目录不安全（需为普通目录且仅当前用户私有 ACL）", code="SCOPE_DENIED",
                           exit_code=EXIT_SECURITY) from exc
        return
    try:
        stat = directory.lstat()
    except FileNotFoundError:
        directory.mkdir(parents=True, mode=0o700)
        stat = directory.lstat()
    if directory.is_symlink() or not directory.is_dir():
        raise CliError("会话目录不安全（必须是普通目录）", code="SCOPE_DENIED",
                       exit_code=EXIT_SECURITY)
    if stat.st_mode & 0o077:
        os.chmod(directory, 0o700)


def _read_all(path: Path) -> dict[str, Any]:
    if os.name == "nt":
        from core.storage.platform import windows_acl

        try:
            raw = windows_acl.read_private_file(path, max_bytes=4 * 1024 * 1024)
        except FileNotFoundError:
            return {}
        except ScopeDeniedError as exc:
            raise CliError("会话文件不可读、非普通文件或私有 ACL 权限过宽", code="SCOPE_DENIED",
                           exit_code=EXIT_SECURITY, details={"reason": type(exc).__name__}) from exc
    else:
        try:
            descriptor = os.open(path, _open_flags(os.O_RDONLY), 0o600)
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise CliError("会话文件不可读或为符号链接", code="SCOPE_DENIED",
                           exit_code=EXIT_SECURITY, details={"reason": type(exc).__name__}) from exc
        try:
            stat = os.fstat(descriptor)
            if stat.st_mode & 0o077:
                raise CliError("会话文件权限过宽，请设置为 0600", code="SCOPE_DENIED",
                               exit_code=EXIT_SECURITY)
            raw = os.read(descriptor, 4 * 1024 * 1024)
        finally:
            os.close(descriptor)
    if not raw.strip():
        return {}
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise CliError("会话文件内容损坏，请执行 gaw auth logout --all 后重新登录",
                       code="SESSION_FILE_INVALID", exit_code=EXIT_INTERNAL) from exc
    if not isinstance(payload, dict):
        raise CliError("会话文件结构不合法", code="SESSION_FILE_INVALID", exit_code=EXIT_INTERNAL)
    return {str(key): value for key, value in payload.items() if isinstance(value, dict)}


def _write_all(path: Path, payload: dict[str, Any]) -> None:
    _ensure_directory(path.parent)
    body = (json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    if os.name == "nt":
        from core.storage.platform import windows_acl

        try:
            windows_acl.write_private_file(path, body)
        except ScopeDeniedError as exc:
            raise CliError("会话文件不可安全写入或私有 ACL 设置失败", code="SCOPE_DENIED",
                           exit_code=EXIT_SECURITY, details={"reason": type(exc).__name__}) from exc
        return
    try:
        descriptor = os.open(path, _open_flags(os.O_WRONLY | os.O_CREAT | os.O_TRUNC), 0o600)
    except OSError as exc:
        raise CliError("会话文件不可写或为符号链接", code="SCOPE_DENIED",
                       exit_code=EXIT_SECURITY, details={"reason": type(exc).__name__}) from exc
    try:
        os.fchmod(descriptor, 0o600)
        os.write(descriptor, body)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _is_expired(entry: dict[str, Any]) -> bool:
    expires_at = entry.get("expires_at")
    try:
        return expires_at is not None and float(expires_at) <= time.time()
    except (TypeError, ValueError):
        return True


def _prune(payload: dict[str, Any]) -> dict[str, Any]:
    return {origin: entry for origin, entry in payload.items() if not _is_expired(entry)}


def save_session(
    server_origin: str,
    *,
    token: str,
    subject: str,
    actor_type: str = "human",
    expires_in: int = 0,
    session_file: Path | None = None,
) -> dict[str, Any]:
    origin = normalize_origin(server_origin)
    path = session_path(session_file)
    payload = _prune(_read_all(path))
    entry = {
        "token": token,
        "subject": subject,
        "actor_type": actor_type,
        "expires_at": int(time.time()) + max(0, int(expires_in)),
    }
    payload[origin] = entry
    _write_all(path, payload)
    return {"origin": origin, "subject": subject, "actor_type": actor_type,
            "expires_at": entry["expires_at"], "path": str(path)}


def get_session(server_origin: str, *, session_file: Path | None = None) -> dict[str, Any] | None:
    origin = normalize_origin(server_origin)
    payload = _prune(_read_all(session_path(session_file)))
    entry = payload.get(origin)
    if entry is None:
        return None
    token = str(entry.get("token") or "")
    if not token:
        return None
    return {
        "origin": origin,
        "token": token,
        "subject": str(entry.get("subject") or ""),
        "actor_type": str(entry.get("actor_type") or "human"),
        "expires_at": entry.get("expires_at"),
    }


def delete_session(server_origin: str | None = None, *, all_sessions: bool = False,
                   session_file: Path | None = None) -> dict[str, Any]:
    path = session_path(session_file)
    payload = _prune(_read_all(path)) if path.exists() or path.is_symlink() else {}
    if all_sessions:
        removed = list(payload)
        payload = {}
    else:
        if not server_origin:
            raise CliError("需要服务地址或 --all", code="INVALID_INPUT", exit_code=EXIT_SECURITY)
        origin = normalize_origin(server_origin)
        removed = [origin] if origin in payload else []
        payload.pop(origin, None)
    if path.exists() or path.is_symlink():
        _write_all(path, payload)
    return {"removed": removed, "remaining": sorted(payload)}


def status(*, session_file: Path | None = None) -> dict[str, Any]:
    path = session_path(session_file)
    payload = _prune(_read_all(path))
    return {
        "path": str(path),
        "sessions": [
            {
                "origin": origin,
                "subject": str(entry.get("subject") or ""),
                "actor_type": str(entry.get("actor_type") or "human"),
                "expires_at": entry.get("expires_at"),
                "has_token": bool(entry.get("token")),
            }
            for origin, entry in sorted(payload.items())
        ],
    }
