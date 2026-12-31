"""Workbench document export methods."""

from __future__ import annotations

import re
from typing import Any
from core.errors import NotFoundError
from core.security.desensitize import verify_office_artifact_clean
from core.models import ActorContext, Scope
from core.services.workbench.repository import digest, json_load
from core.services.workbench.service_parts.export_content import _attachment_bindings, _export_sanitize_ctx, _formal_export_blocks, _sanitize_nested, _sanitize_text_value


class DocumentExportMixin:
    _check_template_revision: Any
    _template_bytes: Any
    artifacts: Any
    assembly: Any
    core: Any
    repo: Any

    def _red_placeholders_check(
        self,
        scope: Scope,
        actor: ActorContext,
        editor: dict[str, Any],
        body: Any,
        *,
        target_type: str,
        target_id: str,
        request: dict[str, Any],
    ) -> list[dict[str, Any]]:
        from core.errors import InvalidStateError

        inline = [item for item in (editor.get("inline_placeholders") or []) if isinstance(item, dict)]
        open_entries = [item for item in inline if str(item.get("status") or "open") == "open"]
        residual = []
        open_texts = {str(item.get("placeholder_text") or "") for item in open_entries}
        for block in editor.get("blocks") or []:
            if not isinstance(block, dict):
                continue
            text = str(block.get("text") or "")
            for match in re.finditer(r"【待填[^】]*】", text):
                if match.group(0) not in open_texts:
                    residual.append({"block_id": str(block.get("block_id") or ""), "placeholder_text": match.group(0)})
        open_count = len(open_entries) + len(residual)
        if str(getattr(body, "profile", "working")) != "formal" or open_count <= 0:
            return open_entries
        if not bool(getattr(body, "allow_red_placeholders", False)):
            samples = [
                {
                    "block_id": str(item.get("block_id") or ""),
                    "placeholder_text": str(item.get("placeholder_text") or ""),
                }
                for item in open_entries[:5]
            ] + residual[:5]
            raise InvalidStateError(
                "正式导出仍存在未关闭的红字占位，请先完成拍板回填或显式允许保留红字占位",
                code="FORMAL_EXPORT_RED_PLACEHOLDERS_REMAINING",
                details={"open_count": open_count, "samples": samples[:20]},
            )
        digest_value = digest(request)
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            self.repo.audit_append(
                conn,
                scope,
                actor,
                challenge_id="RED-" + digest_value[:48].upper(),
                action="replace_existing_version",
                target_type=target_type,
                target_id=target_id,
                target_revision=max(1, int(editor.get("revision") or 1)),
                risk_summary="正式导出显式保留未关闭红字占位",
                statement_text="本人确认正式导出保留待填红字占位",
                request_digest=digest_value,
                note=f"open_count={open_count}",
            )
        return open_entries

    def export_module(self, scope: Scope, actor: ActorContext, module_id: str, body) -> dict[str, Any]:
        from core.services.workbench import service

        request = body.model_dump(mode="json")
        editor = self.assembly.get_editor(scope, actor, "module", module_id, body.expected_document_revision, full=True)
        if body.profile == "formal" and editor.get("risk_json"):
            from core.errors import FormalContentUnverifiedError

            raise FormalContentUnverifiedError(
                "正式导出仍存在未清风险项",
                details={
                    "reason_code": "FORMAL_RISK_REMAINS",
                    "finding_ids": [str(item.get("rule_code") or "RISK") for item in editor["risk_json"][:200]],
                },
            )
        self._red_placeholders_check(
            scope, actor, editor, body, target_type="module", target_id=module_id, request=request
        )
        self._check_template_revision(scope, actor, getattr(body, "template_revision", None))
        module_title = "章节"
        with self.repo.open(scope, actor) as (paths, conn, _repo):
            previous = self.repo.idempotent(
                conn, scope, actor, "editor.module_export", body.operation_key, request, strict=False
            )
            if previous:
                return previous
            module = conn.execute(
                "SELECT m.current_revision,r.title,r.outline_meta_json FROM document_modules m JOIN document_module_revisions r "
                "ON r.project_id=m.project_id AND r.lot_id=m.lot_id AND r.module_id=m.module_id "
                "AND r.revision=m.current_revision WHERE m.project_id=? AND m.lot_id=? AND m.module_id=?",
                (scope.project_id, scope.lot_id, module_id),
            ).fetchone()
            if module is None:
                raise NotFoundError("章节不存在", field="module_id")
            if int(module["current_revision"]) != body.expected_revision:
                from core.services.workbench.repository import StaleRevisionError

                raise StaleRevisionError(
                    "章节已更新，请刷新后重试", details={"current_revision": int(module["current_revision"])}
                )
            module_title = str(module["title"])
            module_mode = str(json_load(module["outline_meta_json"], {}).get("writing_mode") or "clause_by_clause")
            export_blocks = (
                _formal_export_blocks(editor["blocks"], writing_mode=module_mode)
                if body.profile == "formal"
                else editor["blocks"]
            )
            _san_ctx_mod = _export_sanitize_ctx()
            _terms_mod: tuple[str, ...] = ()
            _scanner_mod: Any = None
            bindings_mod = _attachment_bindings(
                conn, scope, target_kind="module", target_id=module_id, revision=int(editor["revision"])
            )
            if _san_ctx_mod is not None:
                _terms_mod, _scanner_mod = _san_ctx_mod
                module_title = _sanitize_text_value(module_title, _terms_mod)
                export_blocks = _sanitize_nested(list(export_blocks), _terms_mod)
                bindings_mod = _sanitize_nested(bindings_mod, _terms_mod)
            export_data = service.build_docx(
                module_title,
                export_blocks,
                kind="module",
                template_bytes=self._template_bytes(scope, actor, body),
                image_loader=lambda artifact_id: self.core.artifacts.read_artifact(scope, artifact_id, actor),
                attachment_bindings=bindings_mod,
                inline_placeholders=editor.get("inline_placeholders") or [],
            )
            module_filename = (
                _sanitize_text_value(f"{module_title}.docx", _terms_mod)
                if _san_ctx_mod is not None
                else f"{module_title}.docx"
            )
            if _san_ctx_mod is not None:
                verify_office_artifact_clean(export_data, suffix=".docx", scanner=_scanner_mod, label=module_filename)
            reference_data = None
            if body.profile == "formal":
                reference_data = service._build_reference_docx(
                    conn, scope, module_id=module_id, sanitize_terms=_terms_mod if _san_ctx_mod is not None else None
                )
                if _san_ctx_mod is not None:
                    verify_office_artifact_clean(
                        reference_data, suffix=".docx", scanner=_scanner_mod, label="参考资料对应说明.docx"
                    )
            artifact = self.artifacts.persist(scope, actor, paths, conn, export_data, name=module_filename)
            result = {"artifact_id": artifact["artifact_id"]}
            if body.profile == "formal":
                reference = self.artifacts.persist_bytes(
                    scope,
                    actor,
                    paths,
                    conn,
                    reference_data,
                    name="参考资料对应说明.docx",
                    extension="docx",
                    media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                )
                result["reference_artifact_id"] = reference["artifact_id"]
                preview = self.artifacts.create_preview(
                    scope,
                    actor,
                    paths,
                    conn,
                    source_artifact_id=artifact["artifact_id"],
                    docx=export_data,
                    name=module_filename,
                    source_revision=int(module["current_revision"]),
                )
                if preview:
                    result["preview_id"] = preview["preview_id"]
            receipt = self.repo.create_task(
                conn,
                scope,
                actor,
                kind="chapter_export",
                zone_id=f"editor:module:{module_id}",
                operation_key=body.operation_key,
                result=result,
            )
            self.repo.remember(
                conn, scope, actor, "editor.module_export", body.operation_key, request, receipt, receipt["task_id"]
            )
            return receipt

    def export_assembly(self, scope: Scope, actor: ActorContext, assembly_id: str, body) -> dict[str, Any]:
        from core.services.workbench import service

        request = body.model_dump(mode="json")
        version = self.assembly.get_assembly(scope, actor, assembly_id, body.revision)
        if int(version["ref"]["revision"]) != body.expected_revision:
            from core.services.workbench.repository import StaleRevisionError

            raise StaleRevisionError(
                "合稿版本已更新，请刷新后重试", details={"current_revision": int(version["ref"]["revision"])}
            )
        if body.revision is not None and int(version["ref"]["revision"]) != body.revision:
            from core.services.workbench.repository import StaleRevisionError

            raise StaleRevisionError(
                "合稿版本已更新，请刷新后重试", details={"current_revision": int(version["ref"]["revision"])}
            )
        if body.profile == "formal" and version["placeholders"]:
            from core.errors import FormalContentUnverifiedError

            raise FormalContentUnverifiedError(
                "正式版仍有未完成的合稿章节",
                details={"finding_ids": [item["module_id"] for item in version["placeholders"][:200]]},
            )
        editor = self.assembly.get_editor(
            scope, actor, "assembly", assembly_id, body.expected_document_revision, full=True
        )
        if body.profile == "formal" and editor.get("risk_json"):
            from core.errors import FormalContentUnverifiedError

            raise FormalContentUnverifiedError(
                "正式导出仍存在未清风险项",
                details={
                    "reason_code": "FORMAL_RISK_REMAINS",
                    "finding_ids": [str(item.get("rule_code") or "RISK") for item in editor["risk_json"][:200]],
                },
            )
        self._red_placeholders_check(
            scope, actor, editor, body, target_type="assembly", target_id=assembly_id, request=request
        )
        self._check_template_revision(scope, actor, getattr(body, "template_revision", None))
        with self.repo.open(scope, actor) as (paths, conn, _repo):
            previous = self.repo.idempotent(
                conn, scope, actor, "editor.assembly_export", body.operation_key, request, strict=False
            )
            if previous:
                return previous
            title = f"技术标 V{version['ref']['version_no']}" + ("（工作版）" if body.profile == "working" else "")
            export_blocks = (
                _formal_export_blocks(editor["blocks"], writing_mode="clause_by_clause", check_style=False)
                if body.profile == "formal"
                else editor["blocks"]
            )
            export_placeholders = [] if body.profile == "formal" else list(version["placeholders"])
            _san_ctx_ass = _export_sanitize_ctx()
            _terms_ass: tuple[str, ...] = ()
            _scanner_ass: Any = None
            bindings_ass = _attachment_bindings(
                conn, scope, target_kind="assembly", target_id=assembly_id, revision=int(editor["revision"])
            )
            if _san_ctx_ass is not None:
                _terms_ass, _scanner_ass = _san_ctx_ass
                title = _sanitize_text_value(title, _terms_ass)
                export_blocks = _sanitize_nested(list(export_blocks), _terms_ass)
                export_placeholders = _sanitize_nested(export_placeholders, _terms_ass)
                bindings_ass = _sanitize_nested(bindings_ass, _terms_ass)
            export_data = service.build_docx(
                title,
                export_blocks,
                placeholders=export_placeholders,
                kind="assembly",
                template_bytes=self._template_bytes(scope, actor, body),
                image_loader=lambda artifact_id: self.core.artifacts.read_artifact(scope, artifact_id, actor),
                attachment_bindings=bindings_ass,
                inline_placeholders=editor.get("inline_placeholders") or [],
            )
            assembly_filename = f"V{version['ref']['version_no']}.docx"
            if _san_ctx_ass is not None:
                assembly_filename = _sanitize_text_value(assembly_filename, _terms_ass)
                verify_office_artifact_clean(export_data, suffix=".docx", scanner=_scanner_ass, label=assembly_filename)
            reference_data = None
            if body.profile == "formal":
                reference_data = service._build_reference_docx(
                    conn,
                    scope,
                    assembly_id=assembly_id,
                    sanitize_terms=_terms_ass if _san_ctx_ass is not None else None,
                )
                if _san_ctx_ass is not None:
                    verify_office_artifact_clean(
                        reference_data, suffix=".docx", scanner=_scanner_ass, label="参考资料对应说明.docx"
                    )
            artifact = self.artifacts.persist(scope, actor, paths, conn, export_data, name=assembly_filename)
            result = {"artifact_id": artifact["artifact_id"], "revision": version["ref"]["revision"]}
            if body.profile == "formal":
                reference = self.artifacts.persist_bytes(
                    scope,
                    actor,
                    paths,
                    conn,
                    reference_data,
                    name="参考资料对应说明.docx",
                    extension="docx",
                    media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                )
                result["reference_artifact_id"] = reference["artifact_id"]
                preview = self.artifacts.create_preview(
                    scope,
                    actor,
                    paths,
                    conn,
                    source_artifact_id=artifact["artifact_id"],
                    docx=export_data,
                    name=assembly_filename,
                    source_revision=int(version["ref"]["revision"]),
                )
                if preview:
                    result["preview_id"] = preview["preview_id"]
            receipt = self.repo.create_task(
                conn,
                scope,
                actor,
                kind="assembly_export",
                zone_id="editor:assembly",
                operation_key=body.operation_key,
                subject=("assembly", assembly_id),
                result=result,
            )
            self.repo.remember(
                conn, scope, actor, "editor.assembly_export", body.operation_key, request, receipt, receipt["task_id"]
            )
            return receipt
