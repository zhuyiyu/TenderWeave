"""API routes for sources."""

from __future__ import annotations

from typing import Literal

from fastapi import Depends, File, Form, HTTPException, Query, Request, UploadFile
from starlette.concurrency import run_in_threadpool
from fastapi import APIRouter

from core.errors import DomainError
from core.models import ActorContext, SourceSearch
from core.contracts.workflow import UploadIntent
from core.services.core import CoreService
from interfaces.api.body_limit import DocumentLimits
from interfaces.api.dependencies import _require_auth, _scope
from interfaces.api.error_projection import _handle_domain


_EXPANDED_UPLOAD_ISSUE = 'OOXML 解压预算超限'


def register(router: APIRouter, service: CoreService) -> None:
    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/sources")
    def list_sources(
        project_id: str,
        lot_id: str,
        include_history: bool = Query(default=False),
        actor: ActorContext = Depends(_require_auth),
    ):
        try:
            return service.list_sources(
                _scope(project_id, lot_id), actor, include_history=include_history
            )
        except DomainError as exc:
            return _handle_domain(exc)

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/sources/{doc_id}/units")
    def source_units(
        project_id: str,
        lot_id: str,
        doc_id: str,
        view: str | None = Query(default=None),
        source_version: str | None = Query(default=None),
        actor: ActorContext = Depends(_require_auth),
    ):
        try:
            if view == "word_preview":
                return service.preview_source_document(_scope(project_id, lot_id), doc_id, actor, source_version=source_version)
            return service.source_units(_scope(project_id, lot_id), doc_id, actor)
        except DomainError as exc:
            return _handle_domain(exc)

    # -- source/ledger/assets/gaps -------------------------------------

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/sources/search")
    def search_sources(
        project_id: str,
        lot_id: str,
        q: str = Query(min_length=1, max_length=200),
        limit: int = Query(default=20, ge=1, le=100),
        actor: ActorContext = Depends(_require_auth),
    ):
        try:
            return service.search_sources(
                SourceSearch(scope=_scope(project_id, lot_id), query=q, limit=limit), actor
            )
        except DomainError as exc:
            return _handle_domain(exc)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/sources", status_code=201)
    async def upload_source(
        request: Request,
        project_id: str,
        lot_id: str,
        file: UploadFile = File(...),
        operation_key: str = Form(
            ..., min_length=1, max_length=64,
            pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$",
        ),
        source_kind: Literal["procurement", "addendum", "response", "reference"] = Form("procurement"),
        version_label: str = Form("上传版本", max_length=80),
        auto_index: bool = Form(True),
        purpose: Literal["source", "external_technical_review", "whole_bid_assembly_qa"] = Form("source"),
        actor: ActorContext = Depends(_require_auth),
    ):
        limits: DocumentLimits = request.state.document_limits
        purpose_limit = (
            limits.large_upload_bytes
            if purpose in {"external_technical_review", "whole_bid_assembly_qa"}
            else limits.upload_bytes
        )
        try:
            data = await file.read(purpose_limit + 1)
        finally:
            await file.close()
        if len(data) > purpose_limit:
            raise HTTPException(status_code=413, detail={
                "code": "PAYLOAD_TOO_LARGE", "details": {"max_bytes": purpose_limit}
            })
        scope = _scope(project_id, lot_id)
        try:
            intent = await run_in_threadpool(
                service.create_upload,
                UploadIntent(
                    scope=scope,
                    original_filename=file.filename or "upload.bin",
                    content_type=file.content_type or "application/octet-stream",
                    expected_size=len(data),
                    operation_key=operation_key,
                ),
                actor,
            )
            upload, parsed = await run_in_threadpool(
                service.ingest_upload,
                scope,
                intent.upload_id,
                data,
                actor,
                source_kind=source_kind,
                version_label=version_label,
                auto_index=auto_index,
                max_upload_bytes=purpose_limit,
                max_expanded_bytes=limits.expanded_bytes,
            )
            blocking = next((issue for issue in parsed.issues if issue.blocking), None)
            if (
                blocking is not None
                and blocking.code == "ZIP_BOMB_SUSPECTED"
                and blocking.detail == _EXPANDED_UPLOAD_ISSUE
            ):
                raise HTTPException(status_code=413, detail={
                    "code": "PAYLOAD_TOO_LARGE", "details": {"max_expanded_bytes": limits.expanded_bytes},
                })
            return {"upload": upload, "parse": parsed}
        except DomainError as exc:
            return _handle_domain(exc)
