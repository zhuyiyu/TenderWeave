"""Thin HTTP adapter for GAW V1.1 five-workspace routes."""

from __future__ import annotations
import json
import os
from fastapi import APIRouter, Depends, File, Form, Header, Query, Request, UploadFile
from fastapi.responses import JSONResponse, Response, StreamingResponse
from core.contracts.workbench import (
    DashboardPage,
    DeadlineBody,
    DeadlineView,
    OverrideAuditPage,
    PromoteBody,
    PromoteView,
    QuickWorkspaceBody,
    QuickWorkspaceView,
    ResumeBody,
    ResumeView,
    TaskPage,
    TaskReceipt,
    TaskView,
    WorkbenchView,
)
from core.contracts.workbench_documents import (
    AddendumApplyBody,
    AddendumApplyView,
    AddendumView,
    AssemblyCreateBody,
    AssemblyPage,
    AssemblyVersion,
    CheckUploadDeleteView,
    CheckUploadList,
    ReturnsExportBody,
    TimelinePatchBody,
    AssignmentConfirmBody,
    AssignmentConfirmView,
    DispositionBody,
    EditorDocument,
    ExportBody,
    FindingDispositionBody,
    ModulePage,
    ReturnPage,
    ReviewFinding,
    ReviewReport,
    ReviewRunBody,
    ReviewRunList,
    RewriteApplyBody,
    RewriteBody,
    RewriteSuggestion,
    TenderView,
    VendorFile,
    VendorView,
)
from core.errors import InvalidInputError
from core.models import ActorContext
from core.services.core import CoreService
from core.services.workbench.check_upload import CHECK_UPLOAD_ROLES
from interfaces.api.dependencies import _require_auth, _scope
from interfaces.api.workbench_upload import read_companion
from interfaces.api.routers.workbench_assets import (
    DIRECT_UPLOAD_READ_BYTES,
    UPLOAD_STAGING_DIRNAME,
    _read_upload_stream,
    _stream_upload_to_staging,
)
from interfaces.api.upload_limits import limits_snapshot
from interfaces.api.workbench_models import (
    ChecklistBody,
    EditorSaveBody,
    VendorCreateBody,
    VendorPackExportBody,
)

_ALLOWED_UPLOAD, _MAX_UPLOAD = (
    {
        ".docx",
        ".docm",
        ".doc",
        ".wps",
        ".rtf",
        ".pdf",
        ".xlsx",
        ".xls",
        ".txt",
        ".md",
        ".png",
        ".jpg",
        ".jpeg",
    },
    200 * 1024 * 1024,
)


def _name_ok(filename: str) -> None:
    from pathlib import Path

    if Path(filename or "").suffix.lower() not in _ALLOWED_UPLOAD:
        raise InvalidInputError("仅支持 Word/WPS/RTF/PDF/Excel/TXT/Markdown 与图片格式", field="file")


def _upload_limit(request: Request, *, large: bool = False) -> int:
    limits = getattr(request.state, "document_limits", None)
    return _MAX_UPLOAD if limits is None else (limits.large_upload_bytes if large else limits.upload_bytes)


def _read_upload(
    file: UploadFile, limit: int = _MAX_UPLOAD, *, staging_dir: str | os.PathLike[str] | None = None
) -> tuple[str, bytes]:
    name = file.filename or "upload.bin"
    _name_ok(name)
    declared = getattr(file, "size", None)
    if isinstance(declared, int) and 0 <= declared <= min(DIRECT_UPLOAD_READ_BYTES, limit):
        # Small uploads: one bounded in-memory copy, no duplicate staging file.
        return name, _read_upload_stream(file, limit)
    staging_path, size, _sha = _stream_upload_to_staging(file, limit, staging_dir=staging_dir)
    try:
        with open(staging_path, "rb") as source:
            data = source.read(size + 1)
    finally:
        try:
            os.unlink(staging_path)
        except OSError:
            pass
    if len(data) != size:
        raise InvalidInputError("上传文件读取不完整，请重新上传", field="file")
    return name, data


def _warnings_table_ready(conn) -> bool:
    try:
        conn.execute("SELECT 1 FROM tender_extraction_warnings LIMIT 1")
        return True
    except Exception:
        return False


def _warning_view(row) -> dict:
    try:
        cell_coords = json.loads(row["cell_coords_json"] or "{}")
    except (TypeError, ValueError):
        cell_coords = {}
    return {
        "warning_id": row["warning_id"],
        "baseline_revision": int(row["baseline_revision"]),
        "source_doc_id": row["source_doc_id"],
        "source_version": int(row["source_version"]),
        "source_sha256": row["source_sha256"],
        "warning_kind": row["warning_kind"],
        "importance_level": row["importance_level"],
        "unit_ref": row["unit_ref"],
        "chapter_path": row["chapter_path"] or "",
        "page_or_section": row["page_or_section"] or "",
        "cell_coords": cell_coords if isinstance(cell_coords, dict) else {},
        "source_quote": row["source_quote"] or "",
        "reason_code": row["reason_code"] or "",
        "detail_message": row["detail_message"] or "",
        "state": row["state"],
        "created_req_id": row["created_req_id"],
        "resolved_by": row["resolved_by"],
        "resolution_note": row["resolution_note"] or "",
        "resolved_at": row["resolved_at"],
        "created_at": row["created_at"],
    }


def register(router: APIRouter, service: CoreService) -> None:
    wb = service.workbench

    def _upload_staging_dir(request: Request) -> str:
        config = getattr(request.app.state, "config", None)
        configured = getattr(config, "upload_staging_dir", None)
        if configured:
            return os.fspath(configured)
        return os.fspath(service.projects_root / UPLOAD_STAGING_DIRNAME)

    @router.get("/api/v1/projects/dashboard", response_model=DashboardPage)
    def dashboard(
        q: str | None = Query(default=None, max_length=80),
        cursor: str | None = None,
        limit: int = Query(default=20, ge=1, le=50),
        actor: ActorContext = Depends(_require_auth),
    ):
        return wb.list_dashboard(actor, query=q, limit=limit, cursor=cursor)

    @router.patch("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/deadline", response_model=DeadlineView)
    def deadline(project_id: str, lot_id: str, body: DeadlineBody, actor: ActorContext = Depends(_require_auth)):
        return wb.set_deadline(_scope(project_id, lot_id), actor, body)

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench", response_model=WorkbenchView)
    def workbench(project_id: str, lot_id: str, actor: ActorContext = Depends(_require_auth)):
        return wb.view(_scope(project_id, lot_id), actor)

    @router.put("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/resume", response_model=ResumeView)
    def resume(project_id: str, lot_id: str, body: ResumeBody, actor: ActorContext = Depends(_require_auth)):
        return wb.save_resume(_scope(project_id, lot_id), actor, body)

    @router.post("/api/v1/quick-workspaces", status_code=201, response_model=QuickWorkspaceView)
    def quick_workspace(body: QuickWorkspaceBody, actor: ActorContext = Depends(_require_auth)):
        return wb.create_quick(actor, body)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/promote", response_model=PromoteView)
    def promote(project_id: str, lot_id: str, body: PromoteBody, actor: ActorContext = Depends(_require_auth)):
        return wb.promote(_scope(project_id, lot_id), actor, body)

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/tasks", response_model=TaskPage)
    def tasks(
        project_id: str,
        lot_id: str,
        zone_id: str | None = None,
        state: str | None = None,
        cursor: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        actor: ActorContext = Depends(_require_auth),
    ):
        return wb.list_tasks(
            _scope(project_id, lot_id), actor, zone_id=zone_id, state=state, limit=limit, cursor=cursor
        )

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/tasks/{task_id}", response_model=TaskView)
    def task(
        project_id: str,
        lot_id: str,
        task_id: str,
        if_none_match: str | None = Header(default=None),
        actor: ActorContext = Depends(_require_auth),
    ):
        view = wb.get_task(_scope(project_id, lot_id), actor, task_id)
        etag = f'"gaw-task-{view["revision"]}"'
        if if_none_match == etag:
            return Response(status_code=304, headers={"ETag": etag})
        from fastapi.encoders import jsonable_encoder

        return JSONResponse(jsonable_encoder(view), headers={"ETag": etag, "Cache-Control": "private, no-store"})

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/tasks/{task_id}/events")
    def task_events(
        project_id: str,
        lot_id: str,
        task_id: str,
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
        actor: ActorContext = Depends(_require_auth),
    ):
        scope = _scope(project_id, lot_id)

        def stream():
            yield from wb.task_event_stream(scope, actor, task_id, last_event_id)

        return StreamingResponse(
            stream(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
        )

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/tender", response_model=TenderView)
    def tender(
        project_id: str,
        lot_id: str,
        level: str | None = None,
        change: str | None = None,
        domain: str = "all",
        q: str | None = None,
        cursor: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        actor: ActorContext = Depends(_require_auth),
    ):
        return wb.tender_view(
            _scope(project_id, lot_id),
            actor,
            level=level,
            change=change,
            domain=domain,
            q=q,
            limit=limit,
            cursor=cursor,
        )

    @router.patch("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/tender/timeline")
    def tender_timeline(
        project_id: str, lot_id: str, body: TimelinePatchBody, actor: ActorContext = Depends(_require_auth)
    ):
        return wb.patch_timeline(_scope(project_id, lot_id), actor, body)

    @router.post(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/tender/sources",
        status_code=202,
        response_model=TaskReceipt,
    )
    def tender_source(
        project_id: str,
        lot_id: str,
        request: Request,
        file: UploadFile = File(...),
        kind: str = Form(...),
        expected_baseline_revision: int = Form(...),
        operation_key: str = Form(...),
        allow_rule_fallback: bool = Form(False),
        bypass_cache: bool = Form(False),
        companion_docx: UploadFile | None = File(default=None),
        actor: ActorContext = Depends(_require_auth),
    ):
        limit = _upload_limit(request, large=True)
        staging_dir = _upload_staging_dir(request)
        name, data = _read_upload(file, limit, staging_dir=staging_dir)
        if kind not in {"procurement", "addendum"}:
            raise InvalidInputError("来源类型不合法", field="kind")
        companion = read_companion(
            companion_docx,
            kind,
            name,
            len(data),
            limit,
            lambda item, item_limit: _read_upload(item, item_limit, staging_dir=staging_dir),
        )
        if getattr(getattr(request.app.state, "config", None), "enable_worker", False):
            return wb.enqueue_tender(
                _scope(project_id, lot_id),
                actor,
                filename=name,
                data=data,
                kind=kind,
                expected_baseline_revision=expected_baseline_revision,
                operation_key=operation_key,
                allow_rule_fallback=allow_rule_fallback,
                companion=companion,
                bypass_cache=bypass_cache,
            )
        return wb.ingest_tender(
            _scope(project_id, lot_id),
            actor,
            filename=name,
            data=data,
            kind=kind,
            expected_baseline_revision=expected_baseline_revision,
            operation_key=operation_key,
            allow_rule_fallback=allow_rule_fallback,
            companion=companion,
            bypass_cache=bypass_cache,
        )

    @router.get(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/tender/addenda/{addendum_id}",
        response_model=AddendumView,
    )
    def addendum(project_id: str, lot_id: str, addendum_id: str, actor: ActorContext = Depends(_require_auth)):
        return wb.addendum(_scope(project_id, lot_id), actor, addendum_id)

    @router.post(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/tender/addenda/{addendum_id}",
        response_model=AddendumApplyView,
    )
    @router.post(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/tender/addenda/{addendum_id}/apply",
        response_model=AddendumApplyView,
    )
    def addendum_apply(
        project_id: str,
        lot_id: str,
        addendum_id: str,
        body: AddendumApplyBody,
        actor: ActorContext = Depends(_require_auth),
    ):
        return wb.apply_addendum(_scope(project_id, lot_id), actor, addendum_id, body)

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/vendors", response_model=VendorView)
    def vendors(
        project_id: str,
        lot_id: str,
        vendor_id: str | None = None,
        cursor: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        actor: ActorContext = Depends(_require_auth),
    ):
        return wb.vendor_view(_scope(project_id, lot_id), actor, vendor_id=vendor_id, cursor=cursor, limit=limit)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/vendors", status_code=201)
    def create_vendor(
        project_id: str, lot_id: str, body: VendorCreateBody, actor: ActorContext = Depends(_require_auth)
    ):
        return wb.create_vendor(_scope(project_id, lot_id), actor, name=body.name, operation_key=body.operation_key)

    @router.post(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/vendors/assignments/confirm",
        response_model=AssignmentConfirmView,
    )
    def confirm_assignments(
        project_id: str, lot_id: str, body: AssignmentConfirmBody, actor: ActorContext = Depends(_require_auth)
    ):
        return wb.confirm_assignments(_scope(project_id, lot_id), actor, body)

    @router.post(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/vendors/export-pack",
        status_code=202,
        response_model=TaskReceipt,
    )
    def vendor_export_pack(
        project_id: str, lot_id: str, body: VendorPackExportBody, actor: ActorContext = Depends(_require_auth)
    ):
        receipt = wb.export_vendor_pack(
            _scope(project_id, lot_id),
            actor,
            mode=body.mode,
            scope_filter=body.scope,
            vendor_id=body.vendor_id,
            product_group=body.product_group,
            expected_intake_revision=body.expected_intake_revision,
            operation_key=body.operation_key,
        )
        # TaskReceipt forbids extra keys; CLI still receives result/artifact_id directly.
        receipt.pop("result", None)
        receipt.pop("artifact_id", None)
        return receipt

    @router.post(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/vendors/{vendor_id}/checklist",
        status_code=202,
        response_model=TaskReceipt,
    )
    def vendor_checklist(
        project_id: str, lot_id: str, vendor_id: str, body: ChecklistBody, actor: ActorContext = Depends(_require_auth)
    ):
        return wb.vendor_checklist(
            _scope(project_id, lot_id), actor, vendor_id, body.operation_key, body.expected_assignment_revision
        )

    @router.post(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/vendors/{vendor_id}/batches",
        status_code=202,
        response_model=TaskReceipt,
    )
    def vendor_batch(
        project_id: str,
        lot_id: str,
        vendor_id: str,
        request: Request,
        files: list[UploadFile] = File(...),
        operation_key: str = Form(...),
        expected_intake_revision: int = Form(...),
        replaces_file_id: str | None = Form(default=None),
        allow_rule_fallback: bool = Form(False),
        actor: ActorContext = Depends(_require_auth),
    ):
        limit = _upload_limit(request, large=True)
        staging_dir = _upload_staging_dir(request)
        payload = []
        remaining = limit
        for item in files:
            name, data = _read_upload(item, max(1, remaining), staging_dir=staging_dir)
            remaining -= len(data)
            if remaining < 0:
                raise InvalidInputError("本批文件合计超过安全上限", field="files")
            payload.append((name, data))
        if getattr(getattr(request.app.state, "config", None), "enable_worker", False):
            return wb.enqueue_vendor_batch(
                _scope(project_id, lot_id),
                actor,
                vendor_id,
                files=payload,
                replaces_file_id=replaces_file_id,
                expected_intake_revision=expected_intake_revision,
                operation_key=operation_key,
                allow_rule_fallback=allow_rule_fallback,
            )
        receipt = wb.vendor_batch(
            _scope(project_id, lot_id),
            actor,
            vendor_id,
            files=payload,
            replaces_file_id=replaces_file_id,
            expected_intake_revision=expected_intake_revision,
            operation_key=operation_key,
            allow_rule_fallback=allow_rule_fallback,
        )
        # TaskReceipt does not accept the service's internal per-file result;
        # details remain available through GET /tasks/{task_id}.
        receipt.pop("result", None)
        return receipt

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/vendors/{vendor_id}/batches/{batch_id}")
    def vendor_batch_get(
        project_id: str, lot_id: str, vendor_id: str, batch_id: str, actor: ActorContext = Depends(_require_auth)
    ):
        view = wb.vendor_view(_scope(project_id, lot_id), actor, vendor_id=vendor_id)
        for batch in view["batches"]:
            if batch["batch_id"] == batch_id:
                return batch
        raise InvalidInputError("批次不存在", field="batch_id")

    @router.post(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/vendors/files/{file_id}/disposition",
        response_model=VendorFile,
    )
    def disposition(
        project_id: str, lot_id: str, file_id: str, body: DispositionBody, actor: ActorContext = Depends(_require_auth)
    ):
        return wb.dispose_vendor_file(_scope(project_id, lot_id), actor, file_id, body)

    @router.get(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/vendors/{vendor_id}/returns", response_model=ReturnPage
    )
    def returns(
        project_id: str,
        lot_id: str,
        vendor_id: str,
        cursor: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        actor: ActorContext = Depends(_require_auth),
    ):
        return wb.vendor_returns(_scope(project_id, lot_id), actor, vendor_id, cursor=cursor, limit=limit)

    @router.post(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/vendors/{vendor_id}/returns/export",
        status_code=202,
        response_model=TaskReceipt,
    )
    def returns_export(
        project_id: str,
        lot_id: str,
        vendor_id: str,
        body: ReturnsExportBody,
        actor: ActorContext = Depends(_require_auth),
    ):
        return wb.export_returns(_scope(project_id, lot_id), actor, vendor_id, body)

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/document-modules", response_model=ModulePage)
    def modules(project_id: str, lot_id: str, actor: ActorContext = Depends(_require_auth)):
        return wb.modules(_scope(project_id, lot_id), actor)

    @router.post(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/document-modules/{module_id}/exports",
        status_code=202,
        response_model=TaskReceipt,
    )
    def module_export(
        project_id: str, lot_id: str, module_id: str, body: ExportBody, actor: ActorContext = Depends(_require_auth)
    ):
        return wb.export_module(_scope(project_id, lot_id), actor, module_id, body)

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/assemblies", response_model=AssemblyPage)
    def assemblies(
        project_id: str,
        lot_id: str,
        cursor: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        actor: ActorContext = Depends(_require_auth),
    ):
        return wb.assemblies(_scope(project_id, lot_id), actor, cursor=cursor, limit=limit)

    @router.get(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/assemblies/{assembly_id}", response_model=AssemblyVersion
    )
    def assembly(
        project_id: str,
        lot_id: str,
        assembly_id: str,
        revision: int | None = None,
        actor: ActorContext = Depends(_require_auth),
    ):
        return wb.assembly_view(_scope(project_id, lot_id), actor, assembly_id, revision)

    @router.post(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/assemblies", status_code=202, response_model=TaskReceipt
    )
    def assembly_create(
        project_id: str, lot_id: str, body: AssemblyCreateBody, actor: ActorContext = Depends(_require_auth)
    ):
        return wb.create_assembly(_scope(project_id, lot_id), actor, body)

    @router.post(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/assemblies/{assembly_id}/exports",
        status_code=202,
        response_model=TaskReceipt,
    )
    def assembly_export(
        project_id: str, lot_id: str, assembly_id: str, body: ExportBody, actor: ActorContext = Depends(_require_auth)
    ):
        return wb.export_assembly(_scope(project_id, lot_id), actor, assembly_id, body)

    @router.get(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/editor/{kind}/{target_id}", response_model=EditorDocument
    )
    def editor(
        project_id: str,
        lot_id: str,
        kind: str,
        target_id: str,
        revision: int | None = None,
        limit: int = Query(default=150, ge=40, le=250),
        cursor: str | None = None,
        focus_block_id: str | None = None,
        actor: ActorContext = Depends(_require_auth),
    ):
        return wb.editor(
            _scope(project_id, lot_id),
            actor,
            kind,
            target_id,
            revision,
            limit=limit,
            cursor=cursor,
            focus_block_id=focus_block_id,
        )

    @router.put(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/editor/{kind}/{target_id}",
        status_code=202,
        response_model=TaskReceipt,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "required": ["expected_revision", "operation_key"],
                            "anyOf": [{"required": ["block_patch"]}, {"required": ["blocks"]}],
                            "properties": {
                                "representation": {"type": "string", "enum": ["block_patch"]},
                                "expected_revision": {"type": "integer", "minimum": 0},
                                "operation_key": {"type": "string", "minLength": 1, "maxLength": 64},
                                "block_patch": {"type": "object", "minProperties": 1},
                                "unlock_block_ids": {"type": "array", "items": {"type": "string"}},
                                "blocks": {"type": "array", "minItems": 1, "items": {"type": "object"}},
                            },
                        }
                    },
                    "multipart/form-data": {
                        "schema": {
                            "type": "object",
                            "required": ["expected_revision", "operation_key"],
                            "anyOf": [{"required": ["block_patch"]}, {"required": ["blocks"]}],
                            "properties": {
                                "representation": {"type": "string", "enum": ["block_patch"]},
                                "expected_revision": {"type": "integer", "minimum": 0},
                                "operation_key": {"type": "string", "minLength": 1, "maxLength": 64},
                                "block_patch": {"type": "string", "minLength": 1, "description": "JSON 字符串"},
                                "unlock_block_ids": {"type": "string", "description": "JSON 字符串数组"},
                                "blocks": {"type": "string", "minLength": 1, "description": "JSON 字符串"},
                            },
                        }
                    },
                },
            }
        },
    )
    async def editor_save(
        project_id: str,
        lot_id: str,
        kind: str,
        target_id: str,
        request: Request,
        actor: ActorContext = Depends(_require_auth),
    ):
        content_type = request.headers.get("content-type", "")
        try:
            if content_type.startswith("application/json"):
                body = EditorSaveBody.model_validate(await request.json())
            else:
                form = await request.form()
                if form.get("expected_revision") is None or str(form.get("expected_revision")).strip() == "":
                    raise InvalidInputError("缺少 expected_revision", field="expected_revision")
                if form.get("operation_key") is None or str(form.get("operation_key")).strip() == "":
                    raise InvalidInputError("缺少 operation_key", field="operation_key")
                representation_value = str(form.get("representation") or "block_patch")
                if representation_value not in {"ooxml", "block_patch"}:
                    representation_value = "block_patch"
                raw_unlock = form.get("unlock_block_ids")
                unlock_ids: list[str] | None = None
                if raw_unlock:
                    parsed_unlock = json.loads(str(raw_unlock))
                    if not isinstance(parsed_unlock, list):
                        raise ValueError("unlock_block_ids must be a JSON array")
                    unlock_ids = [str(item) for item in parsed_unlock]
                body = EditorSaveBody(
                    representation=representation_value,  # type: ignore[arg-type]
                    expected_revision=int(str(form.get("expected_revision"))),
                    operation_key=str(form.get("operation_key")),
                    block_patch=json.loads(str(form.get("block_patch"))) if form.get("block_patch") else None,
                    blocks=json.loads(str(form.get("blocks"))) if form.get("blocks") else None,
                    unlock_block_ids=unlock_ids,
                )
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise InvalidInputError("编辑请求格式不合法", field="representation") from exc
        if (
            body.representation == "block_patch"
            and body.block_patch is None
            and body.blocks is None
            and not body.unlock_block_ids
        ):
            raise InvalidInputError("缺少块编辑内容", field="block_patch")
        if body.blocks is not None and not body.blocks:
            raise InvalidInputError("块编辑内容不能为空", field="blocks")
        if body.block_patch is not None and not body.block_patch:
            raise InvalidInputError("块编辑内容不能为空", field="block_patch")
        if body.representation == "ooxml":
            raise InvalidInputError("当前版本请使用块编辑保存，Word 原件回写由后续导入任务处理", field="representation")
        return wb.save_editor(_scope(project_id, lot_id), actor, kind, target_id, body, body.blocks)

    @router.post(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/editor/{kind}/{target_id}/rewrite-suggestions",
        status_code=202,
        response_model=TaskReceipt,
    )
    def rewrite_suggest(
        project_id: str,
        lot_id: str,
        kind: str,
        target_id: str,
        body: RewriteBody,
        actor: ActorContext = Depends(_require_auth),
    ):
        return wb.suggest_rewrite(_scope(project_id, lot_id), actor, kind, target_id, body)

    @router.get(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/editor/{kind}/{target_id}/rewrite-suggestions/{suggestion_id}",
        response_model=RewriteSuggestion,
    )
    def rewrite_get(
        project_id: str,
        lot_id: str,
        kind: str,
        target_id: str,
        suggestion_id: str,
        actor: ActorContext = Depends(_require_auth),
    ):
        return wb.suggestion(_scope(project_id, lot_id), actor, kind, target_id, suggestion_id)

    @router.post(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/editor/{kind}/{target_id}/rewrite-suggestions/{suggestion_id}/apply",
        status_code=202,
        response_model=TaskReceipt,
    )
    def rewrite_apply(
        project_id: str,
        lot_id: str,
        kind: str,
        target_id: str,
        suggestion_id: str,
        body: RewriteApplyBody,
        actor: ActorContext = Depends(_require_auth),
    ):
        return wb.apply_rewrite(_scope(project_id, lot_id), actor, kind, target_id, suggestion_id, body)

    @router.post(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/editor/{kind}/{target_id}/rewrite-suggestions/{suggestion_id}/undo",
        status_code=202,
        response_model=TaskReceipt,
    )
    def rewrite_undo(
        project_id: str,
        lot_id: str,
        kind: str,
        target_id: str,
        suggestion_id: str,
        body: RewriteApplyBody,
        actor: ActorContext = Depends(_require_auth),
    ):
        return wb.undo_rewrite(_scope(project_id, lot_id), actor, kind, target_id, suggestion_id, body)

    @router.post(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/check/uploads",
        status_code=202,
        response_model=TaskReceipt,
    )
    def check_upload(
        project_id: str,
        lot_id: str,
        request: Request,
        file: UploadFile = File(...),
        role: str = Form(...),
        operation_key: str = Form(...),
        actor: ActorContext = Depends(_require_auth),
    ):
        if role not in CHECK_UPLOAD_ROLES:
            raise InvalidInputError("文件角色不合法", field="role")
        if getattr(getattr(request.app.state, "config", None), "enable_worker", False):
            declared = getattr(file, "size", None)
            if isinstance(declared, int) and declared > DIRECT_UPLOAD_READ_BYTES:
                name = file.filename or "upload.bin"
                _name_ok(name)
                staging_path, _unused_size, _sha = _stream_upload_to_staging(
                    file, _upload_limit(request, large=True), staging_dir=_upload_staging_dir(request)
                )
                try:
                    return wb.enqueue_check_upload_path(
                        _scope(project_id, lot_id),
                        actor,
                        filename=name,
                        path=staging_path,
                        role=role,
                        operation_key=operation_key,
                        limits=limits_snapshot(request),
                    )
                finally:
                    try:
                        os.unlink(staging_path)
                    except OSError:
                        pass
        name, data = _read_upload(file, _upload_limit(request, large=True), staging_dir=_upload_staging_dir(request))
        if getattr(getattr(request.app.state, "config", None), "enable_worker", False):
            return wb.enqueue_check_upload(
                _scope(project_id, lot_id),
                actor,
                filename=name,
                data=data,
                role=role,
                operation_key=operation_key,
                limits=limits_snapshot(request),
            )
        return wb.upload_check(
            _scope(project_id, lot_id), actor, filename=name, data=data, role=role, operation_key=operation_key
        )

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/check/uploads", response_model=CheckUploadList)
    def check_uploads(project_id: str, lot_id: str, actor: ActorContext = Depends(_require_auth)):
        return wb.list_check_uploads(_scope(project_id, lot_id), actor)

    @router.delete(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/check/uploads/{source_doc_id}",
        response_model=CheckUploadDeleteView,
    )
    def check_upload_delete(
        project_id: str, lot_id: str, source_doc_id: str, actor: ActorContext = Depends(_require_auth)
    ):
        return wb.delete_check_upload(_scope(project_id, lot_id), actor, source_doc_id)

    @router.post(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/check/runs", status_code=202, response_model=TaskReceipt
    )
    def check_run(project_id: str, lot_id: str, body: ReviewRunBody, actor: ActorContext = Depends(_require_auth)):
        return wb.create_review(_scope(project_id, lot_id), actor, body, allow_rule_fallback=body.allow_rule_fallback)

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/check/runs", response_model=ReviewRunList)
    def check_runs(
        project_id: str,
        lot_id: str,
        mode: str | None = None,
        cursor: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        actor: ActorContext = Depends(_require_auth),
    ):
        return wb.reviews(_scope(project_id, lot_id), actor, mode=mode, cursor=cursor, limit=limit)

    @router.get(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/check/runs/{report_id}", response_model=ReviewReport
    )
    def check_run_get(
        project_id: str,
        lot_id: str,
        report_id: str,
        cursor: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        actor: ActorContext = Depends(_require_auth),
    ):
        return wb.review_view(_scope(project_id, lot_id), actor, report_id, cursor=cursor, limit=limit)

    @router.post(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/check/runs/{report_id}/findings/{finding_id}/disposition",
        response_model=ReviewFinding,
    )
    def check_disposition(
        project_id: str,
        lot_id: str,
        report_id: str,
        finding_id: str,
        body: FindingDispositionBody,
        actor: ActorContext = Depends(_require_auth),
    ):
        return wb.review_disposition(_scope(project_id, lot_id), actor, report_id, finding_id, body)

    @router.post(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/check/runs/{report_id}/exports",
        status_code=202,
        response_model=TaskReceipt,
    )
    def check_export(
        project_id: str, lot_id: str, report_id: str, body: ExportBody, actor: ActorContext = Depends(_require_auth)
    ):
        return wb.export_review(_scope(project_id, lot_id), actor, report_id, body)

    @router.get(
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/override-audit", response_model=OverrideAuditPage
    )
    def override_audit(
        project_id: str,
        lot_id: str,
        target_type: str | None = None,
        target_id: str | None = None,
        cursor: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        actor: ActorContext = Depends(_require_auth),
    ):
        return wb.audit(
            _scope(project_id, lot_id), actor, target_type=target_type, target_id=target_id, limit=limit, cursor=cursor
        )

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/overrides", response_model=OverrideAuditPage)
    def overrides_alias(
        project_id: str,
        lot_id: str,
        target_type: str | None = None,
        target_id: str | None = None,
        cursor: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        actor: ActorContext = Depends(_require_auth),
    ):
        return wb.audit(
            _scope(project_id, lot_id), actor, target_type=target_type, target_id=target_id, limit=limit, cursor=cursor
        )
