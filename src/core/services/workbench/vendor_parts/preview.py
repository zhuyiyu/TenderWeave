"""Vendor file recognition, preview rendering and intake version checks."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from core.errors import InvalidInputError
from core.models import ActorContext, Scope
from core.services.core import CoreService
from core.services.workbench.artifacts import V11Artifacts
from core.services.workbench.repository import StaleRevisionError, WorkbenchRepository


class VendorPreviewMixin:
    artifacts: V11Artifacts
    core: CoreService
    repo: WorkbenchRepository

    def _render_preview(self, filename: str, data: bytes) -> dict[str, Any] | None:
        """Render outside any SQLite write transaction."""
        import io as _io

        suffix = Path(filename).suffix.lower()
        try:
            image_bytes = None
            if suffix == ".pdf":
                from core.services.parsing.pdf_utils import PdfReader

                pages = max(1, len(PdfReader(_io.BytesIO(data)).pages))
                pdf = data
            elif suffix in {".docx", ".docm"}:
                from core.services.lo_worker import render_docx_to_pdf

                pdf = render_docx_to_pdf(data)
                from core.services.parsing.pdf_utils import PdfReader

                pages = max(1, len(PdfReader(_io.BytesIO(pdf)).pages))
            elif suffix == ".doc":
                from core.services.lo_worker import convert_doc_to_docx, render_docx_to_pdf

                docx = convert_doc_to_docx(data)
                pdf = render_docx_to_pdf(docx)
                from core.services.parsing.pdf_utils import PdfReader

                pages = max(1, len(PdfReader(_io.BytesIO(pdf)).pages))
            elif suffix in {".png", ".jpg", ".jpeg"}:
                from core.security.media_sandbox import normalize_image

                normalized = bytes(normalize_image(data))
                from PIL import Image

                image = Image.open(_io.BytesIO(normalized)).convert("RGB")
                pdf_buffer = _io.BytesIO()
                image.save(pdf_buffer, "PDF", resolution=300.0)
                pdf = pdf_buffer.getvalue()
                pages = 1
                image_bytes = normalized
            else:
                return None
            return {"pdf": pdf, "pages": pages, "image": image_bytes}
        except Exception:
            return None

    def _persist_preview(
        self,
        paths,
        conn,
        scope: Scope,
        actor: ActorContext,
        *,
        source_doc_id: str,
        source_version: int,
        original_sha: str,
        filename: str,
        rendered: dict[str, Any],
    ) -> str | None:
        try:
            image_artifact_id = None
            if rendered.get("image"):
                image_artifact = self.artifacts.persist_bytes(
                    scope,
                    actor,
                    paths,
                    conn,
                    rendered["image"],
                    name=f"{Path(filename).stem}.png",
                    extension="png",
                    media_type="image/png",
                )
                image_artifact_id = image_artifact["artifact_id"]
            preview = self.artifacts.persist_preview(
                scope,
                actor,
                paths,
                conn,
                source_artifact_id=None,
                pdf=rendered["pdf"],
                page_count=int(rendered["pages"]),
                name=f"{Path(filename).stem}.pdf",
                source_revision=source_version,
                image_artifact_id=image_artifact_id,
                source_doc_id=source_doc_id,
                source_version=source_version,
                original_sha256=original_sha,
            )
            return preview["preview_id"]
        except Exception:
            return None

    @staticmethod
    def _detect_kind(filename: str, text: str) -> str:
        sample = f"{filename} {text}".casefold()
        for tokens, kind in (
            (("检测报告", "test report", "cnas", "cma"), "test_report"),
            (("授权", "authorization"), "manufacturer_auth"),
            (("参数", "白皮书", "规格"), "parameter_table"),
            (("承诺", "售后"), "vendor_service_commitment"),
            (("偏离", "deviation"), "deviation_table"),
            (("配置", "bom"), "bom_config"),
            (("证书", "认证", "入网"), "qualification_cert"),
            (("彩页", "brochure", "官网截图"), "brochure"),
        ):
            if any(token in sample for token in tokens):
                return kind
        return "other"

    def _check_vendor_intake_revision(self, conn, scope: Scope, vendor_id: str, expected: int) -> None:
        state = self.repo.state(conn, scope)
        current = int(state["intake_revision"])
        if expected == current:
            return
        vendor_has_batch = conn.execute(
            "SELECT 1 FROM vendor_batches_v11 WHERE project_id=? AND lot_id=? AND vendor_id=? LIMIT 1",
            (scope.project_id, scope.lot_id, vendor_id),
        ).fetchone()
        # A different vendor's concurrent upload may advance the lot-wide
        # intake counter.  Accept an older expected value only for a vendor
        # that has not uploaded a batch yet; same-vendor replays stay CAS.
        if expected <= current and vendor_has_batch is None:
            return
        raise StaleRevisionError("回稿版本已更新，请刷新后重试", details={"current_revision": current})

    def _prepare_vendor_file(self, filename: str, data: bytes, limits: dict[str, Any]) -> dict[str, Any]:
        parsed = self.core.parser.parse(
            filename,
            data,
            isolate=True,
            sanitize_active_content=True,
            max_bytes=limits["large_upload_bytes"],
            max_expanded_bytes=limits["expanded_bytes"],
        )
        blocking = [issue for issue in parsed.issues if issue.blocking]
        if blocking:
            raise InvalidInputError(blocking[0].detail, field="files")
        text = "\n".join(unit.raw_text for unit in parsed.units)
        kind = self._detect_kind(filename, text)
        risks: list[dict[str, Any]] = []
        state_file, summary = "qualified", None
        if kind == "test_report" and ("缺" in text and "页" in text):
            risks = [{"code": "MISSING_TEST_PAGES", "summary": "检测报告缺少关键实测页"}]
            state_file, summary = "risk", "检测报告缺关键实测页，需要补齐后重新提交"
        elif kind == "manufacturer_auth" and "有效期" not in text:
            risks = [{"code": "AUTH_VALIDITY_MISSING", "summary": "未识别到授权有效期"}]
            state_file, summary = "risk", "授权函未识别到有效期，请补齐签章与有效期页"
        return {
            "filename": filename,
            "data": data,
            "parsed": parsed,
            "text": text,
            "kind": kind,
            "risks": risks,
            "state": state_file,
            "summary": summary,
        }
