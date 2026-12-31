"""Scoped PDF rendering and versioned outline attachments."""

from __future__ import annotations

import json
from contextlib import closing
from typing import Any

from core.errors import DomainError, InvalidInputError, InvalidStateError, NotFoundError
from core.models import ActorContext, Scope
from core.contracts.lot_documents import (
    MediaRenderBody,
    MediaAttachmentCreateBody,
    MediaAttachmentActionBody,
    MediaReorderBody,
)
from core.security import media_sandbox
from core.services.common import load_repo
from core.services.document.outline_state import lot_state, read_registered_source_bytes
from core.storage.business import bind_media_revision
from core.storage.db import ProjectPaths, transaction, utc_now
from core.storage.worldirs import read_work_nested_bytes, write_work_nested_bytes_atomic
from core.services.materials.state import RULES_VERSION, _new_id, _loads


def latest_media_attachments(
    conn, scope: Scope, *, states: tuple[str, ...] | None = None,
) -> list[Any]:
    rows = conn.execute(
        """SELECT a.* FROM outline_media_attachments a
           JOIN (
             SELECT attachment_id, MAX(revision) AS revision
             FROM outline_media_attachments WHERE project_id=? AND lot_id=?
             GROUP BY attachment_id
           ) latest ON latest.attachment_id=a.attachment_id AND latest.revision=a.revision
           WHERE a.project_id=? AND a.lot_id=?
           ORDER BY a.section_id, a.position, a.attachment_id""",
        (scope.project_id, scope.lot_id, scope.project_id, scope.lot_id),
    ).fetchall()
    if states is not None:
        rows = [row for row in rows if str(row["state"]) in states]
    return rows


def load_media_attachment_bytes(conn, paths, scope: Scope, row) -> media_sandbox.SandboxedPng:
    source_doc_id = str(row["source_doc_id"])
    data = read_registered_source_bytes(conn, paths, scope, source_doc_id)
    pages = _loads(row["physical_pages_json"]) or []
    try:
        if not pages:
            return media_sandbox.normalize_image(data)
        page_no = int(pages[0])
        cache_path = ["rendered", source_doc_id, f"page-{page_no}-dpi200.png"]
        cached = read_work_nested_bytes(paths, scope.lot_id, cache_path)
        if cached is not None:
            return media_sandbox.validate_rendered_png(cached)
        rendered = _render_single_page(data, page_no)
        write_work_nested_bytes_atomic(paths, scope.lot_id, cache_path, rendered)
        return rendered
    except media_sandbox.PdfRasterError as exc:
        raise _media_error(exc, "source_doc_id") from None


def _render_single_page(data: bytes, page_no: int) -> media_sandbox.SandboxedPng:
    with closing(media_sandbox.iter_pdf_pages(data, str(page_no), dpi=200)) as pages:
        return media_sandbox.SandboxedPng(next(pages)["content"])


def _media_error(exc: media_sandbox.PdfRasterError, field: str) -> DomainError:
    error = InvalidInputError("无法安全处理所选媒体", code=exc.code, field=field)
    error.http_status = {
        "RASTERIZER_UNAVAILABLE": 503, "PAYLOAD_TOO_LARGE": 413, "TIMEOUT": 504,
    }.get(exc.code, error.http_status)
    return error


class DocumentMedia:
    def render_media_pages(
        self, scope: Scope, body: MediaRenderBody, actor: ActorContext,
    ) -> dict[str, Any]:
        _, conn, repo = load_repo(self.projects_root, scope, actor)
        try:
            paths = ProjectPaths.for_project(self.projects_root, scope.project_id)
            data = read_registered_source_bytes(conn, paths, scope, body.source_doc_id)
            if not data.startswith(b"%PDF-"):
                raise InvalidInputError("仅 PDF 来源支持页码渲染", field="source_doc_id")
            pages = []
            page_count = 0
            for item in media_sandbox.iter_pdf_pages(data, body.page_range, dpi=body.dpi):
                page_count = int(item["page_count"])
                page_no = int(item["physical_page_no"])
                name = f"page-{page_no}-dpi{body.dpi}.png"
                write_work_nested_bytes_atomic(
                    paths, scope.lot_id,
                    ["rendered", body.source_doc_id, name],
                    bytes(item["content"]),
                )
                pages.append({
                    "physical_page_no": page_no,
                    "dpi": item["dpi"],
                    "width": item["width"],
                    "height": item["height"],
                    "cache_name": name,
                })
            return {
                "source_doc_id": body.source_doc_id,
                "page_count": page_count,
                "dpi": body.dpi,
                "pages": pages,
                "content_inline": False,
                "receipt": {"rules_version": RULES_VERSION, "operation_key": body.operation_key},
            }
        except media_sandbox.PdfRasterError as exc:
            raise _media_error(exc, "page_range") from None
        finally:
            conn.close()

    def read_rendered_page(
        self, scope: Scope, source_doc_id: str, page_no: int, dpi: int, actor: ActorContext,
    ) -> bytes:
        _, conn, _ = load_repo(self.projects_root, scope, actor)
        conn.close()
        paths = ProjectPaths.for_project(self.projects_root, scope.project_id)
        data = read_work_nested_bytes(
            paths, scope.lot_id,
            ["rendered", source_doc_id, f"page-{page_no}-dpi{dpi}.png"],
        )
        if data is None:
            raise NotFoundError("渲染页缓存不存在", field="page_no")
        try:
            media_sandbox.validate_image(data)
        except media_sandbox.PdfRasterError as exc:
            raise _media_error(exc, "page_no") from None
        return data

    def list_media_attachments(self, scope: Scope, actor: ActorContext) -> list[dict[str, Any]]:
        _, conn, _ = load_repo(self.projects_root, scope, actor)
        try:
            return [dict(row) for row in latest_media_attachments(conn, scope)]
        finally:
            conn.close()

    def create_media_attachment(
        self, scope: Scope, body: MediaAttachmentCreateBody, actor: ActorContext,
    ) -> dict[str, Any]:
        _, conn, repo = load_repo(self.projects_root, scope, actor)
        try:
            card = conn.execute(
                """SELECT * FROM outline_cards WHERE project_id=? AND lot_id=? AND section_id=?
                   AND is_current=1 AND active=1""",
                (scope.project_id, scope.lot_id, body.section_id),
            ).fetchone()
            if card is None:
                raise NotFoundError("章节不存在或未生效", field="section_id")
            outline_revision = int(lot_state(conn, scope)["outline_revision"])
            if outline_revision != body.expected_outline_revision:
                raise InvalidStateError("大纲修订已变化", field="expected_outline_revision")
            paths = ProjectPaths.for_project(self.projects_root, scope.project_id)
            data = read_registered_source_bytes(conn, paths, scope, body.source_doc_id)
            pages: list[int] = []
            if data.startswith(b"%PDF-"):
                if body.page_no is None:
                    raise InvalidInputError("PDF 彩页必须指定页号", field="page_no")
                data = _render_single_page(data, body.page_no)
                write_work_nested_bytes_atomic(
                    paths, scope.lot_id,
                    ["rendered", body.source_doc_id, f"page-{body.page_no}-dpi200.png"], data,
                )
                pages = [body.page_no]
            else:
                media_sandbox.validate_image(data)
            attachment_id = _new_id("MAT")
            audit_id = _new_id("AUD")
            now = utc_now()
            source_row = repo.get_source(scope, body.source_doc_id)
            with transaction(conn):
                conn.execute(
                    """INSERT INTO outline_media_attachments(
                        project_id,lot_id,attachment_id,revision,section_id,card_revision,outline_revision,
                        source_doc_id,source_sha256,physical_pages_json,position,caption,state,audit_id,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (scope.project_id, scope.lot_id, attachment_id, 1, body.section_id,
                     int(card["revision"]), outline_revision, body.source_doc_id,
                     str(source_row["sha256"]), json.dumps(pages), body.position,
                     body.caption, "pending", audit_id, now),
                )
                repo.append_audit(
                    scope=scope, event_type="media_attachment_created", target_type="media_attachment",
                    target_id=attachment_id, operator=actor.operator, operation_key=body.operation_key,
                    details={"section_id": body.section_id, "audit_id": audit_id},
                )
            return {"attachment_id": attachment_id, "revision": 1, "state": "pending",
                    "section_id": body.section_id, "audit_id": audit_id}
        except media_sandbox.PdfRasterError as exc:
            raise _media_error(exc, "source_doc_id") from None
        finally:
            conn.close()

    def act_media_attachment(
        self, scope: Scope, attachment_id: str, body: MediaAttachmentActionBody, actor: ActorContext,
    ) -> dict[str, Any]:
        _, conn, repo = load_repo(self.projects_root, scope, actor)
        try:
            current = conn.execute(
                """SELECT * FROM outline_media_attachments WHERE project_id=? AND lot_id=?
                   AND attachment_id=? ORDER BY revision DESC LIMIT 1""",
                (scope.project_id, scope.lot_id, attachment_id),
            ).fetchone()
            if current is None:
                raise NotFoundError("媒体挂载不存在", field="attachment_id")
            if int(current["revision"]) != body.expected_revision:
                raise InvalidStateError("媒体挂载修订已变化", field="expected_revision")
            target_state = "confirmed" if body.action == "confirm" else "rejected"
            revision = int(current["revision"]) + 1
            audit_id = _new_id("AUD")
            now = utc_now()
            with transaction(conn):
                conn.execute(
                    """INSERT INTO outline_media_attachments(
                        project_id,lot_id,attachment_id,revision,section_id,card_revision,outline_revision,
                        source_doc_id,source_sha256,physical_pages_json,position,caption,state,audit_id,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (scope.project_id, scope.lot_id, attachment_id, revision,
                     current["section_id"], current["card_revision"], current["outline_revision"],
                     current["source_doc_id"], current["source_sha256"],
                     current["physical_pages_json"], current["position"], current["caption"],
                     target_state, audit_id, now),
                )
                if target_state == "confirmed":
                    bind_media_revision(conn, scope, int(current["outline_revision"]), attachment_id, revision)
                repo.append_audit(
                    scope=scope, event_type=f"media_attachment_{target_state}",
                    target_type="media_attachment", target_id=attachment_id,
                    operator=actor.operator, operation_key=body.operation_key,
                    details={"reason": body.reason, "audit_id": audit_id},
                )
            return {"attachment_id": attachment_id, "revision": revision,
                    "state": target_state, "audit_id": audit_id}
        finally:
            conn.close()

    def reorder_media(
        self, scope: Scope, body: MediaReorderBody, actor: ActorContext,
    ) -> dict[str, Any]:
        _, conn, repo = load_repo(self.projects_root, scope, actor)
        try:
            rows = [row for row in latest_media_attachments(conn, scope)
                    if str(row["section_id"]) == body.section_id]
            by_id = {str(row["attachment_id"]): row for row in rows}
            if set(by_id) != set(body.attachment_ids):
                raise InvalidInputError("排序必须完整覆盖该章节媒体挂载", field="attachment_ids")
            with transaction(conn):
                for position, attachment_id in enumerate(body.attachment_ids):
                    conn.execute(
                        """UPDATE outline_media_attachments SET position=?
                           WHERE project_id=? AND lot_id=? AND attachment_id=? AND revision=?""",
                        (position, scope.project_id, scope.lot_id, attachment_id,
                         int(by_id[attachment_id]["revision"])),
                    )
                repo.append_audit(
                    scope=scope, event_type="media_attachment_reordered",
                    target_type="outline_section", target_id=body.section_id,
                    operator=actor.operator, operation_key=body.operation_key,
                    details={"attachment_ids": body.attachment_ids},
                )
            return {"section_id": body.section_id, "attachment_ids": body.attachment_ids}
        finally:
            conn.close()

    def read_media_attachment_content(
        self, scope: Scope, attachment_id: str, actor: ActorContext,
    ) -> bytes:
        _, conn, _ = load_repo(self.projects_root, scope, actor)
        try:
            rows = [row for row in latest_media_attachments(conn, scope)
                    if str(row["attachment_id"]) == attachment_id]
            if not rows or rows[0]["state"] == "rejected":
                raise NotFoundError("媒体挂载不存在", field="attachment_id")
            paths = ProjectPaths.for_project(self.projects_root, scope.project_id)
            return load_media_attachment_bytes(conn, paths, scope, rows[0])
        finally:
            conn.close()
