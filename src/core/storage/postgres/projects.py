"""PostgreSQL project and lot persistence, with scoped writes."""

import json
from pathlib import Path

from core.errors import InvalidInputError, NotFoundError
from core.models import (
    ActorContext, CreateLot, CreateProject, ListLots, ListProjects, LotPage, LotView,
    ProjectPage, ProjectView, Scope,
)
from core.packs.loader import PackRegistry
from core.storage.db import ProjectPaths, parse_utc, transaction
from core.storage.postgres.backend import PostgresBackend
from core.storage.postgres.compat import PgCompatConnection
from core.storage.postgres.repository import PostgresRepository


class PostgresProjects:
    def __init__(self, projects_root: Path, packs: PackRegistry) -> None:
        self.projects_root = projects_root
        self.packs = packs

    def _pg_conn(self, scope: Scope, subject: str):
        return PgCompatConnection(PostgresBackend(), scope, subject)

    def create_project(self, req: CreateProject, actor: ActorContext) -> ProjectView:
        pack = self.packs.load(req.pack_id)
        if pack.manifest.mode != "workflow" or pack.manifest.isolate_from_project_ledgers:
            raise InvalidInputError("项目只能使用非隔离的 workflow Pack", field="pack_id")
        scope = Scope(project_id=req.project_id, lot_id=req.lot_id)
        conn = self._pg_conn(scope, actor.operator)
        try:
            repo = PostgresRepository(ProjectPaths.for_project(self.projects_root, req.project_id), conn)
            existing = conn.execute(
                "SELECT * FROM projects WHERE project_id=?", (req.project_id,)
            ).fetchone()
            paths = ProjectPaths.for_project(self.projects_root, req.project_id)
            paths.ensure()
            paths.lot_dirs(req.lot_id)
            if existing is not None:
                return self._view_pg(req.project_id, req.lot_id, actor)
            with transaction(conn):
                repo.insert_project(
                    project_id=req.project_id,
                    name=req.name,
                    operator=actor.operator,
                    pack_id=pack.pack_id,
                    pack_version=pack.version,
                )
                repo.insert_lot(req.project_id, req.lot_id, req.lot_name, {})
                repo.append_audit(
                    scope=scope,
                    event_type="project_created",
                    target_type="project",
                    target_id=req.project_id,
                    operator=actor.operator,
                    details={"name": req.name, "pack_id": pack.pack_id},
                )
            paths = ProjectPaths.for_project(self.projects_root, req.project_id)
            paths.ensure()
            paths.lot_dirs(req.lot_id)
            conn.commit()
            return self._view_pg(req.project_id, req.lot_id, actor)
        finally:
            conn.close()

    def _view_pg(self, project_id: str, lot_id: str, actor: ActorContext) -> ProjectView:
        conn = self._pg_conn(Scope(project_id=project_id, lot_id=lot_id), actor.operator)
        try:
            row = conn.execute("SELECT * FROM projects LIMIT 1").fetchone()
        finally:
            conn.close()
        if row is None:
            raise NotFoundError("项目不存在", field="project_id")
        return ProjectView(
            project_id=row["project_id"], name=row["name"], pack_id=row["pack_id"],
            pack_version=row["pack_version"], operator=row["operator"],
            created_at=parse_utc(row["created_at"]),
        )

    def list_projects(self, req: ListProjects, actor: ActorContext) -> ProjectPage:
        conn = PostgresBackend().connect()
        try:
            conn.execute("SET LOCAL search_path = gaw_business, public")
            rows = conn.execute("SELECT * FROM projects ORDER BY project_id LIMIT %s", (req.limit,)).fetchall()
        finally:
            conn.close()
        return ProjectPage(items=[
            ProjectView(
                project_id=row["project_id"], name=row["name"], pack_id=row["pack_id"],
                pack_version=row["pack_version"], operator=row["operator"],
                created_at=parse_utc(row["created_at"]),
            ) for row in rows
        ])

    def create_lot(self, req: CreateLot, actor: ActorContext) -> LotView:
        scope = Scope(project_id=req.project_id, lot_id=req.lot_id)
        conn = self._pg_conn(scope, actor.operator)
        try:
            repo = PostgresRepository(ProjectPaths.for_project(self.projects_root, req.project_id), conn)
            repo.insert_lot(req.project_id, req.lot_id, req.name, req.ext_json)
            conn.commit()
        finally:
            conn.close()
        return LotView(project_id=req.project_id, lot_id=req.lot_id, name=req.name, ext_json=req.ext_json)

    def list_lots(self, req: ListLots, actor: ActorContext) -> LotPage:
        conn = PostgresBackend().connect()
        try:
            conn.execute("SET LOCAL search_path = gaw_business, public")
            rows = conn.execute(
                "SELECT * FROM lots WHERE project_id=%s ORDER BY lot_id LIMIT %s",
                (req.project_id, req.limit),
            ).fetchall()
        finally:
            conn.close()
        return LotPage(items=[
            LotView(project_id=row["project_id"], lot_id=row["lot_id"], name=row["name"], ext_json=json.loads(row["ext_json"]))
            for row in rows
        ])
