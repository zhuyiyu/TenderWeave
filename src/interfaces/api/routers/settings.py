"""HTTP adapter for the workspace settings service."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from uuid import uuid4

from anyio import fail_after, to_thread
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from core.errors import ScopeDeniedError, UnauthenticatedError
from core.models import ActorContext
from core.security.error_projection import project_settings_error
from core.services.settings_probes import PROBE_SECONDS, probe_deadline
from core.storage.settings import SettingsError
from interfaces.api.settings_models import (
    _Body,
    _CreateProvider,
    _DocumentParserProbe,
    _FIELDS,
    _FetchModels,
    _Overrides as _Overrides,
    _Put,
    _Reset,
    _SERVICE_INPUT,
    _TestOcr,
    _TestProvider,
    _UpdateProvider,
    inline_model_schema,
)

_MAX_REVISION = (1 << 63) - 1
_ETAG = re.compile(r'"gaw-settings-(0|[1-9][0-9]{0,18})"')


class _Rejected(Exception):
    def __init__(self, code: str, details: object = None, *, status: int | None = None) -> None:
        self.status, self.body = project_settings_error(
            code, details, status=status, allowed_fields=frozenset(item for item in _FIELDS if item is not None)
        )
        super().__init__(self.body["code"])

    def response(self) -> JSONResponse:
        headers = {"Retry-After": "60"} if self.status == 429 else None
        return JSONResponse(self.body, status_code=self.status, headers=headers)


class _SettingsRoute(APIRoute):
    def get_route_handler(self) -> Callable:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except _Rejected as exc:
                return exc.response()

        return handle


async def _call(method: Callable, *args, abandon_on_cancel: bool = False):
    try:
        if abandon_on_cancel:
            return await to_thread.run_sync(method, *args, abandon_on_cancel=True)
        return await run_in_threadpool(method, *args)
    except SettingsError as exc:
        raise _Rejected(exc.code, exc.details, status=exc.status) from None
    except ScopeDeniedError:
        raise _Rejected("SCOPE_DENIED") from None
    except UnauthenticatedError:
        raise _Rejected("UNAUTHENTICATED") from None
    except Exception:
        raise _Rejected("SETTINGS_STORE_UNAVAILABLE") from None


def _if_match(request: Request) -> int:
    headers = request.headers.getlist("if-match")
    if not headers:
        raise _Rejected("SETTINGS_PRECONDITION_REQUIRED")
    match = _ETAG.fullmatch(headers[0].strip(" \t")) if len(headers) == 1 else None
    if match is None or int(match[1]) > _MAX_REVISION:
        raise _Rejected("SETTINGS_INVALID_INPUT", {"field": "if_match", "reason": "invalid"})
    return int(match[1])


async def _body(request: Request, dto: type[_Body]) -> dict:
    content = await request.body()
    try:
        return dto.model_validate_json(content).model_dump(
            exclude_unset=True,
            by_alias=True,
            context=_SERVICE_INPUT,
        )
    except ValidationError:
        raise _Rejected("SETTINGS_INVALID_INPUT") from None


def _revision_of(view: object) -> int:
    if isinstance(view, dict):
        revision = view.get("config_revision")
        if type(revision) is int and 0 <= revision <= _MAX_REVISION:
            return revision
    raise _Rejected("SETTINGS_STORE_UNAVAILABLE")


def _providers_of(view: dict) -> list[dict]:
    providers = view.get("providers")
    if isinstance(providers, list) and all(isinstance(item, dict) for item in providers):
        return providers
    raise _Rejected("SETTINGS_STORE_UNAVAILABLE")


def _response(body: dict, *, revision: int | None = None, status: int = 200) -> JSONResponse:
    if not isinstance(body, dict):
        raise _Rejected("SETTINGS_STORE_UNAVAILABLE")
    headers = {"ETag": f'"gaw-settings-{revision}"'} if revision is not None else None
    try:
        return JSONResponse(body, status_code=status, headers=headers)
    except (TypeError, ValueError, RecursionError):
        raise _Rejected("SETTINGS_STORE_UNAVAILABLE") from None


async def _write_context(request: Request, actor: ActorContext):
    service = request.app.state.core.settings
    actor = actor.model_copy(update={"request_id": uuid4().hex})
    await _call(service.require_write, actor)
    return service, actor, _if_match(request)


def _mutation_response(result: dict, *, status: int = 200) -> JSONResponse:
    settings = result.get("settings") if isinstance(result, dict) else None
    return _response(result, revision=_revision_of(settings), status=status)


def settings_router(require_auth: Callable) -> APIRouter:
    router = APIRouter(prefix="/api/v1/settings", tags=["settings"], route_class=_SettingsRoute)
    auth = Depends(require_auth)

    @router.get("")
    async def get_settings(request: Request, actor: ActorContext = auth) -> JSONResponse:
        view = await _call(request.app.state.core.settings.view, actor)
        return _response(view, revision=_revision_of(view))

    @router.get("/writing-prompts/defaults")
    async def get_writing_prompt_defaults(request: Request, actor: ActorContext = auth) -> JSONResponse:
        defaults = await _call(request.app.state.core.settings.writing_prompt_defaults)
        from core.services.writing_prompts import SLOTS, default_sha12, style_version

        return _response(
            {
                "defaults": defaults,
                "style_version": style_version(),
                "slot_sha12": {slot: default_sha12(slot) for slot in SLOTS},
            }
        )

    @router.get("/retrieval-status")
    async def get_retrieval_status(request: Request, actor: ActorContext = auth) -> JSONResponse:
        status = await _call(request.app.state.core.settings.retrieval_status, actor)
        return _response(status, revision=_revision_of(status))

    @router.get("/llm-cache-stats")
    async def get_llm_cache_stats(
        request: Request, days: int = Query(default=7, ge=1, le=30), actor: ActorContext = auth
    ) -> JSONResponse:
        return _response(await _call(request.app.state.core.settings.llm_cache_stats, days))

    @router.get("/providers")
    async def get_providers(request: Request, actor: ActorContext = auth) -> JSONResponse:
        view = await _call(request.app.state.core.settings.view, actor)
        revision = _revision_of(view)
        return _response({"config_revision": revision, "items": _providers_of(view)}, revision=revision)

    @router.get("/providers/{provider_id}")
    async def get_provider(provider_id: str, request: Request, actor: ActorContext = auth) -> JSONResponse:
        view = await _call(request.app.state.core.settings.view, actor)
        revision = _revision_of(view)
        for provider in _providers_of(view):
            if provider.get("provider_id") == provider_id:
                return _response({"config_revision": revision, "provider": provider}, revision=revision)
        raise _Rejected("SETTINGS_PROVIDER_NOT_FOUND")

    _put_schema = inline_model_schema(_Put)
    _put_request_body = {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": _put_schema}},
        },
        "parameters": [{"name": "If-Match", "in": "header", "required": True, "schema": {"type": "string"}}],
    }
    _probe_request_body = {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": inline_model_schema(_DocumentParserProbe)}},
        }
    }

    @router.put("", openapi_extra=_put_request_body)
    async def put_settings(request: Request, actor: ActorContext = auth) -> JSONResponse:
        service, actor, revision = await _write_context(request, actor)
        result = await _call(service.put, actor, revision, await _body(request, _Put))
        return _response(result, revision=_revision_of(result))

    @router.post("/providers", status_code=201)
    async def create_provider(request: Request, actor: ActorContext = auth) -> JSONResponse:
        service, actor, revision = await _write_context(request, actor)
        result = await _call(service.create_provider, actor, revision, await _body(request, _CreateProvider))
        return _mutation_response(result, status=201)

    @router.put("/providers/{provider_id}")
    async def update_provider(provider_id: str, request: Request, actor: ActorContext = auth) -> JSONResponse:
        service, actor, revision = await _write_context(request, actor)
        body = await _body(request, _UpdateProvider)
        result = await _call(service.update_provider, actor, revision, provider_id, body)
        return _mutation_response(result)

    @router.delete("/providers/{provider_id}")
    async def delete_provider(provider_id: str, request: Request, actor: ActorContext = auth) -> JSONResponse:
        service, actor, revision = await _write_context(request, actor)
        query = request.query_params
        confirm = query.getlist("confirm_affected")
        if set(query) - {"confirm_affected"} or confirm not in ([], ["true"], ["false"]) or await request.body():
            raise _Rejected("SETTINGS_INVALID_INPUT")
        result = await _call(service.delete_provider, actor, revision, provider_id, confirm == ["true"])
        return _mutation_response(result)

    @router.post("/reset")
    async def reset_settings(request: Request, actor: ActorContext = auth) -> JSONResponse:
        service, actor, revision = await _write_context(request, actor)
        result = await _call(service.reset, actor, revision, await _body(request, _Reset))
        return _response(result, revision=_revision_of(result))

    async def probe(request: Request, actor: ActorContext, kind: str, dto: type[_Body]) -> JSONResponse:
        service, actor, revision = await _write_context(request, actor)
        body = await _body(request, dto)
        budget = probe_deadline.set(time.monotonic() + PROBE_SECONDS)
        try:
            with fail_after(PROBE_SECONDS):
                result = await _call(service.probe, actor, revision, kind, body, abandon_on_cancel=True)
        except TimeoutError:
            raise _Rejected("SETTINGS_PROBE_TIMEOUT") from None
        finally:
            probe_deadline.reset(budget)
        return _response(result)

    @router.post("/test-provider")
    async def test_provider(request: Request, actor: ActorContext = auth) -> JSONResponse:
        return await probe(request, actor, "provider", _TestProvider)

    @router.post("/fetch-models")
    async def fetch_models(request: Request, actor: ActorContext = auth) -> JSONResponse:
        return await probe(request, actor, "models", _FetchModels)

    @router.post("/test-ocr")
    async def test_ocr(request: Request, actor: ActorContext = auth) -> JSONResponse:
        return await probe(request, actor, "ocr", _TestOcr)

    @router.post("/probe", openapi_extra=_probe_request_body)
    async def document_parser_probe(request: Request, actor: ActorContext = auth) -> JSONResponse:
        body = await _body(request, _DocumentParserProbe)
        kind = str(body["kind"]).strip().lower()
        service = request.app.state.core.settings
        await _call(service.require_write, actor.model_copy(update={"request_id": uuid4().hex}))
        return _response(await _call(service.probe_document_parser, actor, kind, body))

    return router
