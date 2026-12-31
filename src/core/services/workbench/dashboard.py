"""Dashboard, module projections and quick-workspace commands (R-01/R-02)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from core.errors import NotFoundError
from core.models import ActorContext, CreateProject, ListLots, ListProjects, Scope
from core.services.core import CoreService
from core.services.workbench.repository import (
    WorkbenchRepository, digest, iso, iso_add_seconds, json_load, json_dump,
)
from core.storage.db import parse_utc

MODULES = ("tender", "vendors", "deviation", "editor", "check")
_MODULE_HREF = {
    "tender": "tender", "vendors": "vendors", "deviation": "deviation",
    "editor": "editor", "check": "check",
}


def _count(conn, sql: str, params: tuple) -> int:
    row = conn.execute(sql, params).fetchone()
    return int(row[0]) if row is not None else 0


class DashboardService:
    def __init__(self, core: CoreService) -> None:
        self.core = core
        self.repo = WorkbenchRepository(core.projects_root, getattr(core, "storage_backend", None))

    def _lot_view(self, conn, scope: Scope, lot_name: str, state_row, actor: ActorContext,
                  parent: dict[str, Any]) -> dict[str, Any]:
        p, lot_id = scope.project_id, scope.lot_id
        requirement_total = _count(conn, "SELECT COUNT(*) FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1", (p, lot_id))
        requirement_pending = _count(conn, "SELECT COUNT(*) FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1 AND level_needs_review=1", (p, lot_id))
        vendor_total = _count(conn, "SELECT COUNT(*) FROM vendor_assignments_v11 WHERE project_id=? AND lot_id=?", (p, lot_id))
        vendor_ready = _count(conn, "SELECT COUNT(*) FROM vendor_assignments_v11 WHERE project_id=? AND lot_id=? AND state='confirmed'", (p, lot_id))
        vendor_missing = _count(conn, "SELECT COUNT(*) FROM vendor_assignments_v11 WHERE project_id=? AND lot_id=? AND owner='vendor' AND state!='confirmed'", (p, lot_id))
        deviation_total = _count(conn, "SELECT COUNT(*) FROM deviation_current WHERE project_id=? AND lot_id=? AND is_deleted=0", (p, lot_id))
        deviation_ready = _count(conn, "SELECT COUNT(*) FROM deviation_current WHERE project_id=? AND lot_id=? AND is_deleted=0 AND readiness='black_ready'", (p, lot_id))
        editor_total = _count(conn, "SELECT COUNT(*) FROM document_modules WHERE project_id=? AND lot_id=?", (p, lot_id))
        editor_ready = _count(conn, "SELECT COUNT(*) FROM document_modules WHERE project_id=? AND lot_id=? AND state='ready'", (p, lot_id))
        assembly_count = _count(conn, "SELECT COUNT(*) FROM assembly_versions WHERE project_id=? AND lot_id=?", (p, lot_id))
        check_total = _count(conn, "SELECT COUNT(*) FROM compliance_runs WHERE project_id=? AND lot_id=?", (p, lot_id))
        check_ready = _count(conn, "SELECT COUNT(*) FROM compliance_runs WHERE project_id=? AND lot_id=? AND state='completed'", (p, lot_id))
        check_risk = _count(conn, "SELECT COUNT(*) FROM compliance_findings WHERE project_id=? AND lot_id=? AND disposition='open' AND kind!='verified'", (p, lot_id))
        addenda = _count(conn, "SELECT COUNT(*) FROM addendum_changes WHERE project_id=? AND lot_id=? AND state='candidate'", (p, lot_id))

        def view(name: str, total: int, ready: int, pending: int, attention: int = 0) -> dict[str, Any]:
            if attention:
                module_state = "attention"
            elif total == 0:
                module_state = "empty"
            elif ready >= total:
                module_state = "ready"
            else:
                module_state = "in_progress"
            return {
                "module": name, "state": module_state, "ready_count": ready,
                "total_count": total, "pending_count": pending,
                "href": f"/projects/{p}/lots/{lot_id}/{_MODULE_HREF[name]}",
            }

        modules = [
            view("tender", requirement_total, requirement_total - requirement_pending, requirement_pending, addenda),
            view("vendors", vendor_total, vendor_ready, vendor_missing, vendor_missing),
            view("deviation", deviation_total, deviation_ready, max(0, deviation_total - deviation_ready)),
            view("editor", max(editor_total, 1 if assembly_count else 0), editor_ready, max(0, editor_total - editor_ready)),
            view("check", check_total, check_ready, max(0, check_total - check_ready), check_risk),
        ]
        pending_items = []
        if addenda:
            pending_items.append({"kind": "addendum_impact", "count": addenda, "label": "补遗待核定",
                                  "href": f"/projects/{p}/lots/{lot_id}/tender"})
        if check_risk:
            pending_items.append({"kind": "review_risk", "count": check_risk, "label": "体检风险待处理",
                                  "href": f"/projects/{p}/lots/{lot_id}/check"})
        if vendor_missing:
            pending_items.append({"kind": "missing_vendor", "count": vendor_missing, "label": "原厂材料待补齐",
                                  "href": f"/projects/{p}/lots/{lot_id}/vendors"})
        module_gap = max(0, editor_total - editor_ready)
        if module_gap:
            pending_items.append({"kind": "module_gap", "count": module_gap, "label": "章节待补齐",
                                  "href": f"/projects/{p}/lots/{lot_id}/editor"})
        resume = conn.execute(
            "SELECT module,entity_id FROM workbench_resumes WHERE project_id=? AND lot_id=? AND actor_subject=?",
            (p, lot_id, actor.operator),
        ).fetchone()
        assembly = None
        current_id = state_row["current_assembly_id"] if state_row is not None else None
        if current_id:
            row = conn.execute(
                "SELECT assembly_id,version_no,revision FROM assembly_versions "
                "WHERE project_id=? AND lot_id=? AND assembly_id=? ORDER BY revision DESC LIMIT 1",
                (p, lot_id, current_id),
            ).fetchone()
            if row:
                assembly = {"assembly_id": row["assembly_id"], "version_no": int(row["version_no"]),
                            "revision": int(row["revision"])}
        module_name = resume["module"] if resume else ("tender" if requirement_total else "editor")
        entity_id = resume["entity_id"] if resume else None
        deadline = parse_utc(state_row["deadline_at"]) if state_row is not None and state_row["deadline_at"] else None
        remaining = int((deadline - datetime.now(deadline.tzinfo)).total_seconds()) if deadline else None
        timeline_row = conn.execute(
            "SELECT * FROM tender_timelines WHERE project_id=? AND lot_id=? AND baseline_revision<=? "
            "ORDER BY baseline_revision DESC LIMIT 1",
            (p, lot_id, int(state_row["baseline_revision"]) if state_row is not None else 0),
        ).fetchone()
        manual = json_load(timeline_row["manual_json"], {}) if timeline_row is not None else {}
        conflicts = json_load(timeline_row["conflicts_json"], []) if timeline_row is not None else []
        def timeline_value(name: str):
            value = manual[name] if name in manual else (
                timeline_row[f"extracted_{name}"] if timeline_row is not None else None)
            return parse_utc(value) if name in {"clarification_deadline", "bid_deadline"} and value else value
        clarification_deadline = timeline_value("clarification_deadline")
        bid_deadline = (timeline_value("bid_deadline") if "bid_deadline" in manual
                        else (timeline_value("bid_deadline") or deadline))
        return {
            "lot_id": lot_id, "lot_name": lot_name, "deadline_at": deadline,
            "remaining_seconds": remaining,
            "clarification_deadline": clarification_deadline,
            "bid_deadline": bid_deadline,
            "deadline_revision": int(state_row["deadline_revision"]) if state_row is not None else 0,
            "timeline_has_conflicts": any(item.get("status") == "open" for item in conflicts),
            "server_time": iso(),
            "modules": modules,
            "bottleneck": pending_items[0] if pending_items else None,
            "pending_items": pending_items, "vendor_missing_count": vendor_missing,
            "unhandled_addenda_count": addenda, "current_assembly": assembly,
            "resume": {
                "module": module_name, "entity_id": entity_id,
                "href": f"/projects/{p}/lots/{lot_id}/{_MODULE_HREF[module_name]}",
            },
        }

    def _projects(self, actor: ActorContext, query: str | None, limit: int) -> list[dict[str, Any]]:
        projects = self.core.list_projects(ListProjects(limit=500), actor).items
        out = []
        for project in projects:
            if query and query.casefold() not in project.name.casefold():
                continue
            lots = self.core.list_lots(ListLots(project_id=project.project_id), actor).items
            lot_views = []
            for lot in lots:
                scope = Scope(project_id=project.project_id, lot_id=lot.lot_id)
                try:
                    with self.repo.open(scope, actor) as (_, conn, _repo):
                        state_row = self.repo.state(conn, scope)
                        lot_views.append(self._lot_view(conn, scope, lot.name, state_row, actor, {}))
                except (NotFoundError, Exception):
                    continue
            lot_views.sort(key=lambda item: (
                item["deadline_at"] is None,
                item["deadline_at"].timestamp() if item["deadline_at"] else float("inf"),
                item["lot_id"],
            ))
            default = lot_views[0]["lot_id"] if lot_views else None
            resume = lot_views[0]["resume"]["href"] if lot_views else f"/projects/{project.project_id}"
            out.append({"project_id": project.project_id, "name": project.name,
                        "lots": lot_views, "default_lot_id": default, "resume_href": resume})
        out.sort(key=lambda item: item["project_id"])
        return out[:limit]

    def list_dashboard(self, actor: ActorContext, *, query: str | None = None,
                       limit: int = 20, cursor: str | None = None) -> dict[str, Any]:
        from core.services.workbench.pagination import paginate

        items = self._projects(actor, query, 500)
        page, next_cursor = paginate(items, cursor, limit, lambda item: item["project_id"])
        return {"items": page, "next_cursor": next_cursor, "server_time": iso()}

    def workbench(self, scope: Scope, actor: ActorContext) -> dict[str, Any]:
        with self.repo.open(scope, actor) as (_, conn, repo):
            lot = repo.get_lot(scope)
            state_row = self.repo.state(conn, scope)
            expires_at = parse_utc(state_row["expires_at"]) if state_row["expires_at"] else None
            if state_row["temporary_owner"] and expires_at is not None and \
                    expires_at < datetime.now().astimezone():
                from core.errors import QuickWorkspaceExpiredError

                raise QuickWorkspaceExpiredError("临时工作区已到期")
            lot_view = self._lot_view(conn, scope, lot["name"], state_row, actor, {})
            locks = [
                {"zone_id": row["zone_id"], "task_id": row["task_id"], "state": "running", "progress": None}
                for row in conn.execute(
                    "SELECT zone_id,task_id FROM workbench_zone_locks WHERE project_id=? AND lot_id=? AND lease_until>?",
                    (scope.project_id, scope.lot_id, iso()),
                )
            ]
            return {
                "scope": {"project_id": scope.project_id, "lot_id": scope.lot_id},
                "lot": lot_view, "baseline_revision": int(state_row["baseline_revision"]),
                "server_time": iso(), "locks": locks, "temporary": bool(state_row["temporary_owner"]),
                "expires_at": parse_utc(state_row["expires_at"]) if state_row["expires_at"] else None,
            }

    def set_deadline(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        with self.repo.open(scope, actor) as (_, conn, _repo):
            state = self.repo.state(conn, scope)
            current = int(state["deadline_revision"])
            if body.expected_revision != current:
                from core.errors import DomainError
                raise DomainError("内容已更新，请刷新后核对截止时间", code="STALE_REVISION",
                                  details={"current_revision": current})
            revision = current + 1
            conn.execute(
                "UPDATE lot_workbench_state SET deadline_at=?,deadline_revision=?,updated_at=? "
                "WHERE project_id=? AND lot_id=?",
                (iso(body.deadline_at) if body.deadline_at else None, revision, iso(),
                 scope.project_id, scope.lot_id),
            )
            baseline = int(state["baseline_revision"])
            timeline = conn.execute(
                "SELECT manual_json FROM tender_timelines WHERE project_id=? AND lot_id=? AND baseline_revision=?",
                (scope.project_id, scope.lot_id, baseline),
            ).fetchone()
            if timeline is None:
                conn.execute(
                    """INSERT INTO tender_timelines(project_id,lot_id,baseline_revision,manual_json,
                           source_quotes_json,conflicts_json,operator,created_at)
                       VALUES(?,?,?,?,'[]','[]',?,?)""",
                    (scope.project_id, scope.lot_id, baseline,
                     json_dump({"bid_deadline": iso(body.deadline_at) if body.deadline_at else None}),
                     actor.operator, iso()),
                )
            else:
                manual = json_load(timeline["manual_json"], {})
                manual["bid_deadline"] = iso(body.deadline_at) if body.deadline_at else None
                conn.execute(
                    "UPDATE tender_timelines SET manual_json=?,operator=?,created_at=? "
                    "WHERE project_id=? AND lot_id=? AND baseline_revision=?",
                    (json_dump(manual), actor.operator, iso(), scope.project_id, scope.lot_id, baseline),
                )
            return {"deadline_at": body.deadline_at, "revision": revision}

    def save_resume(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        if body.module not in MODULES:
            raise NotFoundError("未知工作区", field="module")
        with self.repo.open(scope, actor) as (_, conn, _repo):
            conn.execute(
                """INSERT INTO workbench_resumes(project_id,lot_id,actor_subject,module,entity_id,updated_at)
                   VALUES(?,?,?,?,?,?) ON CONFLICT(project_id,lot_id,actor_subject)
                   DO UPDATE SET module=excluded.module,entity_id=excluded.entity_id,updated_at=excluded.updated_at""",
                (scope.project_id, scope.lot_id, actor.operator, body.module, body.entity_id, iso()),
            )
            return {"module": body.module, "entity_id": body.entity_id,
                    "href": f"/projects/{scope.project_id}/lots/{scope.lot_id}/{_MODULE_HREF[body.module]}"}

    def create_quick(self, actor: ActorContext, body) -> dict[str, Any]:
        if actor.actor_type != "human":
            from core.errors import ScopeDeniedError

            raise ScopeDeniedError("快速体验项目仅限具名自然人创建", field="actor")
        self.core.access.authorize_global(actor, "project.create")
        seed = digest({"actor": actor.operator, "purpose": body.purpose, "key": body.operation_key})
        project_id = f"QUICK-{seed[:20].upper()}"
        lot_id = "LOT-01"
        scope = Scope(project_id=project_id, lot_id=lot_id)
        existing = {item.project_id for item in self.core.list_projects(ListProjects(limit=500), actor).items}
        if project_id not in existing:
            purpose_zh = {"vendor_checklist": "快速备料清单", "bid_review": "快速标书体检"}[body.purpose]
            self.core.create_project(CreateProject(
                project_id=project_id, name=purpose_zh, lot_id=lot_id, lot_name="临时标包",
            ), actor)
        with self.repo.open(scope, actor) as (_, conn, _repo):
            row = conn.execute(
                "SELECT expires_at FROM quick_workspaces WHERE project_id=? AND lot_id=?",
                (project_id, lot_id),
            ).fetchone()
            if row is None:
                expires = iso_add_seconds(7 * 24 * 3600)
                conn.execute(
                    "INSERT INTO quick_workspaces(project_id,lot_id,actor_subject,purpose,operation_key,expires_at,created_at) "
                    "VALUES(?,?,?,?,?,?,?) ON CONFLICT(project_id,lot_id) DO NOTHING",
                    (project_id, lot_id, actor.operator, body.purpose, body.operation_key, expires, iso()),
                )
                conn.execute(
                    "UPDATE lot_workbench_state SET temporary_owner=?,expires_at=? WHERE project_id=? AND lot_id=?",
                    (actor.operator, expires, project_id, lot_id),
                )
            else:
                expires = row["expires_at"]
            return {"scope": {"project_id": project_id, "lot_id": lot_id}, "expires_at": parse_utc(expires),
                    "href": f"/projects/{project_id}/lots/{lot_id}/{('check' if body.purpose == 'bid_review' else 'vendors')}"}

    def promote(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        with self.repo.open(scope, actor) as (_, conn, _repo):
            quick = conn.execute(
                "SELECT * FROM quick_workspaces WHERE project_id=? AND lot_id=?",
                (scope.project_id, scope.lot_id),
            ).fetchone()
            if quick is None:
                raise NotFoundError("临时工作区不存在")
            quick_expires = parse_utc(quick["expires_at"])
            if quick_expires is not None and quick_expires < datetime.now(quick_expires.tzinfo):
                from core.errors import DomainError
                raise DomainError("临时工作区已到期", code="QUICK_WORKSPACE_EXPIRED")
            conn.execute(
                "UPDATE quick_workspaces SET promoted=1 WHERE project_id=? AND lot_id=?",
                (scope.project_id, scope.lot_id),
            )
            conn.execute(
                "UPDATE lot_workbench_state SET temporary_owner=NULL,expires_at=NULL,updated_at=? "
                "WHERE project_id=? AND lot_id=?",
                (iso(), scope.project_id, scope.lot_id),
            )
            conn.execute(
                "UPDATE projects SET name=? WHERE project_id=?",
                (body.name, scope.project_id),
            )
            return {"scope": {"project_id": scope.project_id, "lot_id": scope.lot_id},
                    "href": f"/projects/{scope.project_id}/lots/{scope.lot_id}"}
