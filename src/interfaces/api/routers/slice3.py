"""HTTP adapters for V1.2 slice 3 outline, chapter, attachment and vendor extras."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Header, Query
from fastapi.responses import Response

from core.contracts.workbench_documents import (
    AttachmentComposeBody, AttachmentPatchBody, ChapterApplyBody, ChapterDraftBody,
    OutlineBaseBody, OutlinePatchBody, OutlineView, PreviewMetadata, VendorCreatedView,
    VendorPatchBody,
)
from core.errors import InvalidInputError
from core.models import ActorContext
from interfaces.api.dependencies import _require_auth, _scope
from core.contracts.workbench_documents import AssignmentBulkBody


def register(router: APIRouter, service) -> None:
    wb = service.workbench

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/previews/{preview_id}",
                response_model=PreviewMetadata)
    def slice3_preview_meta(project_id: str, lot_id: str, preview_id: str,
                     actor: ActorContext = Depends(_require_auth)):
        scope = _scope(project_id, lot_id)
        with wb.repo.open(scope, actor) as (_, conn, _repo):
            row = conn.execute("SELECT * FROM document_previews WHERE project_id=? AND lot_id=? AND preview_id=?",
                               (project_id, lot_id, preview_id)).fetchone()
            if row is None:
                raise __import__("core.errors", fromlist=["NotFoundError"]).NotFoundError("预览不存在", field="preview_id")
            return {"preview_id": row["preview_id"],
                    "source_ref": {"source_doc_id": row["source_doc_id"], "version": int(row["source_version"]),
                                   "sha256": row["original_sha256"]} if row["source_doc_id"] else None,
                    "artifact_id": row["artifact_id"],
                    "content_url": f"/api/v1/projects/{project_id}/lots/{lot_id}/workbench/previews/{preview_id}/content",
                    "image_url": f"/api/v1/projects/{project_id}/lots/{lot_id}/workbench/previews/{preview_id}/content?format=png" if row["image_artifact_id"] else None,
                    "page_count": int(row["page_count"])}

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/previews/{preview_id}/content",
                response_class=Response,
                responses={
                    200: {"description": "预览二进制",
                          "content": {
                              "application/pdf": {"schema": {"type": "string", "format": "binary"}},
                              "image/png": {"schema": {"type": "string", "format": "binary"}},
                          }},
                    206: {"description": "PDF 范围响应",
                          "headers": {
                              "Content-Range": {"schema": {"type": "string"}},
                              "Accept-Ranges": {"schema": {"type": "string"}},
                          },
                          "content": {"application/pdf": {"schema": {"type": "string", "format": "binary"}}}},
                    416: {"description": "Range 不可满足",
                          "headers": {
                              "Content-Range": {"schema": {"type": "string"}},
                              "Accept-Ranges": {"schema": {"type": "string"}},
                          }},
                })
    def slice3_preview_content(project_id: str, lot_id: str, preview_id: str,
                        range_header: str | None = Header(default=None, alias="Range"),
                        format: str | None = None, actor: ActorContext = Depends(_require_auth)):
        if format not in {None, "pdf", "png"}:
            raise InvalidInputError("不支持的预览格式，仅支持 pdf 或 png", field="format")
        scope = _scope(project_id, lot_id)
        with wb.repo.open(scope, actor) as (_, conn, _repo):
            row = conn.execute("SELECT * FROM document_previews WHERE project_id=? AND lot_id=? AND preview_id=?",
                               (project_id, lot_id, preview_id)).fetchone()
            if row is None:
                raise __import__("core.errors", fromlist=["NotFoundError"]).NotFoundError("预览不存在", field="preview_id")
            artifact_id = row["image_artifact_id"] if format == "png" else row["pdf_artifact_id"]
        if not artifact_id:
            return Response(status_code=404)
        data = service.artifacts.read_artifact(scope, artifact_id, actor)
        media = "image/png" if format == "png" else "application/pdf"
        etag = '"' + __import__("hashlib").sha256(data).hexdigest() + '"'
        headers = {"ETag": etag, "Cache-Control": "private, no-store",
                   "Content-Disposition": "inline", "X-Content-Type-Options": "nosniff"}
        if format == "png":
            return Response(content=data, media_type=media, headers=headers)
        headers["Accept-Ranges"] = "bytes"
        if range_header and range_header.startswith("bytes="):
            try:
                raw = range_header.removeprefix("bytes=").split(",", 1)[0]
                first, _, last = raw.partition("-")
                if not first and last:
                    suffix = int(last)
                    if suffix <= 0:
                        raise ValueError
                    start, end = max(0, len(data) - suffix), len(data) - 1
                else:
                    start = int(first) if first else 0
                    end = int(last) if last else len(data) - 1
                if start < 0 or end < start or start >= len(data):
                    raise ValueError
                end = min(end, len(data) - 1)
            except ValueError:
                return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{len(data)}"})
            headers["Content-Range"] = f"bytes {start}-{end}/{len(data)}"
            return Response(content=data[start:end + 1], status_code=206, media_type=media, headers=headers)
        return Response(content=data, media_type=media, headers=headers)

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/document-modules/outline")
    def outline(project_id: str, lot_id: str, actor: ActorContext = Depends(_require_auth)):
        return wb.outline_view(_scope(project_id, lot_id), actor)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/document-modules/outline/generate",
                 status_code=202)
    def generate(project_id: str, lot_id: str, body: OutlineBaseBody,
                 actor: ActorContext = Depends(_require_auth)):
        return wb.generate_outline(_scope(project_id, lot_id), actor, body)

    @router.patch("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/document-modules/outline",
                  response_model=OutlineView)
    def patch(project_id: str, lot_id: str, body: OutlinePatchBody,
              actor: ActorContext = Depends(_require_auth)):
        return wb.patch_outline(_scope(project_id, lot_id), actor, body)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/document-modules/{module_id}/drafts",
                 status_code=202)
    def draft(project_id: str, lot_id: str, module_id: str, body: ChapterDraftBody,
              actor: ActorContext = Depends(_require_auth)):
        return wb.draft_chapter(_scope(project_id, lot_id), actor, module_id, body)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/document-modules/{module_id}/drafts/{task_id}/apply",
                 status_code=202)
    def apply_draft(project_id: str, lot_id: str, module_id: str, task_id: str, body: ChapterApplyBody,
                    actor: ActorContext = Depends(_require_auth)):
        return wb.apply_chapter(_scope(project_id, lot_id), actor, module_id, task_id, body)

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/editor/{kind}/{target_id}/attachments")
    def attachments(project_id: str, lot_id: str, kind: str, target_id: str, revision: int | None = None,
                    actor: ActorContext = Depends(_require_auth)):
        return wb.attachment_view(_scope(project_id, lot_id), actor, kind, target_id, revision)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/editor/{kind}/{target_id}/attachments",
                 status_code=202)
    def compose(project_id: str, lot_id: str, kind: str, target_id: str, body: AttachmentComposeBody,
                actor: ActorContext = Depends(_require_auth)):
        return wb.compose_attachments(_scope(project_id, lot_id), actor, kind, target_id, body)

    @router.patch("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/editor/{kind}/{target_id}/attachments",
                  status_code=202)
    def patch_attachments(project_id: str, lot_id: str, kind: str, target_id: str,
                          body: AttachmentPatchBody, actor: ActorContext = Depends(_require_auth)):
        return wb.patch_attachments(_scope(project_id, lot_id), actor, kind, target_id, body)

    @router.patch("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/vendors/{vendor_id}",
                  response_model=VendorCreatedView)
    def patch_vendor(project_id: str, lot_id: str, vendor_id: str, body: VendorPatchBody,
                     actor: ActorContext = Depends(_require_auth)):
        return wb.patch_vendor(_scope(project_id, lot_id), actor, vendor_id, body)

    @router.delete("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/vendors/{vendor_id}", status_code=204)
    def delete_vendor(project_id: str, lot_id: str, vendor_id: str, expected_revision: int = Query(..., ge=1),
                      operation_key: str = Query(...), actor: ActorContext = Depends(_require_auth)):
        wb.delete_vendor(_scope(project_id, lot_id), actor, vendor_id,
                         expected_revision=expected_revision, operation_key=operation_key)
        return None

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/vendors/assignments/bulk")
    def bulk(project_id: str, lot_id: str, body: AssignmentBulkBody,
             actor: ActorContext = Depends(_require_auth)):
        return wb.bulk_assign(_scope(project_id, lot_id), actor, body)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/vendors/files/{file_id}/verify",
                 status_code=202)
    def verify_file(project_id: str, lot_id: str, file_id: str, operation_key: str = Form(...),
                    expected_file_revision: int | None = Form(default=None),
                    allow_rule_fallback: bool = Form(False),
                    actor: ActorContext = Depends(_require_auth)):
        return wb.verify_vendor_file(_scope(project_id, lot_id), actor, file_id,
                                      expected_file_revision=expected_file_revision,
                                      operation_key=operation_key, allow_rule_fallback=allow_rule_fallback)

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/vendors/files/{file_id}")
    def vendor_file(project_id: str, lot_id: str, file_id: str, revision: int | None = None,
                    actor: ActorContext = Depends(_require_auth)):
        return wb.vendor_file_view(_scope(project_id, lot_id), actor, file_id, revision)
