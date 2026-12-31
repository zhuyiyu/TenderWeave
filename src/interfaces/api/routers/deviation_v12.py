"""V1.2 deviation routes; separate file keeps the legacy router within LOC limits."""
from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile

from core.contracts.workbench_documents import (
    DeviationApplyBody, DeviationApplyView, DeviationDraftBody, DeviationImportView, DeviationPage,
    DeviationPatchBody, DeviationReadinessBody, DeviationUnmergeBody, DeviationUnmergeView,
    ExportBody,
)
from core.errors import InvalidInputError
from core.models import ActorContext
from interfaces.api.dependencies import _require_auth, _scope
from interfaces.api.workbench_models import (
    DeviationCreateBody, DeviationDeleteBody, DeviationMergeBody, DeviationRestoreBody,
    FrameBody, VendorSyncBody,
)


def _read(file: UploadFile) -> tuple[str, bytes]:
    name = file.filename or "upload.bin"
    data = file.file.read(200 * 1024 * 1024 + 1)
    if len(data) > 200 * 1024 * 1024:
        raise InvalidInputError("文件超过安全上限", field="file")
    return name, data


def register(router: APIRouter, service) -> None:
    wb = service.workbench

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/deviation/rows",
                response_model=DeviationPage)
    def rows(project_id: str, lot_id: str, level: str = "all", readiness: str = "all",
             owner: str | None = None, verdict: str | None = None, search: str | None = None,
             q: str | None = None, status: str | None = None, readiness_color: str | None = None,
             domain: str = "technical", include_deleted: bool = False, cursor: str | None = None,
             limit: int = Query(default=50, ge=1, le=200),
             actor: ActorContext = Depends(_require_auth)):
        effective_readiness = readiness_color or status or readiness
        if effective_readiness in {"", "all"}:
            effective_readiness = "all"
        return wb.deviation_view(_scope(project_id, lot_id), actor, level=level,
                                 readiness=effective_readiness, owner=owner, verdict=verdict,
                                 search=search or q, domain=domain, include_deleted=include_deleted,
                                 limit=limit, cursor=cursor)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/deviation/rows", status_code=201)
    def create(project_id: str, lot_id: str, body: DeviationCreateBody,
               actor: ActorContext = Depends(_require_auth)):
        return wb.create_deviation_row(_scope(project_id, lot_id), actor, body)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/deviation/rows/{row_id}/unlock")
    def unlock(project_id: str, lot_id: str, row_id: str,
               actor: ActorContext = Depends(_require_auth)):
        return wb.unlock_deviation(_scope(project_id, lot_id), actor, row_id)

    @router.patch("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/deviation/rows/{row_id}")
    def patch(project_id: str, lot_id: str, row_id: str, body: DeviationPatchBody,
              actor: ActorContext = Depends(_require_auth)):
        return wb.patch_deviation(_scope(project_id, lot_id), actor, row_id, body)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/deviation/rows/delete")
    def delete(project_id: str, lot_id: str, body: DeviationDeleteBody,
               actor: ActorContext = Depends(_require_auth)):
        return wb.delete_deviation_rows(_scope(project_id, lot_id), actor, body)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/deviation/rows/restore")
    def restore(project_id: str, lot_id: str, body: DeviationRestoreBody,
                actor: ActorContext = Depends(_require_auth)):
        return wb.restore_deviation_rows(_scope(project_id, lot_id), actor, body)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/deviation/rows/merge")
    def merge(project_id: str, lot_id: str, body: DeviationMergeBody,
              actor: ActorContext = Depends(_require_auth)):
        return wb.merge_deviation_rows(_scope(project_id, lot_id), actor, body)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/deviation/rows/readiness")
    def readiness(project_id: str, lot_id: str, body: DeviationReadinessBody,
                  actor: ActorContext = Depends(_require_auth)):
        return wb.set_deviation_readiness(_scope(project_id, lot_id), actor, body)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/deviation/rows/unmerge",
                 response_model=DeviationUnmergeView)
    def unmerge(project_id: str, lot_id: str, body: DeviationUnmergeBody,
                actor: ActorContext = Depends(_require_auth)):
        return wb.unmerge_deviation_rows(_scope(project_id, lot_id), actor, body)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/deviation/frame",
                 status_code=202)
    def frame(project_id: str, lot_id: str, body: FrameBody | None = None,
              actor: ActorContext = Depends(_require_auth)):
        return wb.frame_deviation(_scope(project_id, lot_id), actor, body)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/deviation/draft",
                 status_code=202)
    def draft(project_id: str, lot_id: str, body: DeviationDraftBody,
              actor: ActorContext = Depends(_require_auth)):
        scope = _scope(project_id, lot_id)
        domain = {"technical": "technical", "commercial": "commercial", "all": "both"}[body.kind]
        options: dict[str, Any] = {"domain": domain, "bypass_cache": body.bypass_cache,
                                   "resume": body.resume, "checkpoint_id": body.checkpoint_id}
        try:
            params = inspect.signature(wb.generate_deviation).parameters
        except (TypeError, ValueError):
            accepted = options
        else:
            if any(param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()):
                accepted = options
            else:
                accepted = {key: value for key, value in options.items() if key in params}
        return wb.generate_deviation(
            scope, actor, body.operation_key,
            allow_rule_fallback=False,
            mode="ai_draft",
            expected_baseline_revision=body.expected_baseline_revision,
            response_prefix=None,
            **accepted,
        ) | {"domain": domain, "bypass_cache": body.bypass_cache}

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/deviation/imports",
                 status_code=202)
    def imports(project_id: str, lot_id: str, request: Request,
                file: UploadFile = File(...),
                expected_deviation_revision: int = Form(...), operation_key: str = Form(...),
                domain: str = Form("technical"),
                allow_rule_fallback: bool = Form(False),
                actor: ActorContext = Depends(_require_auth)):
        name, data = _read(file)
        suffix = Path(name).suffix.lower()
        if suffix not in {".xlsx", ".docx"} or not data.startswith(b"PK\x03\x04"):
            raise InvalidInputError("偏离表仅支持有效的 .xlsx 或 .docx 文件", field="file")
        return wb.import_deviation(_scope(project_id, lot_id), actor, filename=name, data=data,
                                   expected_deviation_revision=expected_deviation_revision,
                                   operation_key=operation_key, domain=domain,
                                   allow_rule_fallback=allow_rule_fallback)

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/deviation/imports/{import_id}",
                response_model=DeviationImportView)
    def import_view(project_id: str, lot_id: str, import_id: str, cursor: str | None = None,
                    limit: int = Query(default=50, ge=1, le=200),
                    actor: ActorContext = Depends(_require_auth)):
        return wb.deviation_import_view(_scope(project_id, lot_id), actor, import_id,
                                        cursor=cursor, limit=limit)

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/deviation/imports/{import_id}/targets")
    def import_targets(project_id: str, lot_id: str, import_id: str, q: str = "",
                       cursor: str | None = None, limit: int = Query(default=50, ge=1, le=200),
                       actor: ActorContext = Depends(_require_auth)):
        return wb.deviation_import_targets(_scope(project_id, lot_id), actor, import_id,
                                           q=q, cursor=cursor, limit=limit)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/deviation/imports/{import_id}/apply",
                 response_model=DeviationApplyView)
    def import_apply(project_id: str, lot_id: str, import_id: str, body: DeviationApplyBody,
                     actor: ActorContext = Depends(_require_auth)):
        return wb.apply_deviation_import(_scope(project_id, lot_id), actor, import_id, body)

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/deviation/template")
    def template_show(project_id: str, lot_id: str, domain: str = "technical",
                      actor: ActorContext = Depends(_require_auth)):
        return wb.deviation_template_view(_scope(project_id, lot_id), actor, domain=domain)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/deviation/sync-vendor",
                 status_code=202)
    def sync(project_id: str, lot_id: str, body: VendorSyncBody,
             actor: ActorContext = Depends(_require_auth)):
        return wb.sync_vendor_deviation(_scope(project_id, lot_id), actor, body)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/deviation/exports",
                 status_code=202)
    def exports(project_id: str, lot_id: str, body: ExportBody,
                actor: ActorContext = Depends(_require_auth)):
        if "style" not in body.model_fields_set and (body.format or "xlsx") == "xlsx":
            body = body.model_copy(update={"style": "minimal_submission"})
        return wb.export_deviation(_scope(project_id, lot_id), actor, body)
