"""Word template and external chapter import routes for the workbench."""
from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile

from fastapi import APIRouter, Depends, Query, Request, UploadFile

from core.contracts.workbench import TaskReceipt
from core.contracts.workbench_documents import RagReindexView, RagSearchView, RagStatusView, WordTemplateView
from interfaces.api.body_limit import BodyLimitError
from core.errors import InvalidInputError, InvalidStateError
from core.models import ActorContext, Scope
from core.services.core import CoreService
from interfaces.api.dependencies import _require_auth, _scope
from interfaces.api.workbench_models import ChapterImportBody

_MAX_UPLOAD = 200 * 1024 * 1024
# M-4: stage uploads inside the workspace (0700) instead of the shared /tmp.
UPLOAD_STAGING_DIRNAME = ".upload-staging"
DIRECT_UPLOAD_READ_BYTES = 4 * 1024 * 1024
UPLOAD_IO_CHUNK = 1024 * 1024


def _project_scope(service: CoreService, project_id: str) -> Scope:
    from core.storage.db import ProjectPaths, connect_project_db
    paths = ProjectPaths.for_project(service.projects_root, project_id)
    try:
        with connect_project_db(paths, "project.db") as conn:
            row = conn.execute("SELECT lot_id FROM lots WHERE project_id=? ORDER BY lot_id LIMIT 1",
                               (project_id,)).fetchone()
            if row is not None:
                return Scope(project_id=project_id, lot_id=str(row["lot_id"]))
    except Exception:
        pass
    return Scope(project_id=project_id, lot_id="LOT-01")


def register(router: APIRouter, service: CoreService) -> None:
    wb = service.workbench

    @router.get("/api/v1/projects/{project_id}/word-template", response_model=WordTemplateView)
    def get_word_template(project_id: str, actor: ActorContext = Depends(_require_auth)):
        service.access.authorize_project(actor, project_id, "lot.read")
        return wb.get_word_template(_project_scope(service, project_id), actor)

    @router.put("/api/v1/projects/{project_id}/word-template", response_model=WordTemplateView,
                openapi_extra={"requestBody": {"required": True, "content": {"multipart/form-data": {
                    "schema": {"type": "object", "required": ["file", "expected_template_revision", "operation_key"],
                               "properties": {
                                   "file": {"type": "string", "format": "binary"},
                                   "expected_template_revision": {"type": "integer", "minimum": 0},
                                   "operation_key": {"type": "string", "maxLength": 64},
                               }}}}}})
    async def put_word_template(project_id: str, request: Request,
                                actor: ActorContext = Depends(_require_auth)):
        if not request.headers.get("content-type", "").startswith("multipart/form-data"):
            raise InvalidInputError("Word 模板必须使用 multipart/form-data 上传", field="file")
        form = await request.form()
        upload = form.get("file")
        if upload is None or not hasattr(upload, "read"):
            raise InvalidInputError("缺少 Word 模板文件", field="file")
        filename = str(getattr(upload, "filename", "") or "template.docx")
        if not filename.lower().endswith(".docx"):
            raise InvalidInputError("Word 模板仅支持 .docx", field="file")
        data = await upload.read(32 * 1024 * 1024 + 1)
        if len(data) > 32 * 1024 * 1024:
            raise InvalidInputError("Word 模板不能超过 32 MiB", field="file")
        raw_expected = form.get("expected_template_revision")
        raw_operation = form.get("operation_key")
        if raw_expected is None or str(raw_expected).strip() == "":
            raise InvalidInputError("缺少 expected_template_revision", field="expected_template_revision")
        if raw_operation is None or str(raw_operation).strip() == "":
            raise InvalidInputError("缺少 operation_key", field="operation_key")
        try:
            expected = int(str(raw_expected))
            operation_key = str(raw_operation)
        except (TypeError, ValueError) as exc:
            raise InvalidInputError("模板版本或操作键不合法", field="expected_template_revision") from exc
        return wb.bind_word_template(_project_scope(service, project_id), actor,
                                     filename=filename, data=data,
                                     expected_template_revision=expected,
                                     operation_key=operation_key)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/document-modules/imports",
                 status_code=202, response_model=TaskReceipt,
                 openapi_extra={"requestBody": {"required": True, "content": {"multipart/form-data": {
                     "schema": {"type": "object", "required": ["file", "operation_key", "expected_baseline_revision", "expected_outline_revision"],
                                "properties": {
                                    "file": {"type": "string", "format": "binary"},
                                    "mode": {"type": "string", "enum": ["create", "replace"]},
                                    "title": {"type": "string"},
                                    "parent_id": {"type": "string"},
                                    "after_module_id": {"type": "string"},
                                    "module_id": {"type": "string"},
                                    "expected_baseline_revision": {"type": "integer", "minimum": 0},
                                    "expected_outline_revision": {"type": "integer", "minimum": 0},
                                    "expected_module_revision": {"type": "integer", "minimum": 1},
                                    "expected_document_revision": {"type": "integer", "minimum": 0},
                                    "operation_key": {"type": "string", "maxLength": 64},
                                    "confirmation": {"type": "string", "description": "JSON 字符串"},
                                }}}}}})
    async def import_module(project_id: str, lot_id: str, request: Request,
                            actor: ActorContext = Depends(_require_auth)):
        if not request.headers.get("content-type", "").startswith("multipart/form-data"):
            raise InvalidInputError("章节导入必须使用 multipart/form-data", field="file")
        form = await request.form()
        upload = form.get("file")
        if upload is None or not hasattr(upload, "read"):
            raise InvalidInputError("缺少 Word 章节文件", field="file")
        filename = str(getattr(upload, "filename", "") or "chapter.docx")
        if not filename.lower().endswith(".docx"):
            raise InvalidInputError("章节导入仅支持 .docx", field="file")
        limits = getattr(request.state, "document_limits", None)
        max_upload = int(getattr(limits, "upload_bytes", _MAX_UPLOAD))
        data = await upload.read(max_upload + 1)
        if len(data) > max_upload:
            raise InvalidInputError(
                f"章节文件超过 {max_upload // (1024 * 1024)} MiB 上传上限", field="file")
        try:
            confirmation = json.loads(str(form.get("confirmation"))) if form.get("confirmation") else None
            body = ChapterImportBody(
                mode=str(form.get("mode") or "create"),
                title=str(form.get("title")) if form.get("title") else None,
                parent_id=str(form.get("parent_id")) if form.get("parent_id") else None,
                after_module_id=str(form.get("after_module_id")) if form.get("after_module_id") else None,
                module_id=str(form.get("module_id")) if form.get("module_id") else None,
                expected_baseline_revision=int(str(form.get("expected_baseline_revision") or 0)),
                expected_outline_revision=int(str(form.get("expected_outline_revision") or 0)),
                expected_module_revision=(int(str(form.get("expected_module_revision")))
                                          if form.get("expected_module_revision") else None),
                expected_document_revision=(int(str(form.get("expected_document_revision")))
                                            if form.get("expected_document_revision") else None),
                operation_key=str(form.get("operation_key") or ""),
                confirmation=confirmation,
            )
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise InvalidInputError("章节导入参数不合法", field="file") from exc
        if not body.operation_key:
            raise InvalidInputError("缺少 operation_key", field="operation_key")
        return wb.import_chapter(_scope(project_id, lot_id), actor, body,
                                 filename=filename, data=data)

    # -- V1.4 Wave 1 scoped RAG -------------------------------------------

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/rag/search",
                response_model=RagSearchView)
    def rag_search(project_id: str, lot_id: str, q: str = Query(min_length=1, max_length=500),
                   limit: int = Query(default=8, ge=1, le=50),
                   actor: ActorContext = Depends(_require_auth)):
        from core.services.context_assembly import assemble_context_bundle

        scope = _scope(project_id, lot_id)
        service.access.authorize(actor, scope, "lot.read")
        with wb.repo.open_readonly(scope, actor) as (_paths, conn, _repo):
            bundle = assemble_context_bundle(
                conn, scope, actor, purpose="source_search", query=q,
                settings=service.settings, top_k=limit, max_chars=24000,
            )
        blocks = list(bundle.authoritative_blocks) + list(bundle.confirmed_ocr_blocks)
        return {
            "query": q,
            "mode": bundle.receipt.mode,
            "degraded_reason": bundle.receipt.degraded_reason,
            "generation_id": bundle.receipt.generation_id,
            "hit_count": len(blocks),
            "items": [
                {
                    "anchor_id": block.anchor_id,
                    "source_doc_id": block.source_doc_id,
                    "page_or_section": block.page_or_section,
                    "heading_path": block.heading_path,
                    "text": block.untrusted_text[:2000],
                    "style_reference_only": block.style_reference_only,
                }
                for block in blocks[:limit]
            ],
        }

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/rag/status",
                response_model=RagStatusView)
    def rag_status(project_id: str, lot_id: str, actor: ActorContext = Depends(_require_auth)):
        from core.storage.rag_store import RetrievalStore

        scope = _scope(project_id, lot_id)
        service.access.authorize(actor, scope, "lot.read")
        with wb.repo.open_readonly(scope, actor) as (_paths, conn, _repo):
            store = RetrievalStore(conn, scope)
            generation = store.latest_ready_generation()
            try:
                active_sources = len(store.list_active_sources_for_indexing())
            except Exception:
                active_sources = 0
            try:
                generations = int(conn.execute(
                    "SELECT COUNT(*) FROM retrieval_index_generations WHERE project_id=? AND lot_id=?",
                    (scope.project_id, scope.lot_id),
                ).fetchone()[0])
            except Exception:
                generations = 0
        return {
            "ready": generation is not None,
            "generation_id": str(generation["generation_id"]) if generation else None,
            "active_sources": active_sources,
            "index_generations": generations,
            "embedded_chunks": 0,
            "degraded_reason": None if generation is not None else "INDEX_MISSING",
        }

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/rag/reindex",
                 response_model=RagReindexView)
    def rag_reindex(project_id: str, lot_id: str,
                    operation_key: str | None = Query(default=None, max_length=64),
                    actor: ActorContext = Depends(_require_auth)):
        from core.services.workbench.rag_sync import sync_workbench_rag_index

        scope = _scope(project_id, lot_id)
        service.access.authorize(actor, scope, "lot.write")
        operation_id = operation_key or f"cli-rag-reindex-{scope.project_id}-{scope.lot_id}"
        receipt = sync_workbench_rag_index(
            wb.repo, scope, actor, settings=service.settings, operation_id=operation_id,
        )
        generation_id = getattr(receipt, "generation_id", None) if receipt is not None else None
        return {
            "ok": generation_id is not None,
            "generation_id": str(generation_id) if generation_id else None,
            "operation_id": operation_id,
            "degraded_reason": None if generation_id else "REINDEX_UNAVAILABLE",
        }

def _ensure_staging_dir(staging_dir: str | os.PathLike[str] | None) -> str:
    """Create and verify the private 0700 upload staging directory."""
    if staging_dir is None:
        raise InvalidStateError("上传暂存目录未配置，已拒绝写入共享临时目录", field="file")
    path = os.fspath(staging_dir)
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
        info = os.lstat(path)
    except OSError as exc:
        raise InvalidStateError("上传暂存目录不可用，请检查工作区权限", field="file") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise InvalidStateError("上传暂存目录不安全（符号链接或非目录）", field="file")
    if stat.S_IMODE(info.st_mode) != 0o700:
        try:
            os.chmod(path, 0o700)
        except OSError as exc:
            raise InvalidStateError("上传暂存目录无法收紧为 0700", field="file") from exc
    return path


def _read_upload_stream(file: UploadFile, limit: int) -> bytes:
    """Read a small upload directly, bounded, without a second disk copy."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = file.file.read(UPLOAD_IO_CHUNK)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise BodyLimitError(
                413, "PAYLOAD_TOO_LARGE", f"文件超过 {limit // (1024 * 1024)} MiB 上限")
        chunks.append(chunk)
    return b"".join(chunks)


def _stream_upload_to_staging(
    file: UploadFile, limit: int, *, staging_dir: str | os.PathLike[str] | None = None,
) -> tuple[str, int, str]:
    """Stream an upload to a 0600 staging file in 1 MiB chunks.

    Returns ``(staging_path, size, sha256)``; the caller owns the temp file.
    Size is checked while writing, so an oversized upload never becomes one
    giant in-memory buffer.  ``staging_dir`` must be the workspace 0700
    sub-directory; passing ``None`` fails closed instead of falling back to
    ``/tmp``.
    """
    directory = _ensure_staging_dir(staging_dir)
    descriptor, staging_path = tempfile.mkstemp(prefix="gaw-upload-", dir=directory)
    digest = hashlib.sha256()
    total = 0
    try:
        try:
            os.fchmod(descriptor, 0o600)
            sink = os.fdopen(descriptor, "wb")
        except BaseException:
            # fchmod/fdopen failure used to leak the raw mkstemp descriptor.
            try:
                os.close(descriptor)
            except OSError:
                pass
            raise
        with sink:
            while True:
                chunk = file.file.read(UPLOAD_IO_CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise BodyLimitError(
                        413, "PAYLOAD_TOO_LARGE",
                        f"文件超过 {limit // (1024 * 1024)} MiB 上限",
                    )
                sink.write(chunk)
                digest.update(chunk)
            sink.flush()
            os.fsync(sink.fileno())
    except BaseException:
        try:
            os.unlink(staging_path)
        except OSError:
            pass
        raise
    return staging_path, total, digest.hexdigest()
