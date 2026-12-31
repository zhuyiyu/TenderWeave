"""Project ActionRegistry HTTP actions as controlled MCP tools."""

from __future__ import annotations

import base64
import inspect
import json
import re
from collections.abc import Callable
from types import SimpleNamespace, UnionType
from typing import Any, get_args, get_origin, get_type_hints

from fastapi import FastAPI
from fastapi.encoders import jsonable_encoder
from fastapi.params import Depends as DependsParam
from fastapi.params import File as FileParam
from fastapi.params import Form as FormParam
from fastapi.params import Header as HeaderParam
from fastapi.params import Query as QueryParam
from fastapi.responses import Response
from pydantic import BaseModel, ValidationError
from starlette.datastructures import UploadFile
from starlette.requests import Request

from core.errors import DomainError, InvalidInputError, ScopeDeniedError, UnauthenticatedError
from core.models import ActorContext, Scope
from interfaces.api.dependencies import _scope, is_human_only_agent_path


_PATH_PARAM_RE = re.compile(r"\{([^}/]+)\}")


def _build_action_app(core: Any) -> FastAPI:
    """Build a route table without app middleware/lifespan side effects."""
    from interfaces.api.routers import (
        actions as actions_router,
        agent_bridge,
        artifacts,
        b2_contracts,
        deviation_v12,
        fresh_review,
        gaps,
        packs,
        projects,
        slice3,
        sources,
        style_profiles,
        templates_v15,
        tender_domain,
        workbench,
        workbench_assets,
        workbench_slice4,
        workspace_events,
    )

    app = FastAPI()
    app.state.core = core
    app.state.config = SimpleNamespace(
        enable_worker=False,
        upload_staging_dir=getattr(core, "projects_root", None) / ".upload-staging"
        if getattr(core, "projects_root", None) is not None
        else None,
    )
    for module in (
        projects,
        workbench,
        deviation_v12,
        slice3,
        workbench_assets,
        tender_domain,
        workbench_slice4,
        gaps,
        b2_contracts,
        style_profiles,
        templates_v15,
        fresh_review,
        workspace_events,
        actions_router,
        agent_bridge,
        packs,
        sources,
        artifacts,
    ):
        module.register(app.router, core)
    return app


def _route_map(app: FastAPI) -> dict[tuple[str, str], Any]:
    from fastapi.routing import APIRoute

    routes: dict[tuple[str, str], Any] = {}
    for route in app.routes:
        if isinstance(route, APIRoute):
            for method in route.methods:
                routes[(method.upper(), route.path)] = route
    return routes


def _is_model_type(annotation: Any) -> type[BaseModel] | None:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    origin = get_origin(annotation)
    if origin in {UnionType, __import__("typing").Union}:
        for arg in get_args(annotation):
            if isinstance(arg, type) and issubclass(arg, BaseModel):
                return arg
    return None


def _annotation_hints(endpoint: Callable[..., Any]) -> dict[str, Any]:
    try:
        return get_type_hints(endpoint, include_extras=True)
    except Exception:
        return dict(getattr(endpoint, "__annotations__", {}) or {})


def _default_value(default: Any) -> Any:
    if isinstance(default, (QueryParam, HeaderParam, FormParam, FileParam, DependsParam)):
        default = getattr(default, "default", None)
    if default is inspect.Parameter.empty:
        return None
    if getattr(default, "__class__", None).__name__ == "PydanticUndefinedType":
        return None
    return default


def _make_request(
    app: FastAPI, spec: Any, path: str, body: bytes | None = None, content_type: str = "application/json"
) -> Request:
    headers = [(b"content-type", content_type.encode("ascii"))]
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body or b"", "more_body": False}

    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": spec.http_method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "root_path": "",
        "query_string": b"",
        "headers": headers,
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 12345),
        "app": app,
    }
    return Request(scope, receive)


def _upload_from_payload(payload: dict[str, Any]) -> UploadFile:
    encoded = payload.get("file_base64")
    if not isinstance(encoded, str) or not encoded:
        raise InvalidInputError("该动作需要提供 file_base64 文件内容", field="file_base64")
    try:
        data = base64.b64decode(encoded.encode("ascii"), validate=True)
    except (ValueError, TypeError) as exc:
        raise InvalidInputError("file_base64 不是合法 Base64", field="file_base64") from exc
    import io

    filename = str(payload.get("filename") or "upload.bin")
    return UploadFile(file=io.BytesIO(data), filename=filename, size=len(data))


def _json_body_from_payload(payload: dict[str, Any], path_names: set[str]) -> dict[str, Any]:
    body = payload.get("body")
    if isinstance(body, dict):
        return dict(body)
    return {
        str(key): value
        for key, value in payload.items()
        if key not in path_names and key not in {"body", "project_id", "lot_id"}
    }


def _authorize(access: Any, actor: ActorContext, spec: Any, scope: Scope | None) -> None:
    if scope is not None:
        access.authorize(actor, scope, spec.capability)
    else:
        access.authorize_global(actor, spec.capability)


def _invoke_route(
    app: FastAPI,
    routes: dict[tuple[str, str], Any],
    spec: Any,
    payload: dict[str, Any],
    actor: ActorContext,
    access: Any,
) -> Any:
    route = routes.get((spec.http_method, spec.http_path))
    if route is None:
        raise InvalidInputError("ActionRegistry 动作没有对应 HTTP 路由", field="http_path")
    endpoint = route.endpoint
    path_names = set(_PATH_PARAM_RE.findall(route.path))
    resolved = route.path
    for name in path_names:
        value = payload.get(name)
        if value is None:
            raise InvalidInputError(f"缺少路径参数 {name}", field=name)
        resolved = resolved.replace("{" + name + "}", str(value))
    if "project_id" in path_names and "lot_id" in path_names:
        scope: Scope | None = _scope(str(payload["project_id"]), str(payload["lot_id"]))
    else:
        scope = None
    if scope is not None:
        from interfaces.api.dependencies import enforce_agent_scope  # noqa: F401

        _authorize(access, actor, spec, scope)
    else:
        _authorize(access, actor, spec, None)
    if is_human_only_agent_path(spec.http_path, spec.http_method):
        raise ScopeDeniedError("该动作仅限具名自然人确认，服务令牌已拒绝", field="actor_type")

    hints = _annotation_hints(endpoint)
    signature = inspect.signature(endpoint)
    kwargs: dict[str, Any] = {}
    body_payload = _json_body_from_payload(payload, path_names)
    for name, param in signature.parameters.items():
        annotation = hints.get(name, param.annotation)
        if name == "actor":
            kwargs[name] = actor
            continue
        if name in path_names:
            kwargs[name] = str(payload[name])
            continue
        if annotation is Request or str(annotation).endswith("Request"):
            body_bytes = json.dumps(body_payload, ensure_ascii=False).encode("utf-8") if body_payload else None
            kwargs[name] = _make_request(app, spec, resolved, body_bytes)
            continue
        model_cls = _is_model_type(annotation)
        if model_cls is not None:
            if not body_payload:
                if "None" in str(annotation):
                    kwargs[name] = None
                    continue
                kwargs[name] = model_cls.model_validate({})
            else:
                kwargs[name] = model_cls.model_validate(body_payload)
            continue
        if isinstance(annotation, type) and issubclass(annotation, UploadFile):
            kwargs[name] = _upload_from_payload(payload)
            continue
        if name in payload:
            kwargs[name] = payload[name]
            continue
        default = _default_value(param.default)
        if default is not None or param.default is not inspect.Parameter.empty:
            kwargs[name] = default
            continue
        raise InvalidInputError(f"缺少参数 {name}", field=name)
    try:
        result = endpoint(**kwargs)
    except ValidationError as exc:
        raise InvalidInputError("输入字段校验失败", details={"errors": exc.errors(include_url=False)}) from exc
    return result


def _serialize_result(result: Any) -> Any:
    if isinstance(result, Response):
        if result.media_type == "application/json":
            try:
                return json.loads(result.body)
            except (TypeError, ValueError):
                return {"content_type": result.media_type, "size_bytes": len(result.body)}
        return {"content_type": result.media_type, "size_bytes": len(result.body)}
    if isinstance(result, BaseModel):
        return result.model_dump(mode="json")
    return jsonable_encoder(result)


def _force_can_approve_false(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: (False if key == "can_approve" else _force_can_approve_false(item)) for key, item in value.items()}
    if isinstance(value, list):
        return [_force_can_approve_false(item) for item in value]
    return value


def register_action_tools(
    registry: Any,
    mcp: Any,
    core: Any,
    access: Any,
    *,
    actor_resolver: Callable[[], ActorContext] | None = None,
) -> list[str]:
    """Register eligible HTTP JSON actions as MCP tools on ``mcp``."""
    from fastmcp.exceptions import ToolError

    from interfaces.mcp.server import _error_text

    app = _build_action_app(core)
    routes = _route_map(app)
    registered: list[str] = []

    def default_actor() -> ActorContext:
        if actor_resolver is not None:
            return actor_resolver()
        return ActorContext(
            operator="mcp-service",
            approver=None,
            actor_type="service",
            request_id="mcp",
        )

    for spec in registry.list_specs():
        if spec.transport != "http_json" or spec.requires_human_confirmation:
            continue
        if is_human_only_agent_path(spec.http_path, spec.http_method):
            continue
        if (spec.http_method, spec.http_path) not in routes:
            continue
        tool_name = spec.action_id.replace(".", "_")
        description = f"{spec.title_zh}（{spec.description_zh}）"

        def _make_tool(action_spec: Any):
            async def _tool(
                project_id: str | None = None,
                lot_id: str | None = None,
                payload: dict[str, Any] | None = None,
            ) -> Any:
                resolved_actor = default_actor().model_copy(
                    update={"approver": None, "actor_type": "service", "request_id": "mcp"}
                )
                if not resolved_actor.operator:
                    raise ToolError(_error_text(UnauthenticatedError("MCP 请求缺少真实认证主体")))
                values = dict(payload or {})
                if project_id is not None:
                    values.setdefault("project_id", project_id)
                if lot_id is not None:
                    values.setdefault("lot_id", lot_id)
                try:
                    result = _invoke_route(app, routes, action_spec, values, resolved_actor, access)
                    if inspect.isawaitable(result):
                        result = await result
                    data = _serialize_result(result)
                    if action_spec.persist_in_chat_history:
                        if isinstance(data, dict) and action_spec.sensitive_fields:
                            data = registry.strip_non_persisted_payload(action_spec.action_id, data)
                        return _force_can_approve_false(data)
                    if isinstance(data, dict):
                        redacted = registry.strip_non_persisted_payload(action_spec.action_id, data)
                    else:
                        redacted = registry.strip_non_persisted_payload(
                            action_spec.action_id, {"items": data}
                        )
                    return _force_can_approve_false(redacted)
                except DomainError as exc:
                    raise ToolError(_error_text(exc)) from exc
                except ValidationError as exc:
                    raise ToolError(_error_text(exc)) from exc
                except Exception as exc:
                    raise ToolError(_error_text(exc)) from exc

            return _tool

        tool_fn = _make_tool(spec)
        tool_fn.__name__ = tool_name
        tool_fn.__qualname__ = tool_name
        mcp.tool(name=tool_name, description=description)(tool_fn)
        registered.append(tool_name)
    return registered
