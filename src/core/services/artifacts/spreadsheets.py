"""Scoped deviation and quotation XLSX export."""

from __future__ import annotations

from typing import Any

from core.errors import InvalidStateError
from core.models import ActorContext, Scope
from core.contracts.lot_documents import DeviationXlsxBody, QuotationXlsxBody
from core.services.common import load_repo
from core.storage.business import artifact_payloads
from core.storage.db import ProjectPaths, transaction, utc_now
from core.services.materials.state import _new_id, _loads


class SpreadsheetExports:
    def export_deviation_xlsx(self, scope: Scope, body: DeviationXlsxBody, actor: ActorContext) -> dict[str, Any]:
        _, conn, repo = load_repo(self.projects_root, scope, actor)
        try:
            db_rows = conn.execute(
                """SELECT * FROM deviation_rows WHERE project_id=? AND lot_id=? AND is_current=1
                   ORDER BY template_id, template_revision, row_ordinal""",
                (scope.project_id, scope.lot_id),
            ).fetchall()
            rows = []
            for row in db_rows:
                source = _loads(row["source_json"]) or {}
                response = _loads(row["response_json"]) or {}
                grounding = _loads(row["grounding_json"]) or {}
                rows.append({
                    "row_id": row["row_id"], "req_id": row["req_id"],
                    "source_quote": source.get("requirement_text") or source.get("source_quote") or "",
                    "tender_verbatim": source.get("requirement_text") or "",
                    "bidder_response_text": response.get("bidder_response_text") or "",
                    "symbol_marker": source.get("symbol_marker") or "",
                    "review_state": row["review_state"],
                    "confirmed": (
                        row["review_state"] in {"reviewed", "disposed"}
                        and grounding.get("grounding_status") == "grounded"
                    ),
                })
        finally:
            conn.close()
        from core.services.excel_export import deviation_table_xlsx, validate_xlsx_outpackage

        data, receipt = deviation_table_xlsx(rows, mode=body.mode)
        audit = validate_xlsx_outpackage(data, expected_formula_cells=receipt.get("formula_cells") or {})
        if not audit["safe"]:
            raise InvalidStateError("Excel 出包公式/关系审计失败", field="formula_cells",
                                    details={"unsafe": audit["unsafe"]})
        return self._persist_xlsx(scope, actor, body.operation_key, data, receipt, "deviation_table_xlsx")

    def export_quotation_xlsx(self, scope: Scope, body: QuotationXlsxBody, actor: ActorContext) -> dict[str, Any]:
        from core.services.excel_export import quotation_template_xlsx, validate_xlsx_outpackage

        data, receipt = quotation_template_xlsx(data_rows=body.data_rows)
        audit = validate_xlsx_outpackage(data, expected_formula_cells=receipt.get("formula_cells") or {})
        if not audit["safe"]:
            raise InvalidStateError("Excel 出包公式/关系审计失败", field="formula_cells",
                                    details={"unsafe": audit["unsafe"]})
        return self._persist_xlsx(scope, actor, body.operation_key, data, receipt, "quotation_template_xlsx")

    def _persist_xlsx(
        self, scope: Scope, actor: ActorContext, operation_key: str,
        data: bytes, receipt: dict[str, Any], profile_id: str,
    ) -> dict[str, Any]:
        import hashlib

        _, conn, repo = load_repo(self.projects_root, scope, actor)
        try:
            project = repo.get_project()
            paths = ProjectPaths.for_project(self.projects_root, scope.project_id)
            artifact_id = _new_id("ART")
            relative_key = f"phase2b/{artifact_id}.xlsx"
            sha = hashlib.sha256(data).hexdigest()
            payloads = self.artifacts.payloads if self.artifacts else artifact_payloads(None)
            effective_key = payloads.prepare(paths, scope, artifact_id, relative_key, data, lot_artifacts=True)
            content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            with transaction(conn):
                conn.execute(
                    """INSERT INTO artifacts(project_id,lot_id,artifact_id,state,source_run_id,
                           source_revision,pack_id,pack_version,sha256,size_bytes,content_type,
                           storage_key,artifact_role,export_group_id,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (scope.project_id, scope.lot_id, artifact_id, "completed",
                     f"phase2b-{profile_id}", 1, project["pack_id"], project["pack_version"],
                     sha, len(data), content_type, effective_key, "document", None, utc_now()),
                )
                payloads.insert(conn, scope, artifact_id, data)
                repo.append_audit(
                    scope=scope, event_type="phase2b_excel_exported",
                    target_type="artifact", target_id=artifact_id,
                    operator=actor.operator, operation_key=operation_key,
                    details={"profile_id": profile_id, "receipt": receipt},
                )
            return {
                "artifact_id": artifact_id, "sha256": sha, "size_bytes": len(data),
                "receipt": receipt, "operation_key": operation_key,
                "download_path": f"/api/v1/projects/{scope.project_id}/lots/{scope.lot_id}/artifacts/{artifact_id}",
            }
        finally:
            conn.close()
