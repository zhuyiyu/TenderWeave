"""Compose the FastAPI application and expose the server entry points."""

from __future__ import annotations

import ipaddress
import logging
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from core.env_compat import apply_tw_env_bridge
from core.errors import InvalidInputError, UnauthenticatedError
from core.models import ActorContext
from core.services.core import CoreService
from interfaces.api.auth import AuthRegistry, LoginRateLimiter, PasswordVerifier, SqliteSessionStore, is_loopback_peer
from interfaces.api.config import ApiConfig
from interfaces.api.routers.settings import settings_router
from interfaces.api.dependencies import _actor, _bearer_token, _require_auth


from interfaces.api.routers import (
    actions as actions_router, agent_bridge, artifacts, auth, b2_contracts, deviation_v12,
    fresh_review, gaps, packs, projects, slice3, sources, style_profiles, templates_v15,
    tender_domain, workspace_events, workbench, workbench_assets, workbench_slice4,
)
from interfaces.api.middleware import install_middleware
from interfaces.api.error_projection import install_error_handlers

apply_tw_env_bridge()

_LOG = logging.getLogger(__name__)


def create_app(config: ApiConfig | None = None, core: CoreService | None = None) -> FastAPI:
    cfg = config or ApiConfig.from_env()
    service = core or CoreService(cfg.workspace_root)
    trusted_proxies = tuple(ipaddress.ip_network(network) for network in cfg.trusted_proxies)
    allowed_networks = tuple(ipaddress.ip_network(network) for network in cfg.allow_cidrs)
    allowed_hosts = {host.lower() for host in cfg.allowed_hosts}
    allowed_origins = set(cfg.cors_origins)
    if cfg.public_origin:
        allowed_origins.add(cfg.public_origin.rstrip("/"))
    pair_available = cfg.pair_enabled or bool(cfg.pairing_code)
    verifier = (
        PasswordVerifier(cfg.human_password_hash)
        if cfg.human_auth_enabled and cfg.human_password_hash else None
    )
    login_limit = LoginRateLimiter()
    mcp_app = None
    if cfg.mcp_enabled:
        from interfaces.mcp.server import build_mcp_server
        from fastmcp.server.dependencies import get_http_request

        def _mcp_actor() -> ActorContext:
            request = get_http_request()
            principal = auth_registry.resolve(_bearer_token(request))
            if principal is None:
                raise UnauthenticatedError("MCP Bearer 无效或已过期")
            return ActorContext(
                operator=principal.subject_id,
                approver=None,
                actor_type="service",
                request_id="mcp",
            )

        mcp = build_mcp_server(service, _actor(cfg), actor_resolver=_mcp_actor)
        mcp_app = mcp.http_app(path="/")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        worker = None
        async with AsyncExitStack() as stack:
            if mcp_app is not None:
                # FastMCP's StreamableHTTPSessionManager owns a task group
                # created by its lifespan; a Mount alone does not run it.
                await stack.enter_async_context(mcp_app.lifespan(app))
            if cfg.enable_worker:
                from core.services.worker import TaskWorker

                worker = TaskWorker(service.tasks)
                worker.start()
            try:
                yield
            finally:
                if worker is not None:
                    worker.stop()

    app = FastAPI(
        title="织标工作台 · TenderWeave API",
        description=(
            "织标工作台（TenderWeave）是面向投标与文档审核场景的 Agent-Native 工作台，"
            "覆盖招标拆标、原厂备料与回稿、偏离表协同、技术标编写合稿、标书体检与 AI 副驾驶等受控 API。"
        ),
        version="1.0.1",
        docs_url="/docs" if cfg.token else None,
        redoc_url=None,
        openapi_url="/openapi.json" if cfg.token else None,
        lifespan=lifespan,
    )
    install_error_handlers(app)
    app.state.config = cfg
    app.state.core = service
    service.access.enforce = cfg.acl_enforce
    session_store = None
    if cfg.session_db_path is not None and (verifier is not None or pair_available or cfg.session_db_path.exists()):
        session_store = SqliteSessionStore(cfg.session_db_path)
    auth_registry = AuthRegistry(
        master_token=cfg.token,
        master_subject=cfg.subject,
        instance_id=cfg.public_origin or "local",
        pair_ttl_seconds=cfg.pair_ttl_seconds,
        session_ttl_seconds=cfg.session_ttl_seconds,
        session_store=session_store,
    )
    app.state.auth = auth_registry
    if cfg.pairing_code:
        auth_registry.issue_pair_grant(cfg.pairing_code, cfg.subject)

    settings = service.settings
    settings.configure_api(
        upload_bytes=cfg.max_upload_bytes,
        human_auth_enabled=verifier is not None,
        pairing_enabled=pair_available,
        session_ttl_secs=auth_registry.session_ttl_seconds,
        trusted_proxy_enabled=bool(trusted_proxies),
        mcp_enabled=cfg.mcp_enabled,
    )
    try:
        settings.initialize()
        app.state.settings_available = True
    except Exception:
        app.state.settings_available = False
        _LOG.warning("Settings initialization failed (SETTINGS_STORE_UNAVAILABLE)")
    app.include_router(settings_router(_require_auth))
    install_middleware(
        app, cfg, service, auth_registry, trusted_proxies,
        allowed_networks, allowed_hosts, allowed_origins,
    )
    from fastapi import Depends
    from interfaces.api.dependencies import parse_screen_context
    app.router.dependencies.append(Depends(parse_screen_context))

    auth.register(app.router, cfg, service, verifier, login_limit, auth_registry, pair_available)
    projects.register(app.router, service)
    if hasattr(service, "workbench"):
        deviation_v12.register(app.router, service)
        slice3.register(app.router, service)
        workbench.register(app.router, service)
        workbench_assets.register(app.router, service)
        tender_domain.register(app.router, service)
        workbench_slice4.register(app.router, service)
        gaps.register(app.router, service)
    sources.register(app.router, service)
    artifacts.register(app.router, service)
    packs.register(app.router, service)
    actions_router.register(app.router, service)
    agent_bridge.register(app.router, service)
    if hasattr(service, "workbench"):
        workspace_events.register(app.router, service)
        templates_v15.register(app.router, service)
        fresh_review.register(app.router, service)
        style_profiles.register(app.router, service)
        b2_contracts.register(app.router, service)

    # -- optional MCP + static SPA -------------------------------------

    if mcp_app is not None:
        app.mount("/mcp", mcp_app)

    dist = cfg.web_dist
    index = dist / "index.html"
    assets = dist / "assets"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=assets), name="assets")

    @app.get("/")
    def root():
        if index.is_file():
            return FileResponse(index, media_type="text/html")
        return {
            "name": "tenderweave",
            "version": "1.0.1",
            "status": "api-only",
            "docs": "/docs" if cfg.token else None,
        }

    @app.get("/app/{path:path}")
    def spa(path: str):
        if index.is_file() and "." not in Path(path).name:
            return FileResponse(index, media_type="text/html")
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})

    @app.get("/projects")
    def projects_spa():
        if index.is_file():
            return FileResponse(index, media_type="text/html")
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})

    @app.get("/projects/{path:path}")
    def projects_spa_path(path: str):
        if index.is_file() and "." not in Path(path).name:
            return FileResponse(index, media_type="text/html")
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND"})

    return app


def run_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    config: ApiConfig | None = None,
    allow_service_only_remote: bool = False,
) -> None:
    import uvicorn

    cfg = config or ApiConfig.from_env()
    bind_host = host.strip("[]").lower()
    if bind_host != "localhost" and not is_loopback_peer(bind_host):
        if not cfg.token:
            raise InvalidInputError("非回环监听需要配置 TW_API_TOKEN", field="host")
        service_only = allow_service_only_remote or cfg.allow_service_only_remote
        if (
            (cfg.web_dist / "index.html").is_file()
            and not (cfg.human_auth_enabled and cfg.human_password_hash)
            and not service_only
        ):
            raise InvalidInputError(
                "远程 Web 需要启用具名自然人登录，或显式允许仅服务令牌模式", field="host"
            )
        if bind_host not in {allowed.lower() for allowed in cfg.allowed_hosts}:
            _LOG.warning("TW_ALLOWED_HOSTS 未包含监听地址 %s", host)
    app = create_app(cfg)
    # Forwarded headers are evaluated only by the application's explicit trust policy.
    uvicorn.run(app, host=host, port=port, log_level="warning", reload=False, proxy_headers=False)
