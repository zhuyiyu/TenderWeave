"""Project and lot lifecycle entry points."""

from pathlib import Path

from core.models import ActorContext, CreateLot, CreateProject, ListLots, ListProjects, LotPage, LotView, ProjectPage, ProjectView
from core.packs.loader import PackRegistry
from core.storage.business import project_store


class ProjectService:
    def __init__(
        self, projects_root: Path, packs: PackRegistry, *, raw_projects_root: Path | None = None
    ) -> None:
        raw = Path(raw_projects_root).expanduser() if raw_projects_root is not None else Path(projects_root).expanduser()
        self.raw_projects_root = raw if raw.is_absolute() else Path.cwd() / raw
        self.projects_root = Path(projects_root).expanduser().resolve()
        self.packs = packs
        self.store = project_store(
            self.projects_root, packs, raw_projects_root=self.raw_projects_root
        )

    def create_project(self, req: CreateProject, actor: ActorContext) -> ProjectView:
        return self.store.create_project(req, actor)

    def list_projects(self, req: ListProjects, actor: ActorContext) -> ProjectPage:
        return self.store.list_projects(req, actor)

    def create_lot(self, req: CreateLot, actor: ActorContext) -> LotView:
        return self.store.create_lot(req, actor)

    def list_lots(self, req: ListLots, actor: ActorContext) -> LotPage:
        return self.store.list_lots(req, actor)
