"""ASGI byte budgets for settings and document uploads."""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import HTTPException
from starlette._utils import get_route_path
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_SETTINGS_BODY_BYTES = 256 * 1024
_SETTINGS_PATH = "/api/v1/settings"
_UPLOAD_ENVELOPE_OVERHEAD = 64 * 1024


@dataclass(frozen=True)
class DocumentLimits:
    upload_bytes: int
    large_upload_bytes: int
    expanded_bytes: int


def is_settings_request(scope: Scope) -> bool:
    path = get_route_path(scope)
    return path == _SETTINGS_PATH or path.startswith(_SETTINGS_PATH + "/")


def is_word_template_upload(scope: Scope) -> bool:
    path = get_route_path(scope)
    return scope["method"] == "PUT" and path.startswith("/api/v1/projects/") and path.endswith("/word-template")


def is_source_upload(scope: Scope) -> bool:
    path = get_route_path(scope)
    if is_word_template_upload(scope):
        return True
    if scope["method"] == "POST" and path == "/api/v1/style/learn":
        return True
    parts = path.split("/")
    if path.startswith("/api/v1/projects/") and "/lots/" in path:
        try:
            lot_index = parts.index("lots")
            suffix = "/".join(parts[lot_index + 2:]).rstrip("/")
        except (ValueError, IndexError):
            suffix = ""
        if scope["method"] == "POST" and (
                suffix == "templates/packs"
                or (suffix.startswith("draft/chapters/") and suffix.endswith("/replace")
                    and len(suffix.split("/")) == 4)):
            return True
    # Legacy source registration.
    if scope["method"] == "POST" and (
        len(parts) == 8 and parts[:4] == ["", "api", "v1", "projects"]
        and parts[5] == "lots" and parts[7] == "sources"
    ):
        return True
    # V1.1 document/body writes: all receive a bounded ASGI body.
    if not path.startswith("/api/v1/projects/") or "/lots/" not in path:
        return False
    if "/workbench/" not in path:
        return False
    suffix = path.split("/workbench/", 1)[1]
    suffix = suffix.rstrip("/")
    if scope["method"] == "POST" and (
        suffix in {"tender/sources", "check/uploads", "deviation/imports", "document-modules/imports"}
        or (suffix.startswith("vendors/") and suffix.endswith("/batches"))
    ):
        return True
    return bool(scope["method"] == "PUT" and suffix.startswith("editor/"))


class BodyLimitError(HTTPException):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(status_code, detail={"code": code, "message": message, "retryable": False})


def _check_declared_size(headers: Headers, budget: int, *, settings: bool) -> None:
    values = headers.getlist("content-length")
    if not values:
        return
    try:
        if len(values) != 1 or not values[0].isascii() or not values[0].isdecimal():
            raise ValueError
        length = int(values[0])
    except ValueError:
        if settings:
            raise BodyLimitError(422, "SETTINGS_INVALID_INPUT", "The settings request contains invalid input.") from None
        raise BodyLimitError(400, "INVALID_INPUT", "Content-Length 非法") from None
    if length > budget:
        raise _too_large(settings=settings)


def _too_large(*, settings: bool) -> BodyLimitError:
    message = "The settings request exceeds the body limit." if settings else "上传请求超过预算"
    return BodyLimitError(413, "PAYLOAD_TOO_LARGE", message)


def _limited_receive(
    receive: Receive, budget: int, *, settings: bool, declared_headers: Headers | None = None,
) -> Receive:
    total = 0

    async def read() -> Message:
        nonlocal total, declared_headers
        if declared_headers is not None:
            _check_declared_size(declared_headers, budget, settings=settings)
            declared_headers = None
        message = await receive()
        if message["type"] == "http.request":
            total += len(message.get("body", b""))
            if total > budget:
                # FastAPI preserves HTTPException during multipart parsing.
                raise _too_large(settings=settings)
        return message

    return read


class RequestBodyLimitMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if is_settings_request(scope):
            # The settings router authenticates and authorizes before calling receive.
            limited = _limited_receive(
                receive, _SETTINGS_BODY_BYTES, settings=True, declared_headers=Headers(scope=scope),
            )
            await self.app(scope, limited, send)
            return
        if not is_source_upload(scope):
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        content_type = headers.get("content-type", "").partition(";")[0].strip().lower()
        limits: DocumentLimits = scope["state"]["document_limits"]
        file_budget = limits.upload_bytes
        if content_type == "multipart/form-data":
            file_budget = max(file_budget, limits.large_upload_bytes)
        if is_word_template_upload(scope):
            file_budget = min(file_budget, 32 * 1024 * 1024)
        budget = file_budget + _UPLOAD_ENVELOPE_OVERHEAD
        limited = _limited_receive(receive, budget, settings=False)
        try:
            _check_declared_size(headers, budget, settings=False)
            path = get_route_path(scope)
            # JSON editor saves must keep the body stream intact for
            # Request.json(); the bounded wrapper still enforces the quota.
            if (content_type not in {"multipart/form-data", "application/x-www-form-urlencoded"}
                    and "/workbench/editor/" not in path):
                # Starlette skips the stream for raw bodies, so count and discard
                # it here before the route returns its usual missing-form error.
                while (await limited()).get("more_body", False):
                    pass
        except BodyLimitError as exc:
            await JSONResponse(exc.detail, status_code=exc.status_code)(scope, receive, send)
            return
        await self.app(scope, limited, send)
