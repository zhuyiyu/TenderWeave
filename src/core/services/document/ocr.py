"""OCR extraction, lease checks and human review."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from pydantic import Field

from core.errors import (
    DomainError,
    InvalidInputError,
    ScopeDeniedError,
)
from core.models import ActorContext, Scope
from core.contracts.lot_documents import OcrUnitConfirmBody, OcrExtractBody
from core.security import media_sandbox
from core.security.auth_policy import require_confirmation
from core.security.error_projection import project_error
from core.services.common import load_repo
from core.services.context_assembly import rebuild_scoped_index
from core.services.document.outline_state import read_registered_source_bytes
from core.storage.db import transaction, utc_now
from core.storage.ocr_revisions import OcrRevisions
from core.storage.worldirs import write_work_nested_bytes_atomic
from core.services.materials.state import RULES_VERSION, _new_id
from core.services.document.media import _media_error


class OcrConfirmBody(OcrUnitConfirmBody):
    expected_revision: int | None = Field(default=None, ge=1)


def _ocr_error(code: str, status: int, details: dict | None = None) -> DomainError:
    public = project_error(code=code, details=details)
    error = DomainError(public["message"], code=public["code"], details=public.get("details"),
                        retryable=public["retryable"])
    error.http_status = status
    return error


class DocumentOcr:
    def _authorize_ocr(self, scope: Scope, actor: ActorContext, *, external: bool = False) -> None:
        if self.access is None:
            return
        try:
            self.access.authorize(actor, scope, "lot.mutate")
            if external:
                self.access.authorize(actor, scope, "ocr.external_send")
        except ScopeDeniedError:
            raise ScopeDeniedError("OCR 所需的标包权限已缺失或撤回", field="scope") from None

    def require_ocr_available(self) -> str | None:
        """Check workspace configuration before opening any project OCR state."""
        from core.storage.settings import SettingsError

        read_mode = getattr(self.settings, "ocr_mode", None)
        if read_mode is None:
            return None
        try:
            mode = read_mode()
        except SettingsError as exc:
            raise _ocr_error(exc.code, exc.status, exc.details) from None
        if mode == "disabled":
            raise _ocr_error("OCR_DISABLED", 422)
        return mode

    def extract_ocr_pages(
        self, scope: Scope, body: OcrExtractBody, actor: ActorContext, *,
        deadline: float | None = None, assert_lease: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        from core.services.ocr_adapter import OcrError, OcrPlan, OcrVisionAdapter, legacy_ocr_plan
        from core.storage.settings import SettingsError

        resolve_plan = self.settings.ocr_plan if self.settings is not None else legacy_ocr_plan
        try:
            mode = self.require_ocr_available()
            initial = resolve_plan() if mode is None else None
            if initial is not None:
                mode = initial.mode
            if mode == "disabled":
                raise SettingsError("OCR_DISABLED", 422)
            external = mode == "vision_model"
            self._authorize_ocr(scope, actor, external=external)
            if assert_lease is not None:
                assert_lease()
            job_plan = resolve_plan() if initial is None else initial
            if job_plan.mode == "disabled":
                raise SettingsError("OCR_DISABLED", 422)
            if job_plan.mode != mode:
                raise SettingsError("SETTINGS_REVISION_CONFLICT", 409)
            if external and not job_plan.authorized:
                raise SettingsError("SETTINGS_OCR_CONSENT_REQUIRED", 422)

            def current_page_plan() -> OcrPlan:
                if assert_lease is not None:
                    assert_lease()
                self._authorize_ocr(scope, actor, external=external)
                current = resolve_plan()
                if current.signature != job_plan.signature:
                    raise SettingsError("SETTINGS_REVISION_CONFLICT", 409)
                if external and not current.authorized:
                    raise SettingsError("SETTINGS_OCR_CONSENT_REQUIRED", 422)
                return current

            paths, conn, _ = load_repo(self.projects_root, scope, actor)
            try:
                data = read_registered_source_bytes(conn, paths, scope, body.source_doc_id)
            finally:
                conn.close()
            if not data.startswith(b"%PDF-"):
                raise InvalidInputError("OCR 提取仅支持 PDF", field="source_doc_id")
            dpi = body.dpi if "dpi" in body.model_fields_set else job_plan.dpi
            created = []
            for item in media_sandbox.iter_pdf_pages(data, body.page_range, dpi=dpi,
                                                     max_pages=job_plan.max_pages, deadline=deadline):
                page_plan = current_page_plan()
                policy = self.settings.policy if self.settings is not None else None
                adapter = OcrVisionAdapter(plan=page_plan, policy=policy)
                page_no = int(item["physical_page_no"])
                image = bytes(item["content"])
                result = adapter.extract_page(
                    image, doc_id=body.source_doc_id, physical_page_no=page_no,
                    before_send=current_page_plan, deadline=deadline,
                )
                if assert_lease is not None:
                    assert_lease()
                ocr_unit_id = _new_id("OCR")
                audit_id = _new_id("AUD")
                _, conn, repo = load_repo(self.projects_root, scope, actor)
                try:
                    with transaction(conn):
                        OcrRevisions(conn, scope).insert_extraction(
                            ocr_unit_id, body.source_doc_id, page_no,
                            page_plan.model_id or result.meta.ocr_provider, result.text, audit_id, utc_now(),
                        )
                        repo.append_audit(
                            scope=scope, event_type="ocr_page_extracted", target_type="ocr_unit",
                            target_id=ocr_unit_id, operator=actor.operator,
                            operation_key=f"{body.operation_key}:{page_no}",
                            details={"source_doc_id": body.source_doc_id, "page_no": page_no,
                                     "provider": result.meta.ocr_provider, "audit_id": audit_id,
                                     "config_revision": result.config_revision, "dpi": dpi,
                                     "protocol": page_plan.protocol, "provider_id": page_plan.provider_id},
                        )
                        write_work_nested_bytes_atomic(
                            paths, scope.lot_id,
                            ["rendered", body.source_doc_id, f"page-{page_no}-dpi{dpi}.png"], image,
                        )
                finally:
                    conn.close()
                created.append({"ocr_unit_id": ocr_unit_id, "physical_page_no": page_no,
                                "review_state": "pending", "ocr_unverified": True})
            return {"source_doc_id": body.source_doc_id,
                    "provider": "vision_model" if external else "docling_http",
                    "units": created, "count": len(created),
                    "receipt": {"rules_version": RULES_VERSION, "operation_key": body.operation_key}}
        except media_sandbox.PdfRasterError as exc:
            raise _media_error(exc, "page_range") from None
        except (OcrError, SettingsError) as exc:
            raise _ocr_error(exc.code, exc.status, exc.details) from None

    def list_ocr_units(self, scope: Scope, actor: ActorContext) -> list[dict[str, Any]]:
        _, conn, _ = load_repo(self.projects_root, scope, actor)
        try:
            return OcrRevisions(conn, scope).list_current()
        finally:
            conn.close()

    def confirm_ocr_unit(
        self, scope: Scope, ocr_unit_id: str, body: OcrUnitConfirmBody, actor: ActorContext,
    ) -> dict[str, Any]:
        require_confirmation(actor, scope, "ocr.confirm", self.access)
        paths, conn, repo = load_repo(self.projects_root, scope, actor)
        try:
            revisions = OcrRevisions(conn, scope)
            expected = getattr(body, "expected_revision", None)
            with transaction(conn):
                current = revisions.current_for_review(
                    ocr_unit_id, expected, lambda: require_confirmation(actor, scope, "ocr.confirm", self.access),
                )
                if current["ocr_unverified"] and body.review_state == "human_confirmed_ocr" and not body.reviewed_text.strip():
                    raise InvalidInputError("人工确认 OCR 必须提供 reviewed_text", field="reviewed_text")
                approver = actor.approver_id()
                audit_id = _new_id("AUD")
                revision = revisions.compare_and_swap(
                    ocr_unit_id, current, review_state=body.review_state, reviewed_text=body.reviewed_text,
                    reviewer=approver, reason=body.reason, audit_id=audit_id, now=utc_now(),
                )
                repo.append_audit(
                    scope=scope, event_type="ocr_unit_reviewed", target_type="ocr_unit",
                    target_id=ocr_unit_id, operator=actor.operator, operation_key=body.operation_key,
                    details={"state": body.review_state, "audit_id": audit_id, "reviewed_by": approver},
                )
            if body.review_state == "human_confirmed_ocr":
                rebuild_scoped_index(
                    conn,
                    paths,
                    scope,
                    settings=getattr(self, "settings", None),
                    operation_id=body.operation_key,
                )
            return {"ocr_unit_id": ocr_unit_id, "revision": revision,
                    "review_state": body.review_state, "reviewed_by": approver, "audit_id": audit_id}
        finally:
            conn.close()
