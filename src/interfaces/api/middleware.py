"""Request authentication, limits, CORS and security headers."""

from __future__ import annotations

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from starlette._utils import get_route_path
from starlette.concurrency import run_in_threadpool
from core.errors import DomainError, ScopeDeniedError
from core.security.action_policy import (
    _AUTH_LIFECYCLE_PATHS,
    MUTATING_METHODS,
    global_http_action,
    lot_http_action,
)
from core.security.auth_policy import require_confirmation
from core.services.core import CoreService
from core.storage.settings import SettingsError
from interfaces.api.auth import AuthRegistry
from interfaces.api.body_limit import DocumentLimits, RequestBodyLimitMiddleware, is_source_upload
from interfaces.api.config import ApiConfig
from interfaces.api.dependencies import (
    _auth_denial,
    _authenticate,
    _bearer_token,
    _request_network,
    _same_origin,
    _scope,
    _settings_unavailable,
    _unauthorized,
    _SESSION_COOKIE,
    enforce_agent_route_policy,
    enforce_agent_scope,
    is_human_only_agent_path,
)
from interfaces.api.error_projection import _RequestErrorBoundary, _handle_domain, _http_error


def install_middleware(
    app: FastAPI,
    cfg: ApiConfig,
    service: CoreService,
    auth_registry: AuthRegistry,
    trusted_proxies,
    allowed_networks,
    allowed_hosts,
    allowed_origins,
) -> None:
    settings = service.settings
    app.add_middleware(RequestBodyLimitMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(cfg.cors_origins),
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "If-Match"],
        expose_headers=["ETag"],
        max_age=600,
    )

    def _corsify(request: Request, response):
        origins = request.headers.getlist("origin")
        if len(origins) == 1 and (origins[0] in allowed_origins or _same_origin(request)):
            response.headers["Access-Control-Allow-Origin"] = origins[0]
            response.headers["Access-Control-Allow-Credentials"] = "true"
            response.headers["Vary"] = "Origin"
        return response

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        try:
            network = _request_network(request, trusted_proxies)
        except ValueError:
            return _auth_denial("Invalid request network metadata")
        request.state.network = network
        if allowed_networks and (
            network.client_ip is None or not any(network.client_ip in net for net in allowed_networks)
        ):
            return _auth_denial("Client address not allowed")
        if allowed_hosts and network.hostname not in allowed_hosts:
            return _auth_denial("Host not allowed", status=400)
        origins = request.headers.getlist("origin")
        if origins and (len(origins) != 1 or not (_same_origin(request) or origins[0] in allowed_origins)):
            return _auth_denial("Origin not allowed")
        path = get_route_path(request.scope)
        if (
            path.startswith("/api/v1/")
            and request.method in MUTATING_METHODS
            and "authorization" not in request.headers
            and request.cookies.get(_SESSION_COOKIE)
            and not (
                _same_origin(request) or (not origins and request.headers.getlist("sec-fetch-site") == ["same-origin"])
            )
        ):
            return _auth_denial("Cookie authentication requires a same-origin request")
        if (
            path.startswith("/api/v1/")
            and request.method != "OPTIONS"
            and path not in _AUTH_LIFECYCLE_PATHS
            and "authorization" in request.headers
        ):
            try:
                authenticated = await run_in_threadpool(_authenticate, request)
            except HTTPException as exc:
                return _corsify(request, _http_error(exc))
            if authenticated.principal.actor_type == "agent":
                try:
                    enforce_agent_route_policy(authenticated.principal, request.method, path)
                except DomainError as exc:
                    return _corsify(request, _handle_domain(exc))
        if path.startswith("/api/v1/") and request.method in MUTATING_METHODS and path not in _AUTH_LIFECYCLE_PATHS:
            try:
                authenticated = await run_in_threadpool(_authenticate, request)
            except HTTPException as exc:
                return _corsify(request, _http_error(exc))
            if authenticated.actor().actor_type == "service":
                return _corsify(
                    request,
                    _handle_domain(
                        ScopeDeniedError("服务令牌仅允许只读访问，业务变更需使用人类会话认证", field="actor_type")
                    ),
                )
        if path.startswith("/api/v1/style/") and request.method != "OPTIONS":
            try:
                authenticated = await run_in_threadpool(_authenticate, request)
            except HTTPException as exc:
                return _corsify(request, _http_error(exc))
            if is_human_only_agent_path(path, request.method) and authenticated.principal.actor_type != "human":
                return _corsify(
                    request,
                    _handle_domain(ScopeDeniedError("该动作仅限具名自然人确认，Agent 令牌已拒绝", field="actor_type")),
                )
            global_action = global_http_action(request.method, path)
            if global_action is not None:
                try:
                    service.access.authorize_global(authenticated.actor(), global_action)
                except DomainError as exc:
                    return _handle_domain(exc)
                except HTTPException as exc:
                    return _http_error(exc)
        if path.startswith("/api/v1/projects/") and request.method != "OPTIONS":
            parts = path.split("/")
            if "lots" in parts:
                lot_index = parts.index("lots")
                if lot_index + 1 < len(parts):
                    project_id = parts[4] if len(parts) > 4 else ""
                    lot_id = parts[lot_index + 1]
                    try:
                        authenticated = await run_in_threadpool(_authenticate, request)
                        actor = authenticated.actor()
                        scope = _scope(project_id, lot_id)
                        if (
                            is_human_only_agent_path(request.url.path, request.method)
                            and authenticated.principal.actor_type != "human"
                        ):
                            return _corsify(
                                request,
                                _handle_domain(
                                    ScopeDeniedError("该动作仅限具名自然人确认，Agent 令牌已拒绝", field="actor_type")
                                ),
                            )
                        enforce_agent_scope(authenticated.principal, project_id, lot_id)
                        action = lot_http_action(request.method, request.url.path, parts[lot_index + 2 :])
                        if action == "material.confirm":
                            require_confirmation(actor, scope, action, service.access)
                        elif action == "ocr.confirm":
                            require_confirmation(actor, scope, action, service.access)
                        elif action is not None:
                            service.access.authorize(actor, scope, action)
                    except DomainError as exc:
                        return _handle_domain(exc)
                    except HTTPException as exc:
                        return _http_error(exc)
        if is_source_upload(request.scope):
            if not app.state.settings_available:
                return _http_error(_settings_unavailable())
            try:
                limits = await run_in_threadpool(settings.document_limits)
                request.state.document_limits = DocumentLimits(**limits)
            except SettingsError:
                return _http_error(_settings_unavailable())
        # FastMCP is mounted as a sub-application; apply the same Bearer gate.
        if path == "/mcp" or path.startswith("/mcp/"):
            try:
                token = _bearer_token(request)
                principal = await run_in_threadpool(auth_registry.resolve, token)
                if principal is None:
                    raise _unauthorized("Invalid or expired Bearer token")
            except HTTPException as exc:
                return _http_error(exc)
            if principal.actor_type == "agent":
                return _handle_domain(ScopeDeniedError("Agent 令牌禁止访问 /mcp 端点", field="scope"))
            # Mount("/mcp", ...) otherwise emits a 307 for the slashless
            # Streamable HTTP endpoint. Rewrite internally so /mcp works for
            # clients that do not follow redirects on POST.
            if path == "/mcp":
                request.scope["path"] = "/mcp/"
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'",
        )
        if path.startswith(("/api/", "/healthz/")):
            response.headers["Cache-Control"] = "no-store"
        return response

    app.add_middleware(_RequestErrorBoundary)
