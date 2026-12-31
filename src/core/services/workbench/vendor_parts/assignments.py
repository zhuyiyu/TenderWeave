"""Effective vendor assignment projections and batch/confirm assignment writes."""

from __future__ import annotations

from typing import Any

from core.contracts.workbench_documents import normalize_vendor_kind
from core.errors import InvalidInputError, InvalidStateError
from core.models import ActorContext, Scope
from core.services.workbench.repository import StaleRevisionError, WorkbenchRepository, iso


def effective_vendor_assignments(conn, scope: Scope, vendor_id: str | None = None) -> list[dict[str, Any]]:
    """Single source of product/common/manual vendor assignment projections."""
    sql = (
        "SELECT a.req_id,a.requirement_revision,a.owner,a.vendor_id,a.material_kind,"
        "a.material_responsibility,a.state,a.assignment_origin,r.product_group,"
        "r.vendor_scope,r.clause_label,r.title,r.requirement_level,r.original_marker,"
        "r.score_points,r.source_quote,r.material_kind AS requirement_material_kind "
        "FROM vendor_assignments_v11 a LEFT JOIN v11_requirements r "
        "ON r.project_id=a.project_id AND r.lot_id=a.lot_id AND r.req_id=a.req_id "
        "AND r.revision=a.requirement_revision WHERE a.project_id=? AND a.lot_id=?"
    )
    params: list[Any] = [scope.project_id, scope.lot_id]
    if vendor_id:
        sql += " AND a.vendor_id=?"
        params.append(vendor_id)
    rows = [dict(row) for row in conn.execute(sql + " ORDER BY a.req_id", tuple(params))]
    by_req_vendor = {(str(row["req_id"]), str(row["vendor_id"] or "")): row for row in rows}
    overrides_sql = (
        "SELECT o.req_id,o.vendor_id,o.mode,o.material_responsibility,"
        "r.revision AS requirement_revision,r.clause_label,r.title,"
        "r.requirement_level,r.original_marker,r.score_points,r.source_quote,"
        "r.product_group,r.material_kind AS requirement_material_kind "
        "FROM vendor_common_assignment_overrides o JOIN v11_requirements r "
        "ON r.project_id=o.project_id AND r.lot_id=o.lot_id AND r.req_id=o.req_id "
        "AND r.is_current=1 WHERE o.project_id=? AND o.lot_id=?"
    )
    override_params: list[Any] = [scope.project_id, scope.lot_id]
    if vendor_id:
        overrides_sql += " AND o.vendor_id=?"
        override_params.append(vendor_id)
    for override in conn.execute(overrides_sql, tuple(override_params)):
        req_id, ov_vendor = str(override["req_id"]), str(override["vendor_id"])
        if override["mode"] == "exclude":
            rows = [
                row
                for row in rows
                if not (
                    str(row["req_id"]) == req_id
                    and str(row["vendor_id"] or "") == ov_vendor
                    and row.get("vendor_scope") == "common_vendor"
                )
            ]
            continue
        key = (req_id, ov_vendor)
        if key not in by_req_vendor:
            row = {
                "req_id": req_id,
                "requirement_revision": int(override["requirement_revision"]),
                "owner": "vendor",
                "vendor_id": ov_vendor,
                "material_kind": None,
                "requirement_material_kind": override["requirement_material_kind"],
                "material_responsibility": override["material_responsibility"],
                "state": "confirmed",
                "assignment_origin": "group",
                "product_group": override["product_group"],
                "vendor_scope": "common_vendor",
                "clause_label": override["clause_label"],
                "title": override["title"],
                "requirement_level": override["requirement_level"],
                "original_marker": override["original_marker"],
                "score_points": override["score_points"],
                "source_quote": override["source_quote"],
            }
            rows.append(row)
            by_req_vendor[key] = row
    for row in rows:
        row["requirement_level"] = str(row.get("requirement_level") or "normal")
        if not row.get("source_quote"):
            row["source_quote"] = str(row.get("title") or "")
        if not row.get("material_kind"):
            row["material_kind"] = row.get("requirement_material_kind")
        row["association"] = (
            "auto_common"
            if row.get("vendor_scope") == "common_vendor" and row.get("assignment_origin") != "manual"
            else "manual_common"
            if row.get("vendor_scope") == "common_vendor"
            else "primary"
        )
    return sorted(rows, key=lambda item: (str(item.get("req_id") or ""), str(item.get("vendor_id") or "")))


class VendorAssignmentsMixin:
    repo: WorkbenchRepository

    def bulk_assign(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            request = body.model_dump(mode="json")
            previous = self.repo.idempotent(conn, scope, actor, "vendors.bulk", body.operation_key, request)
            if previous:
                return previous
            state = self.repo.state(conn, scope)
            if int(state["baseline_revision"]) != body.expected_baseline_revision:
                raise StaleRevisionError("招标基线已更新，请刷新后重试")
            if int(state["assignment_revision"]) != body.expected_assignment_revision:
                raise StaleRevisionError("分工已更新，请刷新后重试")
            if (
                body.vendor_id
                and conn.execute(
                    "SELECT 1 FROM vendor_parties WHERE project_id=? AND lot_id=? AND vendor_id=? AND deleted_at IS NULL",
                    (scope.project_id, scope.lot_id, body.vendor_id),
                ).fetchone()
                is None
            ):
                raise InvalidInputError("目标原厂不存在", field="vendor_id")
            rows = conn.execute(
                "SELECT a.req_id,a.requirement_revision,a.assignment_origin,a.vendor_id,"
                "r.clause_label,r.requirement_level,r.product_group,r.vendor_scope "
                "FROM vendor_assignments_v11 a JOIN v11_requirements r ON r.project_id=a.project_id "
                "AND r.lot_id=a.lot_id AND r.req_id=a.req_id AND r.revision=a.requirement_revision "
                "AND r.is_current=1 WHERE a.project_id=? AND a.lot_id=?",
                (scope.project_id, scope.lot_id),
            ).fetchall()
            selected_rows = []
            for row in rows:
                if body.dimension == "category":
                    selected = row["requirement_level"] == body.dimension_key
                elif body.dimension == "product":
                    selected = row["product_group"] == body.dimension_key
                else:
                    selected = (row["clause_label"] or "全部").startswith(body.dimension_key)
                if selected:
                    selected_rows.append(row)
            if body.dimension == "product" and body.vendor_id and not body.replace_existing:
                allocation = conn.execute(
                    "SELECT vendor_id FROM vendor_product_allocations WHERE project_id=? AND lot_id=? "
                    "AND product_group=?",
                    (scope.project_id, scope.lot_id, body.dimension_key),
                ).fetchone()
                other_group_owner = allocation is not None and allocation["vendor_id"] != body.vendor_id
                other_group_rows = any(
                    row["vendor_id"] and row["vendor_id"] != body.vendor_id and row["assignment_origin"] == "group"
                    for row in selected_rows
                )
                if other_group_owner or other_group_rows:
                    raise InvalidStateError(
                        "产品组已归属其他原厂，请确认整组换厂后再提交",
                        code="VENDOR_PRODUCT_REASSIGNMENT_REQUIRES_CONFIRMATION",
                        field="replace_existing",
                    )
            count = 0
            skipped = 0
            for row in selected_rows:
                protected = row["assignment_origin"] == "manual" or (
                    row["assignment_origin"] == "legacy" and row["vendor_id"]
                )
                if protected:
                    skipped += 1
                    continue
                if row["vendor_id"] == body.vendor_id:
                    continue
                conn.execute(
                    "UPDATE vendor_assignments_v11 SET vendor_id=?,owner='vendor',state='confirmed',"
                    "material_responsibility=?,assignment_origin='group',updated_at=? "
                    "WHERE project_id=? AND lot_id=? AND req_id=?",
                    (
                        body.vendor_id,
                        body.material_responsibility,
                        iso(),
                        scope.project_id,
                        scope.lot_id,
                        row["req_id"],
                    ),
                )
                count += 1
            allocation_changed = False
            common_changed = False
            if body.dimension == "product" and body.vendor_id:
                before_allocation = conn.execute(
                    "SELECT vendor_id,include_common_vendor FROM vendor_product_allocations "
                    "WHERE project_id=? AND lot_id=? AND product_group=?",
                    (scope.project_id, scope.lot_id, body.dimension_key),
                ).fetchone()
                allocation_changed = (
                    before_allocation is None
                    or before_allocation["vendor_id"] != body.vendor_id
                    or int(before_allocation["include_common_vendor"]) != (1 if body.include_common_vendor else 0)
                )
                conn.execute(
                    "INSERT INTO vendor_product_allocations(project_id,lot_id,product_group,vendor_id,"
                    "include_common_vendor,operation_key,updated_at) VALUES(?,?,?,?,?,?,?) "
                    "ON CONFLICT(project_id,lot_id,product_group) DO UPDATE SET vendor_id=excluded.vendor_id,"
                    "include_common_vendor=excluded.include_common_vendor,operation_key=excluded.operation_key,"
                    "updated_at=excluded.updated_at",
                    (
                        scope.project_id,
                        scope.lot_id,
                        body.dimension_key,
                        body.vendor_id,
                        1 if body.include_common_vendor else 0,
                        body.operation_key,
                        iso(),
                    ),
                )
                if body.include_common_vendor:
                    for common in conn.execute(
                        "SELECT req_id FROM v11_requirements WHERE project_id=? AND lot_id=? "
                        "AND is_current=1 AND vendor_scope='common_vendor'",
                        (scope.project_id, scope.lot_id),
                    ).fetchall():
                        common_cur = conn.execute(
                            "INSERT INTO vendor_common_assignment_overrides(project_id,lot_id,req_id,vendor_id,"
                            "mode,material_responsibility,updated_at) VALUES(?,?,?,?,'include',?,?) "
                            "ON CONFLICT(project_id,lot_id,req_id,vendor_id) DO NOTHING",
                            (
                                scope.project_id,
                                scope.lot_id,
                                common["req_id"],
                                body.vendor_id,
                                body.material_responsibility,
                                iso(),
                            ),
                        )
                        common_changed = common_changed or bool(common_cur.rowcount)
                else:
                    common_removed = conn.execute(
                        "DELETE FROM vendor_common_assignment_overrides WHERE project_id=? AND lot_id=? "
                        "AND vendor_id=? AND mode='include'",
                        (scope.project_id, scope.lot_id, body.vendor_id),
                    )
                    common_changed = common_changed or bool(common_removed.rowcount)
            if count == 0 and not allocation_changed and not common_changed:
                revision = int(state["assignment_revision"])
            else:
                revision = self.repo.bump(conn, scope, "assignment_revision")
            result = {
                "assignment_revision": revision,
                "confirmed_count": count,
                "changed_count": count,
                "skipped_count": skipped,
            }
            self.repo.remember(conn, scope, actor, "vendors.bulk", body.operation_key, request, result)
            return result

    def confirm_assignments(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        request = body.model_dump(mode="json")
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            previous = self.repo.idempotent(conn, scope, actor, "vendors.confirm", body.operation_key, request)
            if previous:
                return previous
            state = self.repo.state(conn, scope)
            if int(state["baseline_revision"]) != int(body.expected_baseline_revision):
                raise StaleRevisionError("招标基线已更新，请刷新后重试")
            if body.expected_assignment_revision != int(state["assignment_revision"]):
                raise StaleRevisionError(
                    "分工已更新，请刷新后重试", details={"current_revision": int(state["assignment_revision"])}
                )
            if body.selection == "all_proposed":
                rows = conn.execute(
                    "SELECT * FROM vendor_assignments_v11 WHERE project_id=? AND lot_id=? AND state='proposed'",
                    (scope.project_id, scope.lot_id),
                ).fetchall()
                for row in rows:
                    conn.execute(
                        "UPDATE vendor_assignments_v11 SET state='confirmed',updated_at=? "
                        "WHERE project_id=? AND lot_id=? AND req_id=?",
                        (iso(), scope.project_id, scope.lot_id, row["req_id"]),
                    )
            else:
                rows = []
                for item in body.items or []:
                    row = conn.execute(
                        "SELECT * FROM vendor_assignments_v11 WHERE project_id=? AND lot_id=? AND req_id=?",
                        (scope.project_id, scope.lot_id, item.req_id),
                    ).fetchone()
                    if row is None or (
                        item.requirement_revision and int(row["requirement_revision"]) != item.requirement_revision
                    ):
                        raise StaleRevisionError("条款修订已更新，请刷新后重试", field="items")
                    if (
                        item.vendor_id
                        and conn.execute(
                            "SELECT 1 FROM vendor_parties WHERE project_id=? AND lot_id=? AND vendor_id=? AND deleted_at IS NULL",
                            (scope.project_id, scope.lot_id, item.vendor_id),
                        ).fetchone()
                        is None
                    ):
                        raise InvalidInputError("目标原厂不存在", field="vendor_id")
                    conn.execute(
                        "UPDATE vendor_assignments_v11 SET vendor_id=?,owner=?,material_kind=COALESCE(?,material_kind),"
                        "material_responsibility=COALESCE(?,material_responsibility),state='confirmed',updated_at=? "
                        "WHERE project_id=? AND lot_id=? AND req_id=?",
                        (
                            item.vendor_id,
                            item.owner,
                            normalize_vendor_kind(item.material_kind, allow_none=True),
                            item.material_responsibility,
                            iso(),
                            scope.project_id,
                            scope.lot_id,
                            row["req_id"],
                        ),
                    )
                    rows.append(row)
            result = {
                "assignment_revision": self.repo.bump(conn, scope, "assignment_revision"),
                "confirmed_count": len(rows),
            }
            self.repo.remember(conn, scope, actor, "vendors.confirm", body.operation_key, request, result)
            return result
