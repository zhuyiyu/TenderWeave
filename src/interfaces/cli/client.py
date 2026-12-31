"""V1.4 CLI transport: HTTP server mode, isolated local mode, exit codes.

This module owns the machine-facing contract shared by every V1.4 command:

* ``stdout`` receives exactly one JSON object when ``--json`` is set;
* progress, warnings and diagnostics always go to ``stderr``;
* failures map onto the stable exit codes ``0/2/3/4/5/6``.
"""

from __future__ import annotations

import functools
import hashlib
import inspect
import json
import os
import sqlite3
import sys
import time
import uuid
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
import typer
from pydantic import ValidationError
from typer import exceptions as typer_exceptions
from typer._click import exceptions as typer_click_exceptions

from core.errors import ChecksBlockedError, DomainError, ScopeDeniedError, map_os_error
from core.models import ActorContext, Scope
from core.services.core import CoreService
from core.services.outbound_http import EngineConstraint, engine_context
from core.storage.platform import windows_sqlite
from interfaces.cli.envelope import (
    EXIT_HUMAN, EXIT_INPUT, EXIT_INTERNAL, EXIT_OK, EXIT_SECURITY, EXIT_UPSTREAM,
    EXIT_WARNINGS, EXIT_VERIFY_FAILED, finalize_result, payload_exit_code,
)

_HUMAN_GATE_CODES = {"CONFIRMATION_REQUIRED", "HUMAN_LOCKED_CONFLICT", "ZONE_LOCKED"}
_SECURITY_CODES = {
    "UNAUTHENTICATED", "SCOPE_DENIED", "ORIGINALS_READ_ONLY", "OVERRIDE_CONFIRMATION_REQUIRED",
    "WRITING_PROMPT_BLOCKED", "ACTIVE_CONTENT_REJECTED", "AUTH_REQUIRED", "FORBIDDEN",
    "STYLE_DESENSITIZATION_BLOCKED", "BANNED_MODEL",
}
_INPUT_CODES = {
    "INVALID_INPUT", "NOT_FOUND", "STALE_REVISION", "INVALID_STATE", "IDEMPOTENCY_CONFLICT",
    "VALIDATION_ERROR", "METHOD_NOT_ALLOWED", "TENDER_CHAPTER_EXTRACT_UNAVAILABLE",
    "TENDER_RESUME_UNAVAILABLE", "TENDER_WARNINGS_UNAVAILABLE", "NOT_IMPLEMENTED_IN_WAVE1",
}
_UPSTREAM_CODES = {
    "MODEL_NOT_CONFIGURED", "UPSTREAM_RATE_LIMITED", "TENDER_DEADLINE_EXCEEDED",
    "TIMEOUT", "CONNECTION_FAILED", "SETTINGS_PROBE_TIMEOUT", "SETTINGS_STORE_UNAVAILABLE",
    "RATE_LIMITED", "BUSY", "UPSTREAM_UNAVAILABLE", "QUICK_WORKSPACE_EXPIRED",
}
_UPSTREAM_PREFIXES = ("SETTINGS_UPSTREAM_", "UPSTREAM_", "MODEL_")
DEFAULT_HTTP_READ_TIMEOUT_S = 300.0
MAX_HTTP_TIMEOUT_S = 3600.0


def _env_default_http_timeout() -> float:
    raw = os.environ.get("GAW_CLI_HTTP_TIMEOUT_S", "").strip()
    try:
        value = float(raw) if raw else DEFAULT_HTTP_READ_TIMEOUT_S
    except ValueError:
        value = DEFAULT_HTTP_READ_TIMEOUT_S
    return max(30.0, min(value, MAX_HTTP_TIMEOUT_S))


def _build_http_timeout(read_s: float) -> httpx.Timeout:
    clamped = max(30.0, min(float(read_s), MAX_HTTP_TIMEOUT_S))
    return httpx.Timeout(
        connect=min(30.0, max(15.0, clamped * 0.1)),
        read=clamped,
        write=max(60.0, min(300.0, clamped)),
        pool=30.0,
    )
class CliError(Exception):
    """A machine-addressable failure with a stable V1.4 exit code."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "CLI_ERROR",
        exit_code: int = EXIT_INTERNAL,
        details: dict[str, Any] | None = None,
        retryable: bool = False,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.exit_code = exit_code
        self.details = details or {}
        self.retryable = retryable
        self.request_id = request_id

    def payload(self) -> dict[str, Any]:
        return {
            "ok": False,
            "exit_code": self.exit_code if self.exit_code in {2, 3, 4, 5, 6} else EXIT_INTERNAL,
            "error_code": self.code,
            "code": self.code,
            "message": self.message,
            "request_id": self.request_id,
            "retryable": self.retryable,
            "details": self.details,
        }


def exit_code_for_code(code: str, *, http_status: int | None = None) -> int:
    normalized = (code or "").upper()
    if normalized in _HUMAN_GATE_CODES or normalized in _SECURITY_CODES:
        return EXIT_HUMAN
    if normalized in _UPSTREAM_CODES or normalized.startswith(_UPSTREAM_PREFIXES):
        return EXIT_UPSTREAM
    if normalized in _INPUT_CODES or normalized.startswith("INVALID_"):
        return EXIT_INPUT
    if http_status is not None:
        if http_status in {401, 403}:
            return EXIT_HUMAN
        if http_status in {400, 404, 409, 413, 415, 422, 429}:
            return EXIT_INPUT
        if http_status in {502, 503, 504}:
            return EXIT_UPSTREAM
        if http_status >= 500:
            return EXIT_INTERNAL
    return EXIT_INTERNAL


def _coerce_exit_code(value: Any) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return EXIT_INTERNAL
    return parsed if parsed in {2, 3, 4, EXIT_WARNINGS, 6} else EXIT_INTERNAL


def exit_code_for_exception(exc: BaseException) -> int:
    if isinstance(exc, CliError):
        return _coerce_exit_code(exc.exit_code)
    if isinstance(exc, ValidationError):
        return EXIT_INPUT
    if isinstance(exc, ChecksBlockedError):
        code = str(getattr(exc, "code", "") or "").upper()
        return EXIT_HUMAN if code in _HUMAN_GATE_CODES else EXIT_VERIFY_FAILED
    if isinstance(exc, PermissionError):
        return EXIT_HUMAN
    if isinstance(exc, DomainError):
        code = str(getattr(exc, "code", "") or "")
        if code:
            mapped = exit_code_for_code(code, http_status=getattr(exc, "http_status", None))
            if mapped != EXIT_INTERNAL:
                return mapped
        legacy = _coerce_exit_code(getattr(exc, "cli_exit", EXIT_INTERNAL))
        if legacy in {2, 3, EXIT_WARNINGS, 6}:
            return legacy
        return EXIT_INTERNAL
    if isinstance(exc, (TimeoutError, httpx.TimeoutException, httpx.ConnectError)):
        return EXIT_UPSTREAM
    return EXIT_INTERNAL


def normalize_origin(server: str) -> str:
    parsed = urlsplit(server.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise CliError("服务地址必须是 http(s)://主机[:端口]", code="INVALID_SERVER_URL",
                       exit_code=EXIT_INPUT, details={"server": server})
    host = parsed.hostname.lower()
    port = parsed.port
    netloc = host if port is None else f"{host}:{port}"
    return urlunsplit((parsed.scheme, netloc, "", "", ""))


@dataclass
class CliContext:
    root: Path = field(default_factory=lambda: Path("./projects"))
    server: str | None = None
    token_file: Path | None = None
    as_human: bool = False
    json_output: bool = False
    wait: bool = False
    timeout: int = 0
    idempotency_key: str | None = None
    bypass_cache: bool = False
    out: Path | None = None
    operator: str = "local_user"
    approver: str | None = None
    project_id: str | None = None
    lot_id: str | None = None
    offline_fixture: bool = False
    engine: str = "agent"
    session_file: Path | None = None
    _service: CoreService | None = field(default=None, init=False, repr=False)
    _http: httpx.Client | None = field(default=None, init=False, repr=False)

    # -- identity -------------------------------------------------------

    def actor(self) -> ActorContext:
        operator = self.operator
        return ActorContext(
            operator=operator,
            approver=self.approver or operator,
            actor_type="human",
            request_id="cli",
        )

    def scope(self, project_id: str | None = None, lot_id: str | None = None) -> Scope:
        project = project_id or self.project_id or os.environ.get("GAW_PROJECT_ID")
        lot = lot_id or self.lot_id or os.environ.get("GAW_LOT_ID") or "LOT-01"
        if not project:
            raise CliError("缺少 --project（或 TW_PROJECT_ID）", code="INVALID_INPUT",
                           exit_code=EXIT_INPUT, details={"field": "project_id"})
        return Scope(project_id=project, lot_id=lot)

    def operation_key(self) -> str:
        if self.idempotency_key:
            return self.idempotency_key
        self.idempotency_key = f"CLI-{uuid.uuid4()}"
        return self.idempotency_key

    def reset(self) -> None:
        """Drop per-invocation cached transports (tests reuse this process)."""
        self._service = None
        self._http = None

    # -- local isolated mode -------------------------------------------

    def local(self) -> CoreService:
        if self.server:
            raise CliError("该命令在 --server 模式下不可用", code="LOCAL_ONLY",
                           exit_code=EXIT_INPUT)
        if self._service is not None:
            return self._service
        model = None
        if self.offline_fixture:
            from core.fixture_model import build_fixture_model

            model = build_fixture_model()
        if windows_sqlite.is_windows():
            windows_sqlite.ensure_root_directory(self.root)
        else:
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            if not self.root.is_symlink():
                os.chmod(self.root, 0o700)
        self._service = CoreService(projects_root=self.root, model=model)
        self._service.settings.initialize()
        return self._service

    # -- server mode ----------------------------------------------------

    def http(self) -> httpx.Client:
        if not self.server:
            raise CliError("该命令需要 --server（或 TW_SERVER_URL）", code="SERVER_REQUIRED",
                           exit_code=EXIT_INPUT)
        if self._http is None:
            token = resolve_token(self.server, token_file=self.token_file, as_human=self.as_human,
                                  session_file=self.session_file)
            headers = {"Accept": "application/json", "User-Agent": "tw-cli/v1.4"}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            self._http = httpx.Client(
                base_url=self.server.rstrip("/"),
                headers=headers,
                timeout=_build_http_timeout(
                    self.timeout if self.timeout > 0 else _env_default_http_timeout()),
                follow_redirects=False,
            )
        return self._http

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        files: dict[str, Any] | list[tuple[str, Any]] | None = None,
        data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        expect_json: bool = True,
        timeout: float | None = None,
    ) -> Any:
        client = self.http()
        request_headers: dict[str, str] = dict(headers or {})
        if method.upper() in {"POST", "PUT", "PATCH", "DELETE"}:
            request_headers["Idempotency-Key"] = self.operation_key()
        if json_body is not None:
            payload = dict(json_body)
            if ("/workbench/" in path and not path.endswith(("/rag/search", "/rag/reindex"))
                    and method.upper() in {"POST", "PUT", "PATCH"}):
                payload.setdefault("operation_key", self.operation_key())
        else:
            payload = None
        try:
            base_timeout = (self.timeout if self.timeout > 0
                            else _env_default_http_timeout())
            request_timeout = (_build_http_timeout(timeout)
                               if timeout is not None and timeout > base_timeout else None)
            response = client.request(
                method, path, params=params, json=payload, files=files, data=data,
                **({"timeout": request_timeout} if request_timeout is not None else {}),
                headers=request_headers,
            )
        except httpx.TimeoutException as exc:
            raise CliError("服务端请求超时", code="TIMEOUT", exit_code=EXIT_UPSTREAM,
                           retryable=True) from exc
        except httpx.HTTPError as exc:
            raise CliError("无法连接服务端，请检查 --server 与网络", code="CONNECTION_FAILED",
                           exit_code=EXIT_UPSTREAM, retryable=True,
                           details={"reason": type(exc).__name__}) from exc
        if response.status_code >= 400:
            raise _response_error(response)
        if not expect_json:
            return response.content
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError as exc:
            raise CliError("服务端返回了非 JSON 响应", code="INVALID_RESPONSE",
                           exit_code=EXIT_UPSTREAM) from exc

    def upload(
        self,
        method: str,
        path: str,
        *,
        files: list[tuple[str, tuple[str, bytes, str]]],
        data: dict[str, Any],
        timeout: float | None = None,
    ) -> Any:
        return self.request(method, path, files=files, data=data, timeout=timeout)

    def request_sse(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
    ) -> list[Any]:
        client = self.http()
        payload = dict(json_body or {})
        headers = {"Accept": "text/event-stream", "Idempotency-Key": self.operation_key()}
        events: list[Any] = []
        try:
            with client.stream(method, path, json=payload, headers=headers) as response:
                if response.status_code >= 400:
                    response.read()
                    raise _response_error(response)
                for line in response.iter_lines():
                    if not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if not raw or raw == "[DONE]":
                        continue
                    try:
                        event = json.loads(raw)
                    except ValueError:
                        event = {"type": "text", "text": raw}
                    events.append(event)
                    delta = event.get("delta") if isinstance(event, dict) else None
                    if isinstance(delta, str) and delta:
                        sys.stderr.write(delta)
                        sys.stderr.flush()
        except httpx.HTTPError as exc:
            raise CliError("副驾驶流式连接中断", code="CONNECTION_FAILED", exit_code=EXIT_UPSTREAM,
                           retryable=True, details={"reason": type(exc).__name__}) from exc
        if events:
            sys.stderr.write("\n")
            sys.stderr.flush()
        return events

    # -- long-running task ---------------------------------------------

    def wait_task(self, scope: Scope, task_id: str, *, default_timeout: int) -> dict[str, Any]:
        timeout = self.timeout if self.timeout > 0 else default_timeout
        deadline = None if timeout <= 0 else time.monotonic() + timeout
        base = f"/api/v1/projects/{scope.project_id}/lots/{scope.lot_id}/workbench/tasks/{task_id}"
        delay = 1.0
        last_state = ""
        while True:
            task = self.request("GET", base)
            state = str(task.get("state") or "")
            if state != last_state:
                _progress(f"任务 {task_id} 状态：{state}")
                last_state = state
            progress = task.get("progress_json") or task.get("progress") or {}
            if isinstance(progress, dict) and progress:
                message = progress.get("message") or progress.get("phase")
                if message:
                    _progress(f"[{task_id}] {message}")
            if state in {"completed", "completed_with_warnings", "failed", "cancelled"}:
                return task
            if deadline is not None and time.monotonic() >= deadline:
                raise CliError(
                    f"等待任务超时（{timeout}s）", code="TIMEOUT", exit_code=EXIT_UPSTREAM,
                    retryable=True, details={"task_id": task_id, "state": state,
                                             "status_url": base},
                )
            time.sleep(delay)
            delay = min(3.0, delay * 1.5)


_RUNTIME = CliContext()


def runtime() -> CliContext:
    return _RUNTIME


def configure(**kwargs: Any) -> CliContext:
    reset_http = any(key in kwargs for key in ("timeout", "server", "token_file", "session_file"))
    if reset_http:
        old = _RUNTIME._http
        _RUNTIME._http = None
        if old is not None:
            old.close()
    for key, value in kwargs.items():
        if hasattr(_RUNTIME, key):
            setattr(_RUNTIME, key, value)
    return _RUNTIME


_SAFE_VALIDATION_CTX = {
    "max_length", "min_length", "pattern", "gt", "ge", "lt", "le",
    "multiple_of", "max_digits", "decimal_places",
}


def _safe_validation_errors(exc: ValidationError) -> list[dict[str, Any]]:
    """Keep loc/type/msg and scalar limit hints, never raw inputs or ctx text."""
    safe_errors: list[dict[str, Any]] = []
    for item in exc.errors(include_url=False):
        safe: dict[str, Any] = {}
        for key in ("loc", "type", "msg"):
            if key in item:
                value = item[key]
                if key == "loc" and isinstance(value, (list, tuple)):
                    safe[key] = [part if isinstance(part, (str, int)) else "?" for part in value]
                elif isinstance(value, (str, int, float, bool)):
                    safe[key] = str(value)[:300] if key == "msg" else value
        ctx = item.get("ctx")
        if isinstance(ctx, dict):
            safe_ctx = {}
            for key, value in ctx.items():
                if key not in _SAFE_VALIDATION_CTX:
                    continue
                if (isinstance(value, (int, float, bool))
                        or (isinstance(value, str) and len(value) <= 120)):
                    safe_ctx[key] = value
            if safe_ctx:
                safe["ctx"] = safe_ctx
        safe_errors.append(safe)
    return safe_errors


def _write_result(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
    sys.stdout.flush()


def _make_error_payload(
    *,
    code: str,
    message: str,
    exit_code: int,
    details: dict[str, Any] | None = None,
    retryable: bool = False,
    request_id: str | None = None,
) -> dict[str, Any]:
    safe_details = dict(details or {})
    actions = safe_details.get("next_actions")
    return {
        "ok": False,
        "exit_code": _coerce_exit_code(exit_code),
        "error_code": code,
        "code": code,
        "message": message,
        "request_id": request_id,
        "retryable": bool(retryable),
        "details": safe_details,
        "next_actions": [dict(item) for item in actions if isinstance(item, dict)] if isinstance(actions, list) else [],
    }


def build_error_payload(exc: BaseException) -> dict[str, Any]:
    """Project any business, parsing or internal failure into one typed error payload."""
    if isinstance(exc, CliError):
        return _make_error_payload(
            code=exc.code, message=exc.message, exit_code=exc.exit_code,
            details=exc.details, retryable=exc.retryable, request_id=exc.request_id,
        )
    if isinstance(exc, ValidationError):
        return _make_error_payload(
            code="INVALID_INPUT", message="输入字段校验失败", exit_code=EXIT_INPUT,
            details={"errors": _safe_validation_errors(exc)},
        )
    if isinstance(exc, typer_click_exceptions.ClickException):
        code = (
            "INVALID_INPUT"
            if isinstance(exc, typer_click_exceptions.UsageError) or getattr(exc, "exit_code", 2) == 2
            else "INTERNAL_ERROR"
        )
        details: dict[str, Any] = {"exception": type(exc).__name__}
        param_hint = getattr(exc, "param_hint", None)
        if param_hint:
            details["param_hint"] = str(param_hint)
        return _make_error_payload(
            code=code, message=exc.format_message(),
            exit_code=EXIT_INPUT if code == "INVALID_INPUT" else EXIT_INTERNAL, details=details,
        )
    if isinstance(exc, PermissionError):
        return _make_error_payload(code="SCOPE_DENIED", message="权限不足", exit_code=EXIT_HUMAN)
    if isinstance(exc, sqlite3.Error):
        return _make_error_payload(
            code="INVALID_STATE", message="数据库操作失败：路径、权限或状态受限", exit_code=EXIT_INPUT,
        )
    if isinstance(exc, OSError):
        return build_error_payload(map_os_error(exc, operation="CLI 文件操作"))
    if isinstance(exc, (DomainError, ChecksBlockedError)):
        details = getattr(exc, "details", {}) or {}
        return _make_error_payload(
            code=str(getattr(exc, "code", "CLI_ERROR") or "CLI_ERROR"),
            message=str(getattr(exc, "message", "") or exc),
            exit_code=exit_code_for_exception(exc),
            details=details if isinstance(details, dict) else {},
            retryable=bool(getattr(exc, "retryable", False)),
        )
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code:
        details = getattr(exc, "details", {}) or {}
        msg_zh = details.get("message_zh") if isinstance(details, dict) else None
        return _make_error_payload(
            code=code, message=str(msg_zh or str(exc) or code),
            exit_code=exit_code_for_code(
                code, http_status=getattr(exc, "status", None) or getattr(exc, "http_status", None)
            ),
            details=details if isinstance(details, dict) else {},
            retryable=bool(getattr(exc, "retryable", False)),
            request_id=getattr(exc, "request_id", None),
        )
    return _make_error_payload(
        code="INTERNAL_ERROR", message="内部错误，请附 request_id 反馈",
        exit_code=EXIT_INTERNAL, details={"exception": type(exc).__name__}, retryable=False,
    )


def emit_error_payload(exc: BaseException) -> int:
    result, code = finalize_result(build_error_payload(exc), project_fields=False)
    _write_result(result)
    return code


_DRY_RUN_OUTPUT_PARAMS = ("out", "out_dir", "output")
_DRY_RUN_EXPORT_HINTS = ("export", "p2p", "pdf-book", "tech-proof", "fill-letters")
_DRY_RUN_MODEL_CLI_PATHS = frozenset({
    ("rag", "search"), ("rag", "reindex"), ("copilot", "chat"),
    ("draft", "rewrite"), ("draft", "audit-rubric"), ("tender", "extract"),
    ("tender", "extract-chapter"), ("review", "fresh-check"), ("review", "run"),
    ("style", "extract"), ("style", "confirm"), ("deviation", "draft"),
})
# Commands that emit their own domain-level --dry-run report (e.g. per-fact
# comparisons) instead of the generic zero-side-effect plan.
_DRY_RUN_DOMAIN_REPORT_PATHS = frozenset({("tender", "compare-external")})
# Local read-only commands whose complete handler path performs no SQLite open,
# settings initialization, chmod/mkdir, temp file, or network I/O.
_DRY_RUN_LOCAL_PURE_READ_PATHS = frozenset({
    ("actions", "manifest"),
    ("auth", "status"),
    ("review", "diff"),
    ("review", "scoped-audit"),
    ("style", "check-clean"),
    ("tender", "intake"),
    ("vendors", "audit-batch"),
})


def _current_cli_path() -> tuple[str, ...]:
    try:
        from typer._click.globals import get_current_context

        ctx = get_current_context(silent=True)
    except Exception:
        ctx = None
    if ctx is None:
        return ()
    names: list[str] = []
    current = ctx
    while current is not None and getattr(current, "parent", None) is not None:
        name = getattr(getattr(current, "command", None), "name", None) or getattr(current, "info_name", None)
        if name:
            names.append(str(name))
        current = current.parent
    return tuple(reversed(names))


def _dry_run_output_paths(func: Callable[..., Any], kwargs: dict[str, Any]) -> list[str]:
    paths = [str(value) for name in _DRY_RUN_OUTPUT_PARAMS
             if (value := kwargs.get(name)) is not None]
    try:
        declared = inspect.signature(func).parameters
    except (TypeError, ValueError):
        declared = {}
    if "out" in declared and runtime().out is not None:
        runtime_out = str(runtime().out)
        if runtime_out not in paths:
            paths.append(runtime_out)
    return paths


def _build_dry_run_plan(func: Callable[..., Any], kwargs: dict[str, Any]) -> dict[str, Any] | None:
    """Return a structured zero-side-effect plan for writes or any --out export."""
    from core.actions.registry import READ_ONLY_CLI_PATHS, resolve_cli_action

    cli_path = _current_cli_path()
    if cli_path in _DRY_RUN_DOMAIN_REPORT_PATHS:
        return None
    spec = resolve_cli_action(cli_path) if cli_path else None
    if spec is not None:
        action_id, read_only = spec.action_id, spec.read_only
        requires_confirmation, cli_only = spec.requires_confirmation, spec.cli_only
        sensitive_fields = list(spec.sensitive_fields)
        capability = spec.capability
    else:
        action_id = ".".join(cli_path) if cli_path else getattr(func, "__name__", "unknown")
        read_only = bool(cli_path) and cli_path in READ_ONLY_CLI_PATHS
        requires_confirmation = cli_only = False
        sensitive_fields = []
        capability = ""
    outputs = _dry_run_output_paths(func, kwargs)
    is_export = capability == "artifact.export" or (
        bool(cli_path) and any(hint in cli_path[-1] for hint in _DRY_RUN_EXPORT_HINTS)
    )
    requires_model = cli_path in _DRY_RUN_MODEL_CLI_PATHS
    writes_files = bool(outputs) or is_export
    if (read_only and not writes_files and not requires_model
            and (bool(runtime().server) or cli_path in _DRY_RUN_LOCAL_PURE_READ_PATHS)):
        return None
    return {
        "ok": True, "dry_run": True, "action_id": action_id, "cli_path": list(cli_path),
        "read_only": read_only, "requires_confirmation": requires_confirmation,
        "cli_only": cli_only, "sensitive_fields": sensitive_fields,
        "planned_changes": [{"action": action_id, "status": "planned",
                             "writes_files": writes_files, "outputs": outputs}],
        "side_effects": {"files": outputs, "database": False, "tasks": False,
                         "events": False, "model_calls": False},
        "message": "预演模式：未写入文件、数据库、任务队列与事件流，未调用模型",
    }


def guard_command(func: Callable[..., Any] | None = None, *, dry_run_plan: bool = True) -> Any:
    """Wrap a Typer callback with the single CLI exit-code and dry-run contract.

    ``dry_run_plan=True`` (default) emits the generic dry-run plan when applicable;
    ``dry_run_plan=False`` lets the callback emit its own native dry-run/error receipt.
    """

    def decorate(callback: Callable[..., Any]) -> Callable[..., Any]:
        if getattr(callback, "__gaw_guarded__", False):
            return callback

        @functools.wraps(callback)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            take_exit_hint()
            try:
                engine = runtime().engine if runtime().engine in {"agent", "api"} else "agent"
                cli_path = _current_cli_path()
                label = ".".join(cli_path) or getattr(callback, "__name__", "cli")
                with engine_context(EngineConstraint(engine=engine, action=label)):
                    if engine == "agent":
                        _guard_agent_mode(cli_path, label)
                    result = _invoke_guarded(callback, dry_run_plan, args, kwargs)
            except typer.Exit:
                take_exit_hint()
                raise
            except Exception as exc:
                code = emit_error_payload(exc)
                raise typer.Exit(code) from exc
            hint = take_exit_hint()
            if hint:
                raise typer.Exit(hint)
            return result

        wrapper.__gaw_guarded__ = True
        wrapper.__gaw_original__ = callback
        return wrapper

    return decorate(func) if func is not None else decorate


def _guard_agent_mode(cli_path: tuple[str, ...], label: str) -> None:
    from core.actions.registry import supports_agent_engine

    if runtime().server and (not cli_path or cli_path[0] != "auth"):
        nxt = [{"type": "use_local_root", "label": "去掉 --server，改用 --root 本地隔离目录运行"},
               {"type": "explicit_engine_api", "label": "如确需远程服务批跑，显式传 --engine api", "engine": "api"}]
        raise CliError("零 API（--engine agent）模式当前仅支持本地 --root 执行，未协商远程服务端引擎协议，未调用旧端点",
                       code="AGENT_SERVER_UNSUPPORTED", exit_code=EXIT_INPUT,
                       details={"engine": "agent", "cli_path": list(cli_path), "next_actions": nxt})
    if supports_agent_engine(cli_path):
        return
    nxt = [
        {"type": "explicit_engine_api", "label": "显式在子命令前加 --engine api 走原模型批跑（会调用已配置模型）",
         "engine": "api", "cli_path": list(cli_path)},
        {"type": "use_work_packet", "label": "拆标/选型/回稿核验可改用 tw work prepare --kind <supported_kinds>"},
    ]
    from core.services.workbench.agent_work import supported_kinds
    kinds = supported_kinds()
    raise CliError(
        f"命令 {label} 暂未接入零 API（--engine agent）模式；未执行任何模型或外网调用，也绝不自动切换付费 API",
        code="AGENT_COMMAND_UNSUPPORTED", exit_code=EXIT_INPUT,
        details={"engine": "agent", "cli_path": list(cli_path), "work_state": "agent_not_integrated",
                 "supported_kinds": kinds,
                 "hint": f"可在子命令前显式加 --engine api 使用原模型 API 批跑；零 API 任务包支持 --kind {', '.join(kinds)}（用 tw work prepare/apply/finish）",
                 "next_actions": nxt},
    )


def _invoke_guarded(callback: Callable[..., Any], dry_run_plan: bool, args: tuple[Any, ...],
                    kwargs: dict[str, Any]) -> Any:
    from interfaces.cli.envelope import dry_run_enabled

    if dry_run_plan and dry_run_enabled():
        plan = _build_dry_run_plan(callback, kwargs)
        if plan is not None:
            emit(plan)
            hint = take_exit_hint()
            if hint:
                raise typer.Exit(hint)
            return None
    return callback(*args, **kwargs)


class CliGroup(typer.core.TyperGroup):
    """Single process exit boundary: parse errors also emit one typed JSON result."""

    def main(self, *args: Any, **kwargs: Any) -> Any:
        standalone = bool(kwargs.pop("standalone_mode", True))
        try:
            result = super().main(*args, standalone_mode=False, **kwargs)
        except typer_click_exceptions.ClickException as exc:
            if not standalone:
                raise
            raise SystemExit(emit_error_payload(exc)) from exc
        except typer_exceptions.Abort as exc:
            if not standalone:
                raise
            raise SystemExit(
                emit_error_payload(CliError("操作已中止", code="OPERATION_ABORTED", exit_code=EXIT_INPUT))
            ) from exc
        except (EOFError, KeyboardInterrupt) as exc:
            if not standalone:
                raise
            raise SystemExit(130) from exc
        except Exception as exc:
            if not standalone:
                raise
            raise SystemExit(emit_error_payload(exc)) from exc
        if not standalone:
            return result
        raise SystemExit(result if isinstance(result, int) else 0)


def _response_error(response: httpx.Response) -> CliError:
    code = f"HTTP_{response.status_code}"
    message = response.reason_phrase or "服务端返回错误"
    details: dict[str, Any] = {}
    request_id = response.headers.get("x-request-id")
    retryable = False
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        detail = body.get("detail")
        if isinstance(detail, dict):
            code = str(detail.get("code") or body.get("code") or code)
            message = str(detail.get("message") or body.get("message") or message)
            retryable = bool(detail.get("retryable", body.get("retryable", False)))
            inner = detail.get("details")
            details = inner if isinstance(inner, dict) else {}
        else:
            code = str(body.get("code") or code)
            message = str(body.get("message") or body.get("detail") or message)
            retryable = bool(body.get("retryable", False))
            inner = body.get("details")
            details = inner if isinstance(inner, dict) else {}
    if response.status_code == 409 and code.startswith("HTTP_"):
        code = "INVALID_STATE"
    return CliError(
        message, code=code, exit_code=exit_code_for_code(code, http_status=response.status_code),
        details=details, retryable=retryable, request_id=request_id,
    )


def resolve_token(
    server: str,
    *,
    token_file: Path | None = None,
    as_human: bool = False,
    session_file: Path | None = None,
) -> str | None:
    """Resolve credentials without ever echoing them.

    Precedence: explicit human session (when ``--as-human``), then
    ``TW_API_TOKEN`` (falling back to ``TW_AGENT_TOKEN`` injected for
    external Agents) / ``--token-file``, then the stored human session.
    """
    from interfaces.cli.auth_store import get_session

    origin = normalize_origin(server)
    if as_human:
        session = get_session(origin, session_file=session_file)
        if session is None:
            raise CliError("未找到人类登录会话，请先执行 tw auth login-session",
                           code="UNAUTHENTICATED", exit_code=EXIT_SECURITY)
        return str(session.get("token") or "") or None
    env_token = os.environ.get("GAW_API_TOKEN", "").strip() or os.environ.get("GAW_AGENT_TOKEN", "").strip()
    if env_token:
        return env_token
    if token_file is not None:
        return read_token_file(token_file)
    session = get_session(origin, session_file=session_file)
    return str(session.get("token") or "") if session else None


def read_token_file(path: Path) -> str:
    candidate = path.expanduser()
    if os.name == "nt":
        from core.storage.platform import windows_acl

        try:
            raw = windows_acl.read_private_file(candidate, max_bytes=4 * 1024 * 1024)
        except FileNotFoundError as exc:
            raise CliError("令牌文件不存在", code="INVALID_INPUT", exit_code=EXIT_INPUT,
                           details={"field": "token_file"}) from exc
        except ScopeDeniedError as exc:
            raise CliError("令牌文件不可读、非普通文件或私有 ACL 权限过宽", code="SCOPE_DENIED",
                           exit_code=EXIT_SECURITY, details={"reason": type(exc).__name__}) from exc
        lines = raw.decode("utf-8", errors="strict").splitlines()
        token = lines[0].strip() if lines else ""
        if not token:
            raise CliError("令牌文件为空", code="UNAUTHENTICATED", exit_code=EXIT_SECURITY)
        return token
    try:
        stat = candidate.lstat()
    except FileNotFoundError as exc:
        raise CliError("令牌文件不存在", code="INVALID_INPUT", exit_code=EXIT_INPUT,
                       details={"field": "token_file"}) from exc
    if candidate.is_symlink():
        raise CliError("令牌文件不允许是符号链接", code="SCOPE_DENIED", exit_code=EXIT_SECURITY)
    if stat.st_mode & 0o077:
        raise CliError("令牌文件权限过宽，请设置为 0600", code="SCOPE_DENIED", exit_code=EXIT_SECURITY)
    token = candidate.read_text(encoding="utf-8", errors="strict").splitlines()[0].strip()
    if not token:
        raise CliError("令牌文件为空", code="UNAUTHENTICATED", exit_code=EXIT_SECURITY)
    return token


def _progress(message: str) -> None:
    sys.stderr.write(message + "\n")
    sys.stderr.flush()


def note_progress(message: str) -> None:
    """Public stderr progress helper for CLI command modules."""
    _progress(message)


def emit(payload: Any, *, read_only: bool = False) -> None:
    result, code = finalize_result(payload, read_only=read_only)
    _write_result(result)
    note_exit_code(code)


_EXIT_HINT = EXIT_OK


def note_exit_code(code: int) -> None:
    global _EXIT_HINT
    if code != EXIT_OK:
        _EXIT_HINT = code


def note_exit(payload: Any) -> None:
    note_exit_code(payload_exit_code(payload))


def take_exit_hint() -> int:
    global _EXIT_HINT
    code = _EXIT_HINT
    _EXIT_HINT = EXIT_OK
    return code


def validate_out_bytes(path: Path, data: bytes) -> None:
    suffix = path.suffix.lower()
    if not data:
        raise CliError("导出内容为空，已放弃写入", code="EXPORT_EMPTY", exit_code=EXIT_INTERNAL)
    if suffix in {".docx", ".xlsx", ".pptx"}:
        if not data.startswith(b"PK\x03\x04"):
            raise CliError("导出文件格式校验失败（缺少 ZIP 头）", code="EXPORT_INVALID",
                           exit_code=EXIT_INTERNAL)
        import io

        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                if not archive.namelist():
                    raise CliError("导出文件为空压缩包", code="EXPORT_INVALID",
                                   exit_code=EXIT_INTERNAL)
        except zipfile.BadZipFile as exc:
            raise CliError("导出文件不是合法的 Office 文档", code="EXPORT_INVALID",
                           exit_code=EXIT_INTERNAL) from exc
    elif suffix == ".json":
        try:
            json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise CliError("导出 JSON 无法解析", code="EXPORT_INVALID", exit_code=EXIT_INTERNAL) from exc


def atomic_write(path: Path, data: bytes) -> dict[str, Any]:
    if windows_sqlite.is_windows():
        target = Path(os.path.abspath(str(path.expanduser())))
        validate_out_bytes(target, data)
        windows_sqlite.write_private_file_atomic(target, data, overwrite=True, label="导出文件")
    else:
        target = path.expanduser().resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        validate_out_bytes(target, data)
        temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, target)
        except BaseException:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
            raise
    return {
        "path": str(target),
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }
