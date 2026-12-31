"""API routes for auth."""

from __future__ import annotations

import hmac
from typing import Literal

from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from fastapi import APIRouter

from core.errors import DomainError, RateLimitError, UnauthenticatedError
from pydantic import BaseModel, Field

from core.services.core import CoreService
from interfaces.api.auth import (
    AuthRegistry,
    LoginRateLimiter,
    PasswordVerifier,
    Principal,
    is_loopback_peer,
)
from interfaces.api.config import ApiConfig
from interfaces.api.dependencies import (
    _AuthenticatedRequest,
    _auth_denial,
    _authenticate,
    _cookie_secure,
    _credentials,
    _same_origin,
    _SESSION_COOKIE,
    _AUTH_LOGIN_PATH,
)
from interfaces.api.error_projection import _handle_domain
from interfaces.api.request_models import LoginRequest, PairRequest


class WhoamiView(BaseModel):
    subject: str
    actor_type: str
    can_approve: bool
    channel: str
    auth_via: str
    roles: list[str] = Field(default_factory=list)
    scopes: list[str] = Field(default_factory=list)
    managed_project_ids: list[str] = Field(default_factory=list)


class CliSessionView(BaseModel):
    token: str
    token_type: Literal["bearer"] = "bearer"
    subject: str
    actor_type: Literal["human"] = "human"
    can_approve: bool = True
    expires_in: int


def register(
    router: APIRouter,
    cfg: ApiConfig,
    service: CoreService,
    verifier: PasswordVerifier | None,
    login_limit: LoginRateLimiter,
    auth_registry: AuthRegistry,
    pair_available: bool,
) -> None:
    @router.get("/api/v1/auth/methods")
    def auth_methods(request: Request):
        authenticated = False
        try:
            token, via = _credentials(request)
            if token:
                principal = request.app.state.auth.resolve(token)
                if principal is not None and not (via == "cookie" and principal.actor_type != "human"):
                    authenticated = True
        except HTTPException:
            authenticated = False
        return {
            "password_login": verifier is not None,
            "pair_login": pair_available,
            "token_login": True,
            "authenticated": authenticated,
        }

    @router.post(_AUTH_LOGIN_PATH)
    async def login(request: Request):
        if not _same_origin(request):
            return _auth_denial("Login requires a same-origin Origin")
        if verifier is None:
            return _auth_denial("Human login is disabled")
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                size = int(content_length)
            except ValueError:
                size = -1
            if size < 0:
                raise HTTPException(400, detail={"code": "INVALID_INPUT", "message": "Invalid Content-Length"})
            if size > 1024:
                raise HTTPException(413, detail={"code": "PAYLOAD_TOO_LARGE"})
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 1024:
                raise HTTPException(413, detail={"code": "PAYLOAD_TOO_LARGE"})
            body.extend(chunk)
        try:
            submitted = LoginRequest.model_validate_json(body)
        except ValidationError:
            raise HTTPException(422, detail={"code": "INVALID_INPUT", "message": "Invalid login request"}) from None

        network = request.state.network
        client_ip = str(network.client_ip) if network.client_ip is not None else network.direct_peer
        subject = cfg.human_username
        if not subject:
            return _auth_denial("Human login is disabled")
        active_verifier = verifier
        known_user = hmac.compare_digest(submitted.username.encode(), subject.encode())

        def verify() -> bool:
            return active_verifier.verify(submitted.password.get_secret_value(), known_user=known_user)

        try:
            valid = await run_in_threadpool(login_limit.attempt, client_ip, submitted.username, verify)
        except RateLimitError as exc:
            return _handle_domain(exc)
        if not valid:
            return _handle_domain(UnauthenticatedError("Invalid username or credentials"))
        token = await run_in_threadpool(auth_registry.issue_session, subject, channel="password")
        response = JSONResponse(
            {
                "subject": subject,
                "actor_type": "human",
                "can_approve": True,
                "expires_in": cfg.session_ttl_seconds,
            }
        )
        response.set_cookie(
            _SESSION_COOKIE,
            token,
            max_age=cfg.session_ttl_seconds,
            path="/",
            secure=_cookie_secure(request),
            httponly=True,
            samesite="lax",
        )
        return response

    @router.post("/api/v1/auth/cli-session", response_model=CliSessionView)
    async def cli_session(request: Request):
        """Issue a bearer token for a native CLI client.

        Browser-origin and cookie-bearing requests are rejected outright so a
        malicious page can never mint a session via the CLI channel.
        """
        if "origin" in request.headers or "cookie" in request.headers:
            return _auth_denial("CLI session requires a non-browser client")
        if verifier is None:
            return _auth_denial("Human login is disabled")
        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            raise HTTPException(
                415, detail={"code": "UNSUPPORTED_MEDIA_TYPE", "message": "Content-Type must be application/json"}
            )
        declared = request.headers.get("content-length")
        if declared is not None:
            try:
                size = int(declared)
            except ValueError:
                raise HTTPException(
                    400, detail={"code": "INVALID_INPUT", "message": "Invalid Content-Length"}
                ) from None
            if size < 0:
                raise HTTPException(400, detail={"code": "INVALID_INPUT", "message": "Invalid Content-Length"})
            if size > 1024:
                raise HTTPException(413, detail={"code": "PAYLOAD_TOO_LARGE"})
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 1024:
                raise HTTPException(413, detail={"code": "PAYLOAD_TOO_LARGE"})
            body.extend(chunk)
        try:
            submitted = LoginRequest.model_validate_json(body)
        except ValidationError:
            raise HTTPException(422, detail={"code": "INVALID_INPUT", "message": "Invalid login request"}) from None

        network = request.state.network
        client_ip = str(network.client_ip) if network.client_ip is not None else network.direct_peer
        subject = cfg.human_username
        if not subject:
            return _auth_denial("Human login is disabled")
        active_verifier = verifier
        known_user = hmac.compare_digest(submitted.username.encode(), subject.encode())

        def verify() -> bool:
            return active_verifier.verify(submitted.password.get_secret_value(), known_user=known_user)

        try:
            valid = await run_in_threadpool(login_limit.attempt, client_ip, submitted.username, verify)
        except RateLimitError as exc:
            return _handle_domain(exc)
        if not valid:
            return _handle_domain(UnauthenticatedError("Invalid username or credentials"))
        token = await run_in_threadpool(auth_registry.issue_session, subject, channel="password")
        response = JSONResponse(
            {
                "token": token,
                "token_type": "bearer",
                "subject": subject,
                "actor_type": "human",
                "can_approve": True,
                "expires_in": cfg.session_ttl_seconds,
            }
        )
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        return response

    @router.post("/api/v1/auth/logout")
    def logout(request: Request):
        token, via = _credentials(request)
        if via == "bearer":
            _authenticate(request)
        if token:
            auth_registry.revoke_token(token)
        response = JSONResponse({"ok": True})
        response.delete_cookie(_SESSION_COOKIE, path="/", secure=_cookie_secure(request), httponly=True, samesite="lax")
        return response

    @router.post("/api/v1/auth/pair")
    async def pair(body: PairRequest, request: Request):
        if not (cfg.pair_enabled or cfg.pairing_code):
            raise HTTPException(status_code=403, detail={"code": "SCOPE_DENIED", "message": "Pairing disabled"})
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                if int(content_length) > 1024:
                    raise HTTPException(status_code=413, detail={"code": "PAYLOAD_TOO_LARGE"})
            except ValueError:
                raise HTTPException(status_code=400, detail={"code": "INVALID_INPUT"}) from None
        network = request.state.network
        if network.proxied or not is_loopback_peer(network.direct_peer, allow_test_peer=cfg.pair_allow_test_peer):
            return _auth_denial("Pairing requires a direct loopback peer")
        if cfg.pair_require_origin and not _same_origin(request):
            return _auth_denial("Pairing requires a same-origin request")

        def issue_pair_session() -> tuple[Principal, str]:
            principal = auth_registry.consume_pair(body.code, peer=network.direct_peer)
            return principal, auth_registry.issue_session(principal.subject_id)

        try:
            principal, session_token = await run_in_threadpool(issue_pair_session)
        except DomainError as exc:
            return _handle_domain(exc)
        response = JSONResponse(
            {
                "token": session_token,
                "token_type": "bearer",
                "subject": principal.subject_id,
                "expires_in": cfg.session_ttl_seconds,
            }
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @router.get("/api/v1/auth/whoami", response_model=WhoamiView)
    def whoami(authenticated: _AuthenticatedRequest = Depends(_authenticate)):
        actor = authenticated.actor()
        scopes = ["project"]
        managed_project_ids = service.access.list_managed_project_ids(actor) if actor.actor_type == "human" else []
        if actor.actor_type == "human" and service.access.has_global_capability(actor, "project.manage"):
            scopes.append("project.manage")
        return {
            "subject": actor.operator,
            "actor_type": actor.actor_type,
            "can_approve": actor.can_approve,
            "channel": authenticated.principal.channel,
            "auth_via": authenticated.via,
            "roles": ["operator"],
            "scopes": scopes,
            "managed_project_ids": managed_project_ids,
        }

    # -- health ---------------------------------------------------------

    @router.get("/healthz/live")
    def live():
        return {"status": "ok"}

    @router.get("/healthz/ready")
    def ready():
        try:
            service.list_pack_catalog()
            return {"status": "ready"}
        except Exception:
            return JSONResponse({"status": "not_ready"}, status_code=503)
