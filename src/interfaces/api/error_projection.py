"""HTTP and streaming error projection."""

from __future__ import annotations

import logging
import re
from http import HTTPStatus
from typing import Any
from uuid import uuid4
from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope as ASGIScope, Send
from core.errors import DomainError
from core.security.error_projection import (
    TENDER_ERROR_CODES, log_tender_warning, project_error, project_settings_error, project_validation_errors,
)
from core.services.excel_export import ExcelExportError
from core.services.media_layout import MediaLayoutError
from core.services.pdf_raster import PdfRasterError
from core.storage.settings import SettingsError
from interfaces.api.body_limit import BodyLimitError, is_settings_request


_LOG = logging.getLogger("interfaces.api.app")
_VALID_TENDER_REQ_ID = re.compile(r"ERR-[0-9a-f]{32}")


def _domain_response(exc: DomainError) -> JSONResponse:
    req_id = exc.request_id
    if exc.code in TENDER_ERROR_CODES and not _VALID_TENDER_REQ_ID.fullmatch(str(req_id or "")):
        req_id = f"ERR-{uuid4().hex}"
    payload = project_error(exc, request_id=req_id)
    if payload["code"] in TENDER_ERROR_CODES:
        log_tender_warning(_LOG, payload)
    status = exc.http_status
    if payload["code"] == "INTERNAL_ERROR" or type(status) is not int or not 400 <= status <= 599:
        status = 500
    elif payload["code"] == "TENDER_DEADLINE_EXCEEDED":
        status = 504
    elif payload["code"] in TENDER_ERROR_CODES:
        status = 422
    elif payload["code"] in {"CHECKS_BLOCKED", "CONFIRMATION_REQUIRED", "STALE_APPROVAL", "INVALID_STATE", "IDEMPOTENCY_CONFLICT"}:
        status = 409
    headers = {"Cache-Control": "no-store"}
    if payload["code"] == "RATE_LIMITED":
        retry_after = payload.get("details", {}).get("retry_after")
        if retry_after is not None:
            headers["Retry-After"] = str(retry_after)
    from fastapi.encoders import jsonable_encoder

    return JSONResponse(jsonable_encoder(payload), status_code=status, headers=headers)


# These exact strings are written by the existing HTTP-specific adapters.
_HTTP_MESSAGES = {
    "UNAUTHENTICATED": {
        "Bearer token required", "Invalid or expired credentials", "Invalid or expired Bearer token",
    },
    "UNAVAILABLE": {"API token not configured"},
    "SETTINGS_STORE_UNAVAILABLE": {"The settings service is unavailable."},
    "SETTINGS_INVALID_INPUT": {"The settings request contains invalid input."},
    "INVALID_INPUT": {
        "Content-Length 非法", "Invalid Content-Length", "Invalid login request",
        "project_id 或 lot_id 格式不合法",
    },
    "PAYLOAD_TOO_LARGE": {"上传请求超过预算", "The settings request exceeds the body limit."},
    "HEAVY_SLOT_UNAVAILABLE": {"每部署最多 2 个重型任务并发，请稍后重试"},
    "SCOPE_DENIED": {"Pairing disabled"},
}


def _public_http_detail(exc: StarletteHTTPException) -> Any:
    detail = exc.detail
    if type(detail) is dict and type(detail.get("code")) is str:
        public = project_error(code=detail["code"], details=detail.get("details"))
        payload = {"code": public["code"]}
        if "message" in detail:
            message = detail["message"]
            payload["message"] = (
                message if type(message) is str and message in _HTTP_MESSAGES.get(public["code"], ())
                else public["message"]
            )
        if "retryable" in detail:
            retryable = detail["retryable"]
            payload["retryable"] = retryable if type(retryable) is bool else public["retryable"]
        if "details" in public:
            payload["details"] = public["details"]
        return payload
    try:
        return HTTPStatus(exc.status_code).phrase
    except ValueError:
        return project_error()["message"]


def _http_error(exc: StarletteHTTPException, *, wrapped: bool = False) -> JSONResponse:
    detail = _public_http_detail(exc)
    headers = {"Cache-Control": "no-store"}
    for key, value in (exc.headers or {}).items():
        if key.lower() == "www-authenticate" and value == "Bearer":
            headers[key] = value
        if (key.lower() == "retry-after" and type(value) is str
                and len(value) <= 5 and value.isascii() and value.isdecimal() and int(value) <= 86400):
            headers[key] = value
        if key.lower() == "allow" and type(value) is str:
            methods = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"}
            if all(method.strip() in methods for method in value.split(",")):
                headers[key] = value
    return JSONResponse({"detail": detail} if wrapped else detail, status_code=exc.status_code, headers=headers)


def _handle_domain(exc: DomainError) -> JSONResponse:
    return _domain_response(exc)


def _settings_error_response(exc: SettingsError) -> JSONResponse:
    if exc.code in {"WRITING_PROMPT_BLOCKED", "PROMPT_CONTEXT_LIMIT", "SETTINGS_INVALID_INPUT"}:
        payload = project_error(code=exc.code, details=exc.details)
        return JSONResponse(payload, status_code=422, headers={"Cache-Control": "no-store"})
    status, payload = project_settings_error(exc.code, exc.details, status=exc.status)
    return JSONResponse(payload, status_code=status, headers={"Cache-Control": "no-store"})


def _unexpected_error() -> dict[str, Any]:
    payload = project_error(request_id=f"ERR-{uuid4().hex}")
    _LOG.error("Request failed (%s, %s)", payload["code"], payload["request_id"])
    return payload


class _RequestErrorBoundary:
    """Handle request failures before the server logs a re-raised exception."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: ASGIScope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def send_response(message: Message) -> None:
            nonlocal started
            await send(message)
            started |= message["type"] == "http.response.start"

        try:
            await self.app(scope, receive, send_response)
        except Exception as exc:
            if not started and isinstance(exc, DomainError):
                await _domain_response(exc)(scope, receive, send)
                return
            if not started and isinstance(exc, SettingsError):
                await _settings_error_response(exc)(scope, receive, send)
                return
            payload = _unexpected_error()
            if not started:
                response = JSONResponse(payload, status_code=500, headers={"Cache-Control": "no-store"})
                await response(scope, receive, send)


def _phase2b_error_payload(exc: PdfRasterError | MediaLayoutError | ExcelExportError) -> tuple[dict[str, Any], int]:
    code = exc.code
    status = {"RASTERIZER_UNAVAILABLE": 503, "TIMEOUT": 504}.get(code, 422)
    payload = project_error(code=code)
    return payload, 500 if payload["code"] == "INTERNAL_ERROR" else status


def _schema_children(schema: dict, part: str | int, models: dict, seen: set[int]) -> list[dict]:
    if id(schema) in seen:
        return []
    seen.add(id(schema))
    children = []
    if isinstance(part, int):
        item = schema.get("items")
    else:
        item = schema.get("properties", {}).get(part)
    if isinstance(item, dict):
        children.append(item)
    ref = schema.get("$ref", "")
    if ref.startswith("#/components/schemas/") and ref.rsplit("/", 1)[1] in models:
        children.extend(_schema_children(models[ref.rsplit("/", 1)[1]], part, models, seen))
    for keyword in ("anyOf", "oneOf", "allOf"):
        for branch in schema.get(keyword, ()):
            children.extend(_schema_children(branch, part, models, seen))
    return children


def _request_validation_schema(request: Request, value: dict) -> dict:
    path = getattr(request.scope.get("route"), "path_format", "")
    operation = value.get("paths", {}).get(path, {}).get(request.method.lower(), {})
    roots: dict[str, dict] = {part: {"properties": {}} for part in ("body", "query", "path", "header", "cookie")}
    for parameter in operation.get("parameters", ()):
        roots[parameter["in"]]["properties"][parameter["name"]] = parameter.get("schema", {})
    body_types = operation.get("requestBody", {}).get("content", {})
    if body_types:
        roots["body"] = {"anyOf": [entry.get("schema", {}) for entry in body_types.values()]}
    return {"properties": roots}


def _validation_response(errors: list[dict[str, Any]], root: dict, models: dict) -> JSONResponse:
    def locate(raw: tuple[Any, ...], kind: str) -> list[str | int]:
        loc: list[str | int] = []
        schemas = [root]
        for index, part in enumerate(raw):
            if kind == "extra_forbidden" and index == len(raw) - 1:
                loc.append("<unknown_field>")
                break
            if type(part) is int and 0 <= part <= (1 << 31) - 1 and kind == "json_invalid" and loc == ["body"]:
                loc.append(part)
                break
            if type(part) not in {str, int}:
                loc.append("<unknown_key>")
                break
            schemas = [child for schema in schemas for child in _schema_children(schema, part, models, set())]
            if not schemas or (type(part) is int and not 0 <= part <= (1 << 31) - 1):
                loc.append("<unknown_key>")
                break
            loc.append(part)
        return loc

    return JSONResponse(
        {"detail": project_validation_errors(errors, locate)}, status_code=422,
        headers={"Cache-Control": "no-store"},
    )


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(RequestValidationError)
    async def _request_validation_error_handler(request: Request, exc: RequestValidationError):
        errors = list(exc.errors())
        writing_fields = {"custom_prompt", "custom_instruction"}
        hit = next((error for error in errors
                    if any(str(part) in writing_fields for part in (error.get("loc") or ()))), None)
        if hit is not None:
            kind = str(hit.get("type") or "")
            code = "WRITING_PROMPT_BLOCKED" if kind == "string_too_long" else "SETTINGS_INVALID_INPUT"
            details = ({"field": "request", "reason": "too_long"} if code == "WRITING_PROMPT_BLOCKED"
                       else {"reason": "control_character"})
            payload = project_error(code=code, details=details)
            payload["message"] = ("自定义写作提示词或单次补充内容过长，请缩短后重试"
                                  if code == "WRITING_PROMPT_BLOCKED"
                                  else "写作提示词包含无效字符或控制字符，请移除后重试")
            return JSONResponse(payload, status_code=422, headers={"Cache-Control": "no-store"})
        schema = app.openapi()
        return _validation_response(
            errors, _request_validation_schema(request, schema),
            schema.get("components", {}).get("schemas", {}),
        )

    @app.exception_handler(ValidationError)
    async def _model_validation_error_handler(request: Request, exc: ValidationError):
        models = app.openapi().get("components", {}).get("schemas", {})
        return _validation_response(
            exc.errors(include_input=False, include_context=False, include_url=False),
            models.get(exc.title, {}), models,
        )

    @app.exception_handler(DomainError)
    async def _domain_exception_handler(request: Request, exc: DomainError):
        return _domain_response(exc)

    @app.exception_handler(SettingsError)
    async def _settings_exception_handler(request: Request, exc: SettingsError):
        return _settings_error_response(exc)

    async def _phase2b_exception_handler(request: Request, exc: PdfRasterError | MediaLayoutError | ExcelExportError):
        payload, status = _phase2b_error_payload(exc)
        return JSONResponse(payload, status_code=status, headers={"Cache-Control": "no-store"})

    for error_type in (PdfRasterError, MediaLayoutError, ExcelExportError):
        app.add_exception_handler(error_type, _phase2b_exception_handler)

    @app.exception_handler(StarletteHTTPException)
    async def _http_exception_handler(request: Request, exc: StarletteHTTPException):
        if exc.status_code in {204, 304} or exc.status_code < 200:
            return await http_exception_handler(request, exc)
        return _http_error(exc, wrapped=not (isinstance(exc, BodyLimitError) or is_settings_request(request.scope)))
