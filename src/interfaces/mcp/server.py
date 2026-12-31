"""FastMCP adapter: controlled tools projected from ActionRegistry."""

from __future__ import annotations

import json
import logging
from functools import wraps
from typing import Any
from collections.abc import Callable

from fastmcp import FastMCP
from fastmcp.exceptions import (
    DisabledError,
    NotFoundError as UnknownComponent,
    ResourceError,
    ToolError,
    ValidationError as McpValidationError,
)
from fastmcp.resources import ResourceResult
from fastmcp.server.middleware import Middleware
from pydantic import ValidationError

from core.actions import global_registry
from core.env_compat import apply_tw_env_bridge
from core.errors import DomainError, UnauthenticatedError
from core.models import ActorContext, Scope, SourceSearch
from core.security.error_projection import project_error
from core.services.core import CoreService
from core.services.excel_export import ExcelExportError
from core.services.media_layout import MediaLayoutError
from core.services.pdf_raster import PdfRasterError

apply_tw_env_bridge()

_LOG = logging.getLogger(__name__)


def _error_text(error: Exception | None = None, *, code: str | None = None) -> str:
    if isinstance(error, (PdfRasterError, MediaLayoutError, ExcelExportError)):
        code = error.code
    if isinstance(error, ValidationError):
        code = "INVALID_INPUT"
    payload = project_error(error, code=code, request_id="mcp")
    if payload["code"] == "INTERNAL_ERROR" and not isinstance(error, DomainError):
        _LOG.error("MCP request failed (%s)", payload["code"])
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


class _RejectedResource(ResourceResult):
    pass


class _ErrorMiddleware(Middleware):
    async def on_call_tool(self, context, call_next):
        try:
            return await call_next(context)
        except (DisabledError, UnknownComponent):
            message = _error_text(code="NOT_FOUND")
        except (McpValidationError, ValidationError):
            message = _error_text(code="INVALID_INPUT")
        raise ToolError(message)

    async def on_read_resource(self, context, call_next):
        try:
            result = await call_next(context)
        except (DisabledError, UnknownComponent):
            # The SDK otherwise adds the raw resource URI to its error data.
            pass
        else:
            if not isinstance(result, _RejectedResource):
                return result
            raise ResourceError(result.contents[0].content)
        raise McpValidationError(_error_text(code="NOT_FOUND"))


def build_mcp_server(
    core: CoreService,
    actor: ActorContext,
    *,
    actor_resolver: Callable[[], ActorContext] | None = None,
) -> FastMCP:
    mcp = FastMCP(
        name="tenderweave",
        instructions=(
            "Controlled workbench tools projected from ActionRegistry. "
            "Use project_id/lot_id scope only; never pass host paths. "
            "Human confirmation endpoints are unavailable to service actors."
        ),
        mask_error_details=True,
        middleware=[_ErrorMiddleware()],
    )

    def tool(fn):
        @wraps(fn)
        def guarded(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                message = _error_text(exc)
            raise ToolError(message)

        return mcp.tool(guarded)

    def current_actor() -> ActorContext:
        resolved = actor if actor_resolver is None else actor_resolver()
        if not resolved.operator:
            raise UnauthenticatedError("MCP 请求缺少真实认证主体")
        return resolved.model_copy(update={"approver": None, "actor_type": "service", "request_id": "mcp"})

    @tool
    def search_sources(
        project_id: str,
        lot_id: str,
        query: str,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Search registered sources within the exact project/lot scope."""
        actor = current_actor()
        scope = Scope(project_id=project_id, lot_id=lot_id)
        core.access.authorize(actor, scope, "lot.read")
        page = core.search_sources(
            SourceSearch(
                scope=scope,
                query=query,
                limit=min(max(limit, 1), 20),
            ),
            actor,
        )
        return page.model_dump(mode="json")

    @tool
    def workbench_get(project_id: str, lot_id: str) -> dict[str, Any]:
        """Read the V1.1 workbench projection for the exact project/lot scope."""
        actor = current_actor()
        scope = Scope(project_id=project_id, lot_id=lot_id)
        core.access.authorize(actor, scope, "lot.read")
        return core.workbench.view(scope, actor)

    @tool
    def workbench_task_get(project_id: str, lot_id: str, task_id: str) -> dict[str, Any]:
        """Read one V1.1 task; human confirmation endpoints remain unavailable to services."""
        actor = current_actor()
        scope = Scope(project_id=project_id, lot_id=lot_id)
        core.access.authorize(actor, scope, "lot.read")
        return core.workbench.get_task(scope, actor, task_id)

    global_registry().register_mcp_tools(
        mcp,
        core,
        core.access,
        actor_resolver=current_actor,
    )

    @mcp.resource("tw://packs/{pack_id}/{version}")
    def pack_resource(pack_id: str, version: str) -> str | ResourceResult:
        """Read the whitelisted Pack catalog projection for one fixed version."""
        try:
            core.access.authorize_global(current_actor(), "pack.read")
            item = core.get_pack_catalog(pack_id, version)
            return item.model_dump_json()
        except Exception as exc:
            # Return through the SDK's execution boundary before raising the public error.
            return _RejectedResource(_error_text(exc))

    return mcp


def run_stdio(core: CoreService, actor: ActorContext) -> None:
    mcp = build_mcp_server(core, actor)
    mcp.run(transport="stdio", show_banner=False)
