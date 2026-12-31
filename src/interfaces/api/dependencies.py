"""Trusted API identity, request network and scope dependencies."""

from __future__ import annotations

import ipaddress
import re
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlsplit
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from core.models import ActorContext, Scope
from core.contracts.workflow import TaskView
from core.security.error_projection import project_error, project_settings_error
from interfaces.api.auth import Principal
from interfaces.api.body_limit import is_settings_request
from interfaces.api.config import ApiConfig


_SESSION_COOKIE = "gaw_session"
_AUTH_LOGIN_PATH = "/api/v1/auth/login"
_REQUEST_ORG: ContextVar[str] = ContextVar("gaw_request_org", default="default")


def _actor(config: ApiConfig) -> ActorContext:
    return ActorContext(operator=config.subject, approver=None, actor_type="service", request_id="api")


def _unauthorized(detail: str = "Bearer token required") -> HTTPException:
    return HTTPException(
        status_code=401,
        detail={"code": "UNAUTHENTICATED", "message": detail, "retryable": False},
        headers={"WWW-Authenticate": "Bearer"},
    )


def _bearer_token(request: Request) -> str:
    values = request.headers.getlist("authorization")
    if len(values) != 1:
        raise _unauthorized()
    scheme, _, token = values[0].partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        raise _unauthorized()
    return token


def _credentials(request: Request) -> tuple[str, Literal["bearer", "cookie"]]:
    if "authorization" in request.headers:
        return _bearer_token(request), "bearer"
    return request.cookies.get(_SESSION_COOKIE, ""), "cookie"


def enforce_agent_scope(principal: Principal, project_id: str, lot_id: str) -> None:
    """Run-Scoped Agent Token 只能访问签发时绑定的组织/项目/标包。"""
    if principal.actor_type != "agent":
        return
    if (
        principal.scoped_project_id != project_id
        or principal.scoped_lot_id != lot_id
        or not str(principal.org_id or "").strip()
    ):
        from core.errors import ScopeDeniedError

        raise ScopeDeniedError(
            "Agent 令牌越过项目/标包/组织授权边界",
            field="scope",
            details={
                "project_id": project_id,
                "lot_id": lot_id,
                "scoped_project_id": principal.scoped_project_id,
                "scoped_lot_id": principal.scoped_lot_id,
                "org_id": principal.org_id,
            },
        )


_AGENT_LOT_PATH_RE = re.compile(r"^/api/v1/projects/(?P<pid>[^/]+)/lots/(?P<lid>[^/]+)(?P<rest>/.*)?$")
_AGENT_STYLE_PROFILE_RE = re.compile(r"^/api/v1/style/profiles/[^/]+$")
_AGENT_GLOBAL_READ_PATHS = frozenset({"/api/v1/actions/manifest", "/api/v1/assets"})
_HUMAN_ONLY_SUFFIXES = (
    "/confirm",
    "/style/confirm-drafts",
    "/decision",
    "/disposition",
    "/unlock",
    "/gaps/apply",
    "/apply-objective-fixes",
    "/undo-objective-fixes",
)


def enforce_agent_route_policy(principal: Principal, method: str, path: str) -> None:
    """Run-Scoped Agent Token 默认拒绝白名单外路由。"""
    if principal.actor_type != "agent":
        return
    verb = method.upper()
    if verb == "OPTIONS":
        return
    from core.errors import ScopeDeniedError

    norm = path.rstrip("/") or "/"
    if is_human_only_agent_path(norm, verb):
        raise ScopeDeniedError("该动作仅限具名自然人确认，Agent 令牌已拒绝", field="actor_type")
    org_id = str(principal.org_id or "").strip()
    if org_id and verb == "GET":
        if (
            norm in _AGENT_GLOBAL_READ_PATHS
            or norm == "/api/v1/style/profiles"
            or _AGENT_STYLE_PROFILE_RE.fullmatch(norm) is not None
        ):
            return
    match = _AGENT_LOT_PATH_RE.fullmatch(norm)
    if match is not None and org_id:
        rest = match.group("rest") or ""
        if (
            match.group("pid") == str(principal.scoped_project_id or "")
            and match.group("lid") == str(principal.scoped_lot_id or "")
            and rest != "/agent"
            and not rest.startswith("/agent/")
            and not is_human_only_agent_path(norm, verb)
        ):
            return
    raise ScopeDeniedError("Agent 令牌无权访问该路由或越过授权边界", field="scope")


def is_human_only_agent_path(path: str, method: str) -> bool:
    """确认/拍板类端点永远只能由具名自然人令牌触发。"""
    if method.upper() == "OPTIONS":
        return False
    norm = path.rstrip("/") or "/"
    if norm.endswith(_HUMAN_ONLY_SUFFIXES):
        return True
    return re.search(r"/workbench/gaps/[^/]+/apply$", norm) is not None


@dataclass(frozen=True)
class _AuthenticatedRequest:
    principal: Principal
    token: str = field(repr=False)
    via: Literal["bearer", "cookie"]

    def actor(self) -> ActorContext:
        return ActorContext(
            operator=self.principal.subject_id,
            approver=self.principal.subject_id if self.principal.actor_type == "human" else None,
            actor_type=self.principal.actor_type,
            request_id="http",
            org_id=self.principal.org_id,
            delegated_by=self.principal.delegated_by,
        )


def _authenticate(request: Request) -> _AuthenticatedRequest:
    cached = getattr(request.state, "authenticated", None)
    if cached is not None:
        return cached
    registry = request.app.state.auth
    token, via = _credentials(request)
    principal = registry.resolve(token)
    if principal is None or (via == "cookie" and principal.actor_type != "human"):
        if via == "cookie" and not token and not registry.master_token and registry.session_store is None:
            raise HTTPException(
                status_code=503,
                detail={"code": "UNAVAILABLE", "message": "API token not configured", "retryable": False},
            )
        raise _unauthorized("Invalid or expired credentials")
    authenticated = _AuthenticatedRequest(principal=principal, token=token, via=via)
    request.state.authenticated = authenticated
    if str(principal.org_id or "").strip():
        _REQUEST_ORG.set(str(principal.org_id).strip())
    return authenticated


def _require_auth(request: Request) -> ActorContext:
    actor = _authenticate(request).actor()
    if is_settings_request(request.scope) and not request.app.state.settings_available:
        raise _settings_unavailable()
    return actor


def _settings_unavailable() -> HTTPException:
    status, payload = project_settings_error("SETTINGS_STORE_UNAVAILABLE")
    return HTTPException(status, detail=payload)


def _ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if "%" in value:
        raise ValueError("IP zone identifiers are unsupported")
    address = ipaddress.ip_address(value)
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def _origin(scheme: str, authority: str) -> tuple[str, str]:
    if scheme not in {"http", "https"} or any(c.isspace() or c in "/\\?#@,%" for c in authority):
        raise ValueError("Invalid origin authority")
    parsed = urlsplit(f"{scheme}://{authority}")
    hostname = parsed.hostname
    if not hostname or (":" in hostname and not authority.startswith("[")):
        raise ValueError("Invalid origin host")
    port = parsed.port
    host = f"[{hostname}]" if ":" in hostname else hostname
    if port is not None and port != (443 if scheme == "https" else 80):
        host = f"{host}:{port}"
    return f"{scheme}://{host}", hostname


@dataclass(frozen=True)
class _RequestNetwork:
    direct_peer: str
    client_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None
    origin: str
    hostname: str
    secure: bool
    proxied: bool


def _forwarded_values(request: Request, name: str) -> list[str]:
    return [item.strip() for value in request.headers.getlist(name) for item in value.split(",")]


def _forwarded_value(request: Request, name: str, hops: int, default: str) -> str:
    values = _forwarded_values(request, name)
    if not values:
        return default
    if len(values) == 1:
        return values[0]
    if len(values) < hops:
        raise ValueError("Incomplete forwarded metadata")
    return values[-hops]


def _request_network(
    request: Request, trusted_proxies: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]
) -> _RequestNetwork:
    direct_peer = request.client.host if request.client else "unknown"
    try:
        client_ip = _ip(direct_peer)
    except ValueError:
        client_ip = None
    trusted_peer = client_ip is not None and any(client_ip in net for net in trusted_proxies)
    forwarded = any(key == "forwarded" or key.startswith("x-forwarded-") for key in request.headers.keys())
    hosts = request.headers.getlist("host")
    if len(hosts) != 1:
        raise ValueError("A single Host header is required")
    scheme, authority = request.scope["scheme"], hosts[0]
    if trusted_peer:
        # A configured proxy address is never evidence of the original client's IP.
        client_ip = None
        chain = _forwarded_values(request, "x-forwarded-for")
        for hops, value in enumerate(reversed(chain), start=1):
            hop = _ip(value)
            if any(hop in net for net in trusted_proxies):
                continue
            client_ip = hop
            scheme = _forwarded_value(request, "x-forwarded-proto", hops, scheme).lower()
            authority = _forwarded_value(request, "x-forwarded-host", hops, authority)
            break
        if chain and client_ip is None:
            raise ValueError("Forwarded chain has no client address")
    origin, hostname = _origin(scheme, authority)
    return _RequestNetwork(
        direct_peer=direct_peer,
        client_ip=client_ip,
        origin=origin,
        hostname=hostname,
        secure=scheme == "https",
        proxied=trusted_peer or forwarded,
    )


def _same_origin(request: Request) -> bool:
    values = request.headers.getlist("origin")
    if len(values) != 1:
        return False
    scheme, separator, authority = values[0].partition("://")
    if not separator:
        return False
    try:
        origin, _ = _origin(scheme.lower(), authority)
    except ValueError:
        return False
    return origin == request.state.network.origin


def _cookie_secure(request: Request) -> bool:
    policy = request.app.state.config.cookie_secure
    return policy == "always" or (policy == "auto" and request.state.network.secure)


def _auth_denial(message: str, *, status: int = 403) -> JSONResponse:
    return JSONResponse(
        {"code": "SCOPE_DENIED", "message": message, "retryable": False},
        status_code=status,
        headers={"Cache-Control": "no-store"},
    )


def _scope(project_id: str, lot_id: str) -> Scope:
    try:
        return Scope(project_id=project_id, lot_id=lot_id, org_id=_REQUEST_ORG.get())
    except Exception as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "INVALID_INPUT",
                "message": "project_id 或 lot_id 格式不合法",
                "retryable": False,
            },
        ) from exc


def _public_task(task: TaskView) -> TaskView:
    if not isinstance(task, TaskView) or (task.error_code is None and task.error_message is None):
        return task
    payload = project_error(code=task.error_code)
    return task.model_copy(update={"error_code": payload["code"], "error_message": payload["message"]})


_MAX_SCREEN_CONTEXT_BYTES = 4096


def parse_screen_context(request: Request) -> Any:
    """Parse optional X-GAW-Screen-Context (Base64URL JSON, <=4096 bytes, fail-closed)."""
    import base64
    import binascii
    import json

    from core.actions.registry import ScreenContext
    from core.errors import InvalidInputError

    raw = request.headers.get("x-gaw-screen-context")
    if raw is None:
        return None
    value = raw.strip()
    if not value:
        return None
    if len(value.encode("utf-8")) > _MAX_SCREEN_CONTEXT_BYTES:
        raise InvalidInputError("X-GAW-Screen-Context 超过 4096 字节上限", field="screen_context")
    try:
        decoded = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (binascii.Error, ValueError) as exc:
        raise InvalidInputError("X-GAW-Screen-Context 编码不合法", field="screen_context") from exc
    if len(decoded) > _MAX_SCREEN_CONTEXT_BYTES:
        raise InvalidInputError("X-GAW-Screen-Context 解码后超过 4096 字节上限", field="screen_context")
    try:
        payload = json.loads(decoded.decode("utf-8"))
        return ScreenContext.model_validate(payload)
    except Exception as exc:
        raise InvalidInputError("X-GAW-Screen-Context 内容不合法", field="screen_context") from exc
