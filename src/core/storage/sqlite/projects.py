"""Trusted SQLite project and lot persistence."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from core.errors import (
    DomainError,
    InvalidInputError,
    InvalidStateError,
    NotFoundError,
    UpstreamUnavailableError,
    map_os_error,
)
from core.models import (
    ActorContext,
    CreateLot,
    CreateProject,
    ListLots,
    ListProjects,
    LotPage,
    LotView,
    ProjectPage,
    ProjectView,
    Scope,
)
from core.packs.loader import PackRegistry
from core.storage.business import configured_backend
from core.storage.platform import windows_sqlite
from core.storage.db import (
    ProjectPaths,
    connect_project_db,
    ensure_project_schema,
    open_project,
    open_project_readonly,
    parse_utc,
    project_publish_lock,
    transaction,
    _cleanup_project_staging,
    _publish_project_staging,
)
from core.storage.repository import Repository



class SqliteProjects:
    def __init__(
        self, projects_root: Path, packs: PackRegistry, *, raw_projects_root: Path | None = None
    ) -> None:
        self.projects_root = projects_root
        self.raw_projects_root = raw_projects_root if raw_projects_root is not None else projects_root
        self.packs = packs

    @staticmethod
    def _require_sqlite() -> None:
        if configured_backend() == "postgres":
            raise UpstreamUnavailableError(
                "PostgreSQL 项目仓储尚未完成接线，拒绝回退 SQLite",
                details={"backend": "postgres"},
            )

    def _open_project(self, project_id: str) -> tuple[ProjectPaths, Any]:
        return open_project(self.raw_projects_root, project_id)

    def create_project(self, req: CreateProject, actor: ActorContext) -> ProjectView:
        self._require_sqlite()
        pack = self.packs.load(req.pack_id)
        if pack.manifest.mode != "workflow":
            raise InvalidInputError("项目只能使用 workflow 模式的 Domain Pack", field="pack_id")
        if pack.manifest.isolate_from_project_ledgers:
            raise InvalidStateError("隔离型自由模式包不得创建项目台账")
        paths = ProjectPaths.for_project(self.raw_projects_root, req.project_id)
        if windows_sqlite.is_windows():
            windows_sqlite.ensure_root_directory(self.raw_projects_root)
        else:
            try:
                self.projects_root.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise map_os_error(exc, operation="创建项目根目录") from exc
        with project_publish_lock(paths):
            if paths.project_db.exists() or paths.project_db.is_symlink():
                return self._existing_project(paths, req, actor)
            paths.ensure()
            paths.lot_dirs(req.lot_id)
            staging_name = f".project.db.init-{uuid.uuid4().hex}"
            conn = None
            try:
                # Build the complete v8 database under a private staging name;
                # it is invisible to ready_scopes()/list_projects() until the
                # atomic rename below.  All checks still go through T109/T113
                # connect_project_db and directory-fd verification.
                conn = connect_project_db(paths, staging_name)
                ensure_project_schema(conn)
                repo = Repository(paths, conn)
                with transaction(conn):
                    repo.insert_project(
                        project_id=req.project_id,
                        name=req.name,
                        operator=actor.operator,
                        pack_id=pack.pack_id,
                        pack_version=pack.version,
                    )
                    repo.insert_lot(req.project_id, req.lot_id, req.lot_name, {})
                    scope = Scope(project_id=req.project_id, lot_id=req.lot_id)
                    repo.append_audit(
                        scope=scope,
                        event_type="project_created",
                        target_type="project",
                        target_id=req.project_id,
                        operator=actor.operator,
                        details={"name": req.name, "pack_id": pack.pack_id},
                    )
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                conn.execute("PRAGMA journal_mode = DELETE")
                conn.close()
                conn = None
                _publish_project_staging(paths, staging_name)
            except BaseException:
                if conn is not None:
                    conn.close()
                _cleanup_project_staging(paths, staging_name)
                raise
        return self._view(paths, req.lot_id)

    def _existing_project(
        self, paths: ProjectPaths, req: CreateProject, actor: ActorContext
    ) -> ProjectView:
        conn = self._open_project(req.project_id)[1]
        try:
            repo = Repository(paths, conn)
            row = repo.get_project()
            if row["pack_id"] != req.pack_id:
                raise InvalidStateError("项目已存在且 pack 不一致", field="pack_id")
            repo.get_lot(Scope(project_id=req.project_id, lot_id=req.lot_id))
        except NotFoundError as exc:
            raise InvalidStateError("项目已存在但缺少指定标包", field="lot_id") from exc
        finally:
            conn.close()
        return self._view(paths, req.lot_id)

    def _view(self, paths: ProjectPaths, lot_id: str) -> ProjectView:
        conn = self._open_project(paths.project_id)[1]
        try:
            row = conn.execute("SELECT * FROM projects LIMIT 1").fetchone()
        finally:
            conn.close()
        return ProjectView(
            project_id=row["project_id"],
            name=row["name"],
            pack_id=row["pack_id"],
            pack_version=row["pack_version"],
            operator=row["operator"],
            created_at=parse_utc(row["created_at"]),
        )

    def list_projects(self, req: ListProjects, actor: ActorContext) -> ProjectPage:
        self._require_sqlite()
        if windows_sqlite.is_windows():
            if not windows_sqlite.verify_root_directory(self.raw_projects_root, missing_ok=True):
                return ProjectPage(items=[])
        elif not self.projects_root.is_dir():
            return ProjectPage(items=[])
        items: list[ProjectView] = []
        for child in sorted(self.projects_root.iterdir()):
            if not child.is_dir() or not (child / "project.db").is_file():
                continue
            if windows_sqlite.is_windows():
                try:
                    conn = open_project_readonly(self.raw_projects_root, child.name)[1]
                except NotFoundError:
                    continue
                except DomainError:
                    raise
                except Exception:
                    continue
            else:
                try:
                    conn = self._open_project(child.name)[1]
                except Exception:
                    continue
            try:
                row = conn.execute("SELECT * FROM projects LIMIT 1").fetchone()
                if row:
                    items.append(
                        ProjectView(
                            project_id=row["project_id"],
                            name=row["name"],
                            pack_id=row["pack_id"],
                            pack_version=row["pack_version"],
                            operator=row["operator"],
                            created_at=parse_utc(row["created_at"]),
                        )
                    )
            finally:
                conn.close()
        return ProjectPage(items=items[: req.limit])

    def create_lot(self, req: CreateLot, actor: ActorContext) -> LotView:
        self._require_sqlite()
        paths, conn = self._open_project(req.project_id)
        try:
            repo = Repository(paths, conn)
            existing = conn.execute(
                "SELECT * FROM lots WHERE project_id=? AND lot_id=?",
                (req.project_id, req.lot_id),
            ).fetchone()
            if existing:
                return LotView(
                    project_id=req.project_id,
                    lot_id=req.lot_id,
                    name=existing["name"],
                    ext_json=json.loads(existing["ext_json"]),
                )
            paths.lot_dirs(req.lot_id)
            with transaction(conn):
                repo.insert_lot(req.project_id, req.lot_id, req.name, req.ext_json)
                repo.append_audit(
                    scope=Scope(project_id=req.project_id, lot_id=req.lot_id),
                    event_type="lot_created",
                    target_type="lot",
                    target_id=req.lot_id,
                    operator=actor.operator,
                )
        finally:
            conn.close()
        return LotView(
            project_id=req.project_id,
            lot_id=req.lot_id,
            name=req.name,
            ext_json=req.ext_json,
        )

    def list_lots(self, req: ListLots, actor: ActorContext) -> LotPage:
        self._require_sqlite()
        if windows_sqlite.is_windows():
            paths, conn = open_project_readonly(self.raw_projects_root, req.project_id)
        else:
            paths, conn = self._open_project(req.project_id)
        try:
            repo = Repository(paths, conn)
            items = [
                LotView(
                    project_id=row["project_id"],
                    lot_id=row["lot_id"],
                    name=row["name"],
                    ext_json=json.loads(row["ext_json"]),
                )
                for row in repo.list_lots(req.project_id)
            ]
        finally:
            conn.close()
        return LotPage(items=items[: req.limit])
