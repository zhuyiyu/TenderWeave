"""V1.6 B-05 canonical endpoints: asset pool, rubric drawer, page thumb, harvest."""

from __future__ import annotations

from contextlib import closing
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict

from core.errors import InvalidInputError, NotFoundError
from core.models import ActorContext
from interfaces.api.dependencies import _require_auth, _scope


class AuditReuseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    from_bid_file: str | None = None
    bid_deadline: str | None = None
    vendor_id: str | None = None
    bidder_name: str | None = None


class AssetBindBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asset_id: str | None = None
    product_group: str = ""
    vendor_id: str | None = None
    vendor_name: str = ""
    product_model: str = ""
    bid_deadline: str | None = None
    notes: str = ""
    target_asset_id: str | None = None


class HarvestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    final_bid: str | None = None
    final_deviation: str | None = None
    operation_key: str | None = None


def _org(actor: ActorContext) -> str:
    return str(getattr(actor, "org_id", "default") or "default")


def _verify_summary(label: str, result: dict[str, Any]) -> dict[str, Any]:
    anomalies = result.get("anomalies") or []
    if anomalies:
        summary = f"{label}完成：发现 {len(anomalies)} 项问题"
    else:
        summary = f"{label}完成：未发现阻断问题"
    return {**result, "summary_zh": summary}


def _reject_local_path_query(request: Request) -> None:
    forbidden = {"file_path", "pack_file", "tracker_file"}
    if any(key.casefold() in forbidden for key in request.query_params):
        raise InvalidInputError("裁判接口不接受本地路径参数", field="scope")


def register(router: APIRouter, service: Any) -> None:
    wb = service.workbench

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/tender/verify")
    def verify_tender(
        project_id: str, lot_id: str, request: Request, actor: ActorContext = Depends(_require_auth)
    ) -> dict[str, Any]:
        _reject_local_path_query(request)
        scope = _scope(project_id, lot_id)
        service.access.authorize(actor, scope, "lot.read")
        return _verify_summary("招标拆标裁判", wb.verify_tender(scope, actor))

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/deviation/verify")
    def verify_deviation(
        project_id: str,
        lot_id: str,
        request: Request,
        domain: Literal["all", "technical", "commercial"] = Query(default="all"),
        actor: ActorContext = Depends(_require_auth),
    ) -> dict[str, Any]:
        _reject_local_path_query(request)
        scope = _scope(project_id, lot_id)
        service.access.authorize(actor, scope, "lot.read")
        return _verify_summary("偏离表裁判", wb.verify_deviation(scope, actor, domain=domain))

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/vendors/verify")
    def verify_vendors(
        project_id: str,
        lot_id: str,
        request: Request,
        vendor_id: str | None = Query(default=None),
        actor: ActorContext = Depends(_require_auth),
    ) -> dict[str, Any]:
        _reject_local_path_query(request)
        scope = _scope(project_id, lot_id)
        service.access.authorize(actor, scope, "lot.read")
        return _verify_summary("原厂备料裁判", wb.verify_vendors(scope, actor, vendor_id=vendor_id))

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/draft/verify")
    def verify_draft(
        project_id: str,
        lot_id: str,
        request: Request,
        module_id: str | None = Query(default=None),
        profile: Literal["working", "formal"] = Query(default="working"),
        actor: ActorContext = Depends(_require_auth),
    ) -> dict[str, Any]:
        _reject_local_path_query(request)
        scope = _scope(project_id, lot_id)
        service.access.authorize(actor, scope, "lot.read")
        return _verify_summary("正文裁判", wb.verify_draft(scope, actor, module_id=module_id, profile=profile))

    @router.get("/api/v1/assets")
    def list_asset_pool(
        limit: int = Query(default=200, ge=1),
        vendor: str | None = Query(default=None),
        model: str | None = Query(default=None),
        asset_type: str | None = Query(default=None),
        trace_status: str | None = Query(default=None),
        actor: ActorContext = Depends(_require_auth),
    ) -> dict[str, Any]:
        capped = max(1, min(int(limit or 200), 200))
        items = wb.assets.list(
            org_id=_org(actor),
            limit=capped,
            vendor=vendor,
            model=model,
            asset_type=asset_type,
            trace_status=trace_status,
        )
        return {"items": items, "total": len(items), "limit": capped, "org_id": _org(actor)}

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/assets/audit-reuse")
    def audit_asset_reuse(
        project_id: str,
        lot_id: str,
        body: AuditReuseBody | None = None,
        actor: ActorContext = Depends(_require_auth),
    ) -> dict[str, Any]:
        payload = body.model_dump(exclude_none=True) if body is not None else {}
        return wb.assets.audit_reuse(_scope(project_id, lot_id), actor, org_id=_org(actor), **payload)

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/assets/{asset_id}/bind")
    def bind_asset(
        project_id: str,
        lot_id: str,
        asset_id: str,
        body: AssetBindBody | None = None,
        actor: ActorContext = Depends(_require_auth),
    ) -> dict[str, Any]:
        org = _org(actor)
        asset = wb.assets.get(asset_id, org_id=org)
        if asset is None:
            raise NotFoundError("公共资产不存在或不属于当前组织", field="asset_id")
        payload = body.model_dump(exclude_none=True) if body is not None else {}
        payload.pop("asset_id", None)
        return wb.assets.bind(_scope(project_id, lot_id), actor, asset_id=asset_id, **payload)

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/document/rubric")
    def document_rubric(
        project_id: str,
        lot_id: str,
        module_id: str = Query(..., min_length=1),
        actor: ActorContext = Depends(_require_auth),
    ) -> dict[str, Any]:
        return wb.get_document_rubric(_scope(project_id, lot_id), actor, module_id)

    @router.get("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/check/pages/{page}/thumb")
    def check_page_thumb(
        project_id: str,
        lot_id: str,
        page: int,
        source_doc_id: str | None = Query(default=None),
        actor: ActorContext = Depends(_require_auth),
    ) -> Response:
        scope = _scope(project_id, lot_id)
        with wb.repo.open(scope, actor) as (_paths, conn, _repo):
            if source_doc_id:
                row = conn.execute(
                    "SELECT preview_id,pdf_artifact_id,artifact_id FROM document_previews "
                    "WHERE project_id=? AND lot_id=? AND source_doc_id=? "
                    "ORDER BY created_at DESC, preview_id DESC LIMIT 1",
                    (scope.project_id, scope.lot_id, source_doc_id),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT preview_id,pdf_artifact_id,artifact_id FROM document_previews "
                    "WHERE project_id=? AND lot_id=? ORDER BY created_at DESC, preview_id DESC LIMIT 1",
                    (scope.project_id, scope.lot_id),
                ).fetchone()
        if row is None:
            raise NotFoundError("暂无体外体检文档预览", field="source_doc_id")
        artifact_id = row["pdf_artifact_id"] or row["artifact_id"]
        if not artifact_id:
            raise NotFoundError("体检文档预览缺少 PDF 产物", field="source_doc_id")
        if page < 1:
            raise InvalidInputError("页码必须大于等于 1", field="page")
        pdf = service.read_artifact(scope, str(artifact_id), actor)
        from core.security.media_sandbox import PdfRasterError, iter_pdf_pages

        try:
            with closing(iter_pdf_pages(pdf, str(page), dpi=120, max_pages=1)) as pages:
                item = next(pages, None)
        except PdfRasterError as exc:
            raise InvalidInputError("无法渲染该页缩略图", code=exc.code, field="page") from None
        if item is None:
            raise NotFoundError("目标页码不存在", field="page")
        return Response(
            content=bytes(item["content"]),
            media_type="image/png",
            headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=300"},
        )

    @router.post("/api/v1/projects/{project_id}/lots/{lot_id}/workbench/harvest")
    def harvest_project(
        project_id: str,
        lot_id: str,
        body: HarvestBody | None = None,
        actor: ActorContext = Depends(_require_auth),
    ) -> dict[str, Any]:
        payload = body.model_dump(exclude_none=True) if body is not None else {}
        return wb.harvest.create_plan(_scope(project_id, lot_id), actor, **payload)
