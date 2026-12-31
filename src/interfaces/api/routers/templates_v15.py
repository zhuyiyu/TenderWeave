"""REQ-11 template packs, mappings, chapter export/replace and assembly routes."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.concurrency import run_in_threadpool

from core.errors import InvalidInputError
from core.security.ooxml_document import open_safe_docx_path
from core.storage.db import ProjectPaths
from interfaces.api.dependencies import _require_auth, _scope
from interfaces.api.upload_stream import stream_upload_to_private_file

_FILENAME_RE = r"^[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._-]{0,114}\.docx$"


class MappingConfirmBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mapping_ids: list[str] | None = None
    overrides: list[dict[str, Any]] | None = None


class AssembleBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    module_ids: list[str] | None = None
    filename: str | None = Field(default=None, max_length=120, pattern=_FILENAME_RE)
    include_toc: bool = True
    visual_qa: bool = False
    overwrite: bool = False

    @field_validator("filename")
    @classmethod
    def _forbid_dotdot(cls, value: str | None) -> str | None:
        if value is not None and (".." in value or "/" in value or "\\" in value):
            raise ValueError("filename 不允许路径穿越字符")
        return value


def _upload_limits(request: Request, service: Any) -> dict[str, int]:
    limits = getattr(request.state, "document_limits", None)
    if limits is not None:
        return {"large_upload_bytes": int(getattr(limits, "large_upload_bytes", 1024 * 1024 * 1024))}
    try:
        raw = service.settings.hard_limits()
    except Exception:
        raw = {"large_upload_bytes": 1024 * 1024 * 1024}
    return {"large_upload_bytes": int(raw.get("large_upload_bytes") or 1024 * 1024 * 1024)}


def _staging_dir(service: Any, scope: Any) -> Path:
    paths = ProjectPaths.for_project(service.projects_root, scope.project_id)
    return paths.root / "02_work" / scope.lot_id / ".staging"


def register(router: APIRouter, service: Any) -> None:
    wb = service.workbench

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/templates/packs")
    async def register_pack(
        project_id: str,
        lot_id: str,
        request: Request,
        kind: str = Form(...),
        name: str = Form(...),
        is_workspace_shared: bool = Form(False),
        file: UploadFile = File(...),
        actor: Any = Depends(_require_auth),
    ) -> dict[str, Any]:
        if kind not in {"tender_statutory", "company_layout"}:
            raise InvalidInputError("模板类型不合法", field="kind")
        if not name.strip() or len(name) > 200:
            raise InvalidInputError("模板名称不合法", field="name")
        filename = file.filename or "template.docx"
        suffix = Path(filename).suffix.lower()
        if suffix != ".docx":
            raise InvalidInputError("模板仅支持 .docx（拒绝 .docm 含宏文件）",
                                    code="DOCX_SANITIZE_UNSUPPORTED", field="file")
        scope = _scope(project_id, lot_id)
        limits = _upload_limits(request, service)
        max_bytes = min(limits["large_upload_bytes"], 128 * 1024 * 1024)
        staging = _staging_dir(service, scope)
        staged: Path | None = None
        try:
            staged, _size, _sha = stream_upload_to_private_file(
                file, staging, max_bytes=max_bytes, suffix=suffix)
            archive = await run_in_threadpool(open_safe_docx_path, staged)
            archive.close()
            return await run_in_threadpool(
                wb.register_uploaded_template, scope, actor, staged_path=staged,
                kind=kind, name=name, is_workspace_shared=is_workspace_shared)
        finally:
            if staged is not None:
                try:
                    staged.unlink()
                except OSError:
                    pass

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/templates/mappings/plan")
    def plan_mappings(project_id: str, lot_id: str,
                      actor: Any = Depends(_require_auth)) -> dict[str, Any]:
        return wb.plan_template_mappings(_scope(project_id, lot_id), actor)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/templates/mappings/confirm")
    def confirm_mappings(project_id: str, lot_id: str, body: MappingConfirmBody,
                         actor: Any = Depends(_require_auth)) -> dict[str, Any]:
        return wb.confirm_template_mappings(_scope(project_id, lot_id), actor, **body.model_dump())

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/draft/chapters/{module_id}/export")
    def export_chapter(project_id: str, lot_id: str, module_id: str,
                       force_locked: bool = False, actor: Any = Depends(_require_auth)) -> dict[str, Any]:
        return wb.export_chapter_docx(_scope(project_id, lot_id), actor,
                                      module_id=module_id, force_locked=force_locked)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/draft/chapters/{module_id}/replace")
    async def replace_chapter(project_id: str, lot_id: str, module_id: str, request: Request,
                              file: UploadFile = File(...),
                              actor: Any = Depends(_require_auth)) -> dict[str, Any]:
        filename = file.filename or "chapter.docx"
        suffix = Path(filename).suffix.lower()
        if suffix != ".docx":
            raise InvalidInputError("分章替换仅支持 .docx（拒绝 .docm 含宏文件）",
                                    code="DOCX_SANITIZE_UNSUPPORTED", field="file")
        scope = _scope(project_id, lot_id)
        limits = _upload_limits(request, service)
        staging = _staging_dir(service, scope)
        staged: Path | None = None
        try:
            staged, _size, _sha = stream_upload_to_private_file(
                file, staging, max_bytes=limits["large_upload_bytes"], suffix=suffix)
            archive = await run_in_threadpool(open_safe_docx_path, staged)
            archive.close()
            return await run_in_threadpool(
                wb.replace_chapter_docx, scope, actor, module_id=module_id, file_path=staged)
        finally:
            if staged is not None:
                try:
                    staged.unlink()
                except OSError:
                    pass

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/draft/assemble")
    def assemble(project_id: str, lot_id: str, body: AssembleBody,
                 actor: Any = Depends(_require_auth)) -> dict[str, Any]:
        return wb.assemble_docx(_scope(project_id, lot_id), actor, **body.model_dump())
