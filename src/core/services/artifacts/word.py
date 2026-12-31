"""Export Word and source mapping from a completed workflow."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterable
from typing import Any

from core.errors import ChecksBlockedError, CrossReferenceBrokenError, InvalidStateError, NotFoundError
from core.models import ActorContext, Scope
from core.contracts.workflow import ArtifactView
from core.services.common import find_idempotent, load_repo, request_digest
from core.storage.business import dialect
from core.storage.db import transaction, utc_now
from core.services.document.outline_state import (
    current_outline_cards,
    lot_state,
    loads,
    parse_outline_refs,
    section_numbers,
)
from core.services.artifacts.readback import _readback_docx
from core.services.artifacts.gates import (
    _check_open_document_marks,
    _export_approval_snapshot,
    _require_assembly_review_gate,
    _current_export_deviations,
    _export_input_versions,
)
from core.services.artifacts.layout import _strip_internal, _decorate_table


class WordExports:
    def export_docx(
        self,
        scope: Scope,
        run_id: str,
        operation_key: str,
        actor: ActorContext,
        *,
        title: str = "投标应答文件（审核导出）",
        export_mode: str = "formal",
        confirm_open_marks: bool = False,
        expected_marks_revision: int | None = None,
        export_profile_id: str | None = None,
        confirmed_owner_ids: Iterable[str] | None = None,
        vendor_label: str | None = None,
        unlabelled_only: bool = False,
        salutation: str | None = None,
    ) -> ArtifactView:
        if export_mode not in {"formal", "review_draft"}:
            raise InvalidStateError("export_mode 必须是 formal 或 review_draft", field="export_mode")
        if export_profile_id not in {None, "bidding_response_docx", "vendor_materials_checklist_docx"}:
            raise InvalidStateError("不支持的 export_profile_id", field="export_profile_id")
        if export_profile_id == "vendor_materials_checklist_docx":
            return self._export_vendor_checklist(
                scope, run_id, operation_key, actor,
                title=title,
                confirmed_owner_ids=confirmed_owner_ids,
                vendor_label=vendor_label,
                unlabelled_only=unlabelled_only,
                salutation=salutation,
            )
        can_read_artifacts = self.access.allowed(actor, scope, "artifact.read")
        can_read_internal = self.access.allowed(actor, scope, "lot.mutate")
        paths, conn, repo = load_repo(self.projects_root, scope, actor)
        request = {
            "run_id": run_id,
            "operation_key": operation_key,
            "title": title,
            "export_mode": export_mode,
            "confirm_open_marks": confirm_open_marks is True,
            "export_profile_id": export_profile_id or "bidding_response_docx",
        }
        if export_mode == "review_draft" and confirm_open_marks is True and expected_marks_revision is not None:
            request["expected_marks_revision"] = expected_marks_revision
        digest = request_digest(request)
        mark_gate_options = {
            "export_mode": export_mode,
            "confirm_open_marks": confirm_open_marks is True,
            "expected_marks_revision": expected_marks_revision,
            "can_read_artifacts": can_read_artifacts,
            "can_read_internal": can_read_internal,
        }
        try:
            existing = find_idempotent(
                repo,
                scope,
                event_type="artifact_exported",
                operation_key=operation_key,
                actor=actor,
                digest=digest,
            )
            if existing is not None:
                details = json.loads(existing["details_json"])
                return self._get_artifact(conn, scope, details["artifact_id"])
            run = repo.get_run(scope, run_id)
            if run["status"] != "completed":
                raise InvalidStateError("仅 completed 运行可导出 Word", field="run_id")
            pack = self.packs.load(run["pack_id"])
            if pack.version != run["pack_version"]:
                raise InvalidStateError("运行 Pack 版本与当前安装版本不一致，不能导出", field="run_id")
            if export_mode == "formal":
                _require_assembly_review_gate(conn, scope)
            reviewed_marks = _check_open_document_marks(conn, scope, **mark_gate_options)
            marks_confirmation = None
            if reviewed_marks["open_high_risk"]:
                marks_confirmation = {
                    "confirmed_by": actor.operator,
                    "confirmed_at": utc_now(),
                    "marks_revision": reviewed_marks["marks_revision"],
                    "mark_ids": reviewed_marks["mark_ids"],
                    "marks_sha256": request_digest(reviewed_marks),
                }
            expected_stages = {int(stage.stage_num) for stage in pack.manifest.stages}
            approvals = _export_approval_snapshot(conn, scope, run, expected_stages)
            export_items = repo.current_items(scope, item_kind="draft") or repo.current_items(scope)
            if not export_items:
                raise NotFoundError("没有可导出的条目", field="run_id")
            from docx import Document

            placeholder_release_findings = pack.placeholder_release_rule()
            outline_revision = int(lot_state(conn, scope)["outline_revision"])
            outline_rows = current_outline_cards(conn, scope)
            findings = []
            if placeholder_release_findings is not None:
                for row in export_items:
                    body = json.loads(row["body_json"])
                    findings.extend(
                        placeholder_release_findings(
                            str(body.get("response_text", "")),
                            row["item_id"],
                            release_mode=export_mode,
                        )
                    )
            for outline_row in outline_rows:
                if placeholder_release_findings is not None:
                    findings.extend(
                        placeholder_release_findings(
                            str(outline_row["body_text"] or ""), outline_row["section_id"],
                            release_mode=export_mode,
                        )
                    )
            if any(finding.blocking for finding in findings):
                raise ChecksBlockedError(
                    "存在未补全占位项，正式导出被阻断；请改用 review_draft 生成审阅副本",
                    field="run_id",
                    details={
                        "findings": [finding.model_dump(mode="json") for finding in findings]
                    },
                )
            active_outline = [row for row in outline_rows if row["active"]]
            from core.services.document.media import latest_media_attachments

            media_by_section: dict[str, list] = {}
            for media_row in latest_media_attachments(conn, scope, states=("confirmed",)):
                media_by_section.setdefault(str(media_row["section_id"]), []).append(media_row)
            media_receipts: list[dict[str, Any]] = []
            numbers = section_numbers(outline_rows)
            active_ids = {row["section_id"] for row in active_outline}
            for row in active_outline:
                for ref in parse_outline_refs(row["body_text"] or ""):
                    if ref["target_section_id"] not in active_ids:
                        raise CrossReferenceBrokenError(
                            "存在失效跨章节引用，正式导出被阻断",
                            field="outline_revision",
                            details={"section_id": row["section_id"], "ref": ref},
                        )
            deviation_rows = _current_export_deviations(conn, scope)
            input_versions = _export_input_versions(export_items, outline_rows, deviation_rows)
            if export_mode == "formal" and deviation_rows:
                blockers = [
                    row for row in deviation_rows
                    if row["template_state"] != "confirmed"
                    or row["review_state"] not in {"reviewed", "disposed"}
                    or (
                        row["review_state"] == "reviewed"
                        and loads(row["grounding_json"], {}).get("grounding_status") != "grounded"
                    )
                ]
                if blockers:
                    raise ChecksBlockedError(
                        "偏离表存在未确认模板、未审阅或无依据行，正式导出被阻断",
                        field="deviation_rows",
                        details={
                            "rows": [
                                {
                                    "row_id": row["row_id"],
                                    "req_id": row["req_id"],
                                    "review_state": row["review_state"],
                                    "grounding": loads(row["grounding_json"], {}).get("grounding_status"),
                                }
                                for row in blockers[:100]
                            ]
                        },
                    )
            from core.services.docx_layout import (
                add_page_fields,
                add_toc_field,
                apply_a4,
                clean_document_runs,
                clean_styles,
                configure_heading_numbering,
            )

            document = Document()
            clean_styles(document)
            configure_heading_numbering(document)
            document.add_heading(title, level=0)
            add_toc_field(document)
            if export_mode == "review_draft":
                document.add_paragraph("【审阅副本，未正式放行；不得作为对外提交稿】")
            document.add_paragraph(f"项目：{scope.project_id} / 标包：{scope.lot_id}")
            document.add_paragraph(f"运行：{run_id}")
            bound_reqs: set[str] = set()
            if active_outline:
                for row in active_outline:
                    bound_reqs.update(str(item) for item in loads(row["ledger_bindings_json"], []))
                    if row["parent_section_id"]:
                        continue
                    self._add_outline_card(
                        document, row, outline_rows, numbers, export_mode,
                        media_by_section.get(row["section_id"], []), media_receipts,
                        conn, paths, scope,
                    )
                    for child in active_outline:
                        if child["parent_section_id"] == row["section_id"]:
                            self._add_outline_card(
                                document, child, outline_rows, numbers, export_mode,
                                media_by_section.get(child["section_id"], []), media_receipts,
                                conn, paths, scope,
                            )
            for row in export_items:
                body = json.loads(row["body_json"])
                req_id = str(body.get("req_id") or "")
                if active_outline and row["item_kind"] == "draft" and req_id in bound_reqs:
                    continue
                section = str(body.get("section_path") or row["item_id"])
                document.add_heading(section, level=1)
                if row["item_kind"] == "draft":
                    response_text = str(body.get("response_text", ""))
                    document.add_paragraph(
                        response_text if export_mode == "review_draft" else _strip_internal(response_text)
                    )
                else:
                    document.add_paragraph(
                        f"条目类型：{row['item_kind']}；状态：{row['status']}"
                    )
                    for key, value in body.items():
                        if value in (None, "", [], {}):
                            continue
                        document.add_paragraph(f"{key}：{value}")
                ext = json.loads(row["ext_json"])
                if ext.get("target_section_no"):
                    document.add_paragraph(f"正文章节号：{ext['target_section_no']}")
            if deviation_rows:
                document.add_heading("偏离表", level=1)
                by_template: dict[tuple[str, int], list] = {}
                for row in deviation_rows:
                    by_template.setdefault((row["template_id"], int(row["template_revision"])), []).append(row)
                for (template_id, template_revision), rows in by_template.items():
                    template = conn.execute(
                        """SELECT * FROM table_templates WHERE project_id=? AND lot_id=?
                           AND template_id=? AND revision=?""",
                        (scope.project_id, scope.lot_id, template_id, template_revision),
                    ).fetchone()
                    if template is None:
                        continue
                    structure = loads(template["structure_json"], {})
                    headers = [str(item) for item in structure.get("headers", [])]
                    if not headers:
                        continue
                    table = document.add_table(rows=1, cols=len(headers))
                    for index, header in enumerate(headers):
                        table.rows[0].cells[index].text = header
                    for row in rows:
                        values = loads(row["source_json"], {}).get("row_values", [])
                        cells = table.add_row().cells
                        for index in range(len(headers)):
                            value = str(values[index]) if index < len(values) else ""
                            if index in set(structure.get("editable_columns", [])):
                                response = loads(row["response_json"], {})
                                value = str(response.get("bidder_response_text", "")) or value
                            cells[index].text = value if export_mode == "review_draft" else _strip_internal(value)
                    _decorate_table(table)
            apply_a4(document)
            add_page_fields(document)
            clean_document_runs(document)
            from core.services.workbench.artifacts import serialize_generated_docx
            data = serialize_generated_docx(document)
            observations = _readback_docx(data, formal=export_mode == "formal")
            if marks_confirmation is not None:
                marks_confirmation["document_sha256"] = hashlib.sha256(data).hexdigest()
            mapping_data = self._build_source_mapping(
                scope=scope, run_id=run_id, export_items=export_items,
                outline_rows=outline_rows, deviation_rows=deviation_rows,
            )
            _readback_docx(mapping_data, formal=False)
            snapshot_validator = getattr(pack.runtime(), "validate_d18_snapshot", None)
            if callable(snapshot_validator):
                export_snapshot = {
                    "kind": "export",
                    "scope": {"project_id": scope.project_id, "lot_id": scope.lot_id},
                    "pack_id": pack.pack_id,
                    "pack_version": pack.version,
                    "outline_revision": outline_revision,
                    "release_mode": export_mode,
                    "rules": ["DET-008", "DET-014", "DET-015", "DET-016", "DET-017"],
                    "inputs": {
                        "export_profile_id": "bidding_response_docx",
                        "template_allows_grey_header": False,
                        **({"marks_confirmation": marks_confirmation} if marks_confirmation else {}),
                    },
                    "candidate": {},
                    "observations": {
                        **observations,
                        "media": media_receipts,
                        "image_widths_cm": [item["width_cm"] for item in media_receipts],
                    },
                }
                try:
                    findings = snapshot_validator(export_snapshot) or []
                except Exception as exc:
                    raise ChecksBlockedError(
                        "导出快照校验失败，已阻断登记",
                        details={"cause": type(exc).__name__},
                    ) from exc
                blocking = [
                    item for item in findings
                    if getattr(item, "blocking", False) or (isinstance(item, dict) and item.get("blocking"))
                ]
                if blocking:
                    raise ChecksBlockedError(
                        "导出快照校验存在阻断项，未登记 artifact",
                        details={
                            "findings": [
                                item.model_dump(mode="json") if hasattr(item, "model_dump") else item
                                for item in blocking
                            ]
                        },
                    )
            group_id = f"GRP-{uuid.uuid4().hex[:20]}"
            artifact_id = f"ART-{uuid.uuid4().hex[:20]}"
            mapping_id = f"ART-{uuid.uuid4().hex[:20]}"
            content_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            source_revision = max(int(row["revision"]) for row in export_items)
            artifacts_to_store = [
                (artifact_id, data, "document", f"artifacts/{artifact_id}.docx"),
                (mapping_id, mapping_data, "source_mapping", f"artifacts/{mapping_id}-mapping.docx"),
            ]
            with transaction(conn):
                dialect(conn).lock_export_marks(conn, scope)
                existing = find_idempotent(
                    repo, scope, event_type="artifact_exported", operation_key=operation_key,
                    actor=actor, digest=digest,
                )
                if existing is not None:
                    details = json.loads(existing["details_json"])
                    return self._get_artifact(conn, scope, details["artifact_id"])
                current_marks = _check_open_document_marks(conn, scope, **mark_gate_options)
                if (marks_confirmation is not None or current_marks["open_high_risk"]) and current_marks != reviewed_marks:
                    marks_revision = current_marks["marks_revision"]
                    raise ChecksBlockedError(
                        "标记或对应内容已变化，需重新确认", code="STALE_REVISION",
                        details={**current_marks, "current": marks_revision},
                    )
                current_run = repo.get_run(scope, run_id)
                current_approvals = _export_approval_snapshot(conn, scope, current_run, expected_stages)
                current_inputs = _export_input_versions(
                    repo.current_items(scope, item_kind="draft") or repo.current_items(scope),
                    current_outline_cards(conn, scope),
                    _current_export_deviations(conn, scope),
                )
                if (current_approvals != approvals or current_inputs != input_versions
                        or int(lot_state(conn, scope)["outline_revision"]) != outline_revision):
                    raise ChecksBlockedError(
                        "导出内容或审批版本已变化，请刷新后重试", code="STALE_REVISION",
                        details={**current_marks, "current": current_marks["marks_revision"]},
                    )
                storage_keys = {
                    item_id: self.payloads.prepare(paths, scope, item_id, key, payload)
                    for item_id, payload, _, key in artifacts_to_store
                }
                for stored_id, bytes_value, role, _ in artifacts_to_store:
                    sha = hashlib.sha256(bytes_value).hexdigest()
                    effective_key = storage_keys[stored_id]
                    conn.execute(
                        """INSERT INTO artifacts(project_id,lot_id,artifact_id,state,source_run_id,
                               source_revision,pack_id,pack_version,sha256,size_bytes,content_type,
                               storage_key,artifact_role,export_group_id,created_at)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            scope.project_id, scope.lot_id, stored_id, "completed", run_id,
                            source_revision, run["pack_id"], run["pack_version"], sha,
                            len(bytes_value), content_type, effective_key, role, group_id, utc_now(),
                        ),
                    )
                    self.payloads.insert(conn, scope, stored_id, bytes_value)
                repo.append_audit(
                    scope=scope, event_type="artifact_exported", target_type="artifact",
                    target_id=artifact_id, operator=actor.operator, operation_key=operation_key,
                    request_digest=digest,
                    details={
                        "artifact_id": artifact_id,
                        "source_mapping_artifact_id": mapping_id,
                        "export_group_id": group_id,
                        "run_id": run_id,
                        "export_mode": export_mode,
                        "media": media_receipts,
                        **({"marks_confirmation": marks_confirmation} if marks_confirmation else {}),
                    },
                )
            return self._get_artifact(conn, scope, artifact_id)
        finally:
            conn.close()
