"""Vendor file and party list read models."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from core.contracts.workbench_documents import normalize_vendor_kind
from core.errors import NotFoundError
from core.models import ActorContext, Scope
from core.services.workbench.common import _naturalize_pipe_text
from core.services.workbench.repository import WorkbenchRepository, json_load
from core.services.workbench.vendor_parts.assignments import effective_vendor_assignments


class VendorReadModelMixin:
    repo: WorkbenchRepository

    def _file(self, row, conn=None, scope: Scope | None = None) -> dict[str, Any]:
        preview = None
        preview_error = None
        verification = None
        source_version = 1
        if conn is not None and scope is not None and row["source_doc_id"]:
            source_row = conn.execute(
                "SELECT version FROM sources WHERE project_id=? AND lot_id=? AND source_doc_id=?",
                (scope.project_id, scope.lot_id, row["source_doc_id"]),
            ).fetchone()
            if source_row is not None:
                source_version = int(source_row["version"])
        if conn is not None and scope is not None:
            if row["preview_id"]:
                preview_row = conn.execute(
                    "SELECT * FROM document_previews WHERE project_id=? AND lot_id=? AND preview_id=?",
                    (scope.project_id, scope.lot_id, row["preview_id"]),
                ).fetchone()
                if preview_row is not None:
                    preview = {
                        "preview_id": preview_row["preview_id"],
                        "source_ref": {
                            "source_doc_id": preview_row["source_doc_id"],
                            "version": int(preview_row["source_version"]),
                            "sha256": preview_row["original_sha256"],
                        },
                        "artifact_id": preview_row["artifact_id"],
                        "content_url": f"/api/v1/projects/{scope.project_id}/lots/{scope.lot_id}/workbench/previews/{preview_row['preview_id']}/content",
                        "page_count": int(preview_row["page_count"]),
                        "image_url": (
                            f"/api/v1/projects/{scope.project_id}/lots/{scope.lot_id}/workbench/previews/{preview_row['preview_id']}/content?format=png"
                            if preview_row["image_artifact_id"]
                            else None
                        ),
                    }
            verification_payload = json_load(row["verification_json"], {}) if row["verification_json"] else {}
            if isinstance(verification_payload, dict):
                verification = verification_payload.get("verification")
                if isinstance(verification, dict):
                    from core.services.workbench.repository import normalize_task_result

                    verification = normalize_task_result(verification)
                preview_error = verification_payload.get("preview_error")
        return {
            "file_id": row["file_id"],
            "batch_id": row["batch_id"],
            "revision": int(row["revision"]),
            "display_name": row["display_name"],
            "source_ref": {
                "source_doc_id": row["source_doc_id"],
                "version": source_version,
                "sha256": row["source_sha256"],
            }
            if row["source_doc_id"]
            else None,
            "material_kind": normalize_vendor_kind(row["material_kind"], allow_none=False),
            "requirement_ids": json_load(row["requirement_ids_json"], []),
            "state": row["state"],
            "risks": json_load(row["risks_json"], []),
            "risk_summary": row["risk_summary"],
            "return_reason": row["return_reason"],
            "replaces_file_id": row["replaces_file_id"],
            "preview": preview,
            "preview_id": row["preview_id"],
            "preview_error": preview_error,
            "verification": verification,
            "error": json_load(row["error_json"], None),
            "needs_manual_visual_review": bool(row["needs_manual_visual_review"]),
            "verified_facts": json_load(row["verified_facts_json"], []),
            "visual": json_load(row["visual_json"], None),
        }

    def view(
        self,
        scope: Scope,
        actor: ActorContext,
        *,
        vendor_id: str | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        with self.repo.open(scope, actor) as (_, conn, _repo):
            state = self.repo.state(conn, scope)
            vendors = []
            for row in conn.execute(
                "SELECT * FROM vendor_parties WHERE project_id=? AND lot_id=? AND deleted_at IS NULL ORDER BY vendor_id",
                (scope.project_id, scope.lot_id),
            ):
                assigned_rows = [
                    item
                    for item in effective_vendor_assignments(conn, scope, row["vendor_id"])
                    if item.get("state") != "needs_sync"
                ]
                expected = len({(item["req_id"], int(item["requirement_revision"])) for item in assigned_rows})
                files = conn.execute(
                    "SELECT * FROM vendor_files_v11 WHERE project_id=? AND lot_id=? AND vendor_id=? AND state!='superseded' AND revision="
                    "(SELECT MAX(r.revision) FROM vendor_files_v11 r WHERE r.project_id=vendor_files_v11.project_id "
                    "AND r.lot_id=vendor_files_v11.lot_id AND r.file_id=vendor_files_v11.file_id)",
                    (scope.project_id, scope.lot_id, row["vendor_id"]),
                ).fetchall()
                assigned_ids = {str(item["req_id"]) for item in assigned_rows}
                covered = set()
                for item in files:
                    if item["state"] not in {"qualified", "risk"}:
                        continue
                    payload = json_load(item["verification_json"], {}) if item["verification_json"] else {}
                    refs = ((payload or {}).get("verification") or {}).get("coverage_refs") or []
                    if refs:
                        for ref in refs:
                            requirement = ref.get("requirement") or {}
                            if ref.get("coverage") == "full" and requirement.get("req_id"):
                                covered.add(requirement["req_id"])
                    else:
                        covered.update(json_load(item["requirement_ids_json"], []))
                covered &= assigned_ids
                vendors.append(
                    {
                        "vendor_id": row["vendor_id"],
                        "name": row["display_name"],
                        "revision": int(row["revision"]),
                        "expected_count": int(expected),
                        "assigned_count": int(expected),
                        "received_count": len(files),
                        "qualified_count": sum(1 for item in files if item["state"] == "qualified"),
                        "missing_count": max(0, int(expected) - len(covered)),
                        "verifying_count": sum(1 for item in files if item["state"] == "verifying"),
                        "returned_count": sum(1 for item in files if item["state"] == "returned"),
                        "risk_count": sum(1 for item in files if item["state"] == "risk"),
                    }
                )
            assignments = [
                {
                    "req_id": row["req_id"],
                    "requirement_revision": int(row["requirement_revision"]),
                    "owner": row["owner"]
                    if row["owner"] in {"vendor", "bidder", "shared", "commercial_team"}
                    else "bidder",
                    "vendor_id": row["vendor_id"],
                    "material_kind": normalize_vendor_kind(row["material_kind"], allow_none=True),
                    "material_responsibility": row["material_responsibility"],
                    "state": row["state"] if row["state"] in {"proposed", "confirmed", "needs_sync"} else "confirmed",
                    "assignment_origin": row["assignment_origin"]
                    if row["assignment_origin"] in {"legacy", "group", "manual"}
                    else "legacy",
                    "product_group": _naturalize_pipe_text(row["product_group"]),
                    "vendor_scope": row["vendor_scope"],
                    "association": row["association"],
                    "clause_label": _naturalize_pipe_text(row["clause_label"]),
                    "title": _naturalize_pipe_text(row["title"]),
                }
                for row in effective_vendor_assignments(conn, scope)
            ]
            group_counts: dict[tuple[str, str], int] = {}
            common_count = 0
            for requirement in conn.execute(
                "SELECT req_id,clause_label,title,requirement_level,product_group,vendor_scope "
                "FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1",
                (scope.project_id, scope.lot_id),
            ):
                if requirement["vendor_scope"] == "common_vendor":
                    common_count += 1
                for dimension, key in (
                    ("category", requirement["requirement_level"]),
                    ("subsystem", (_naturalize_pipe_text(requirement["clause_label"]) or "全部")[:80]),
                    ("product", (_naturalize_pipe_text(requirement["product_group"]) or "未分组")[:120]),
                ):
                    identity = (dimension, key)
                    group_counts[identity] = group_counts.get(identity, 0) + 1
            allocations = {
                _naturalize_pipe_text(row["product_group"]): (row["vendor_id"], bool(row["include_common_vendor"]))
                for row in conn.execute(
                    "SELECT product_group,vendor_id,include_common_vendor FROM vendor_product_allocations "
                    "WHERE project_id=? AND lot_id=?",
                    (scope.project_id, scope.lot_id),
                )
            }
            groups = [
                {
                    "dimension": dimension,
                    "dimension_key": key,
                    "label": key,
                    "requirement_count": count,
                    "technical_count": count,
                    "assigned_vendor_id": (allocations.get(key, (None, True))[0] if dimension == "product" else None)
                    or (
                        next(
                            (
                                item["vendor_id"]
                                for item in assignments
                                if item.get("product_group") == key
                                and item.get("vendor_id")
                                and item.get("state") == "confirmed"
                            ),
                            None,
                        )
                        if dimension == "product"
                        else None
                    ),
                    "include_common_vendor": (
                        allocations.get(key, (None, True))[1] if dimension == "product" else True
                    ),
                }
                for (dimension, key), count in group_counts.items()
            ]
            batches = []
            for batch in conn.execute(
                "SELECT * FROM vendor_batches_v11 WHERE project_id=? AND lot_id=? ORDER BY received_at DESC",
                (scope.project_id, scope.lot_id),
            ):
                files = conn.execute(
                    "SELECT * FROM vendor_files_v11 WHERE project_id=? AND lot_id=? AND batch_id=? "
                    "AND revision=(SELECT MAX(r.revision) FROM vendor_files_v11 r "
                    "WHERE r.project_id=vendor_files_v11.project_id AND r.lot_id=vendor_files_v11.lot_id "
                    "AND r.file_id=vendor_files_v11.file_id) ORDER BY file_id",
                    (scope.project_id, scope.lot_id, batch["batch_id"]),
                ).fetchall()
                batches.append(
                    {
                        "batch_id": batch["batch_id"],
                        "vendor_id": batch["vendor_id"],
                        "revision": int(batch["revision"]),
                        "received_at": datetime.fromisoformat(batch["received_at"].replace("Z", "+00:00")),
                        "operator": batch["operator"],
                        "state": batch["state"],
                        "files": [self._file(item, conn, scope) for item in files],
                    }
                )
            from core.services.workbench.pagination import paginate

            page, next_cursor = paginate(vendors, cursor, limit, lambda item: item["vendor_id"])
            result = {
                "baseline_revision": int(state["baseline_revision"]),
                "assignment_revision": int(state["assignment_revision"]),
                "intake_revision": int(state["intake_revision"]),
                "vendors": page,
                "assignments": assignments,
                "batches": batches,
                "assignment_groups": groups,
                "common_vendor_requirement_count": common_count,
                "next_cursor": next_cursor,
            }
            if vendor_id:
                if vendor_id not in {item["vendor_id"] for item in vendors}:
                    raise NotFoundError("原厂不存在", field="vendor_id")
                result["vendors"] = [item for item in vendors if item["vendor_id"] == vendor_id]
                result["batches"] = [item for item in batches if item["vendor_id"] == vendor_id]
            return result

    def file_view(self, scope: Scope, actor: ActorContext, file_id: str, revision: int | None = None):
        with self.repo.open(scope, actor) as (_, conn, _repo):
            sql = "SELECT * FROM vendor_files_v11 WHERE project_id=? AND lot_id=? AND file_id=?"
            params: list[Any] = [scope.project_id, scope.lot_id, file_id]
            if revision is not None:
                sql += " AND revision=?"
                params.append(revision)
            sql += " ORDER BY revision DESC LIMIT 1"
            row = conn.execute(sql, tuple(params)).fetchone()
            if row is None:
                raise NotFoundError("回稿文件不存在", field="file_id")
            return self._file(row, conn, scope)
