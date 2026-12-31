"""CoreService facade: one pure-Python API for all interaction adapters."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from core.model_router import ModelRouterConfig
from core.contracts.workflow import (
    ArtifactView,
    AssetCreate,
    AssetView,
    BatchFillRequest,
    BatchFillResult,
    DecisionRequest,
    PackCatalogItem,
    PackCatalogPage,
    PlaceholderView,
    SubmitTask,
    TaskDecisionReceipt,
    TaskEventPage,
    TaskListQuery,
    TaskQuery,
    TaskView,
    UploadIntent,
    UploadView,
)
from core.models import (
    ActorContext,
    CheckReport,
    CheckRequest,
    ConfirmAddendum,
    CreateLot,
    CreateProject,
    EvidenceView,
    ExportLedger,
    ExportResult,
    LedgerPage,
    LedgerQuery,
    ListLots,
    ListProjects,
    LotPage,
    LotView,
    ProjectPage,
    ProjectView,
    RegisterEvidence,
    RegisterSource,
    RerunPlanView,
    Scope,
    SourceHitPage,
    SourceSearch,
    SourceView,
)
from core.packs.loader import PackRegistry
from core.services.addendum import AddendumService
from core.services.artifacts import ArtifactService
from core.services.assets import AssetService
from core.services.common import load_repo
from core.services.document.service import WorkingDocumentService
from core.services.ledger import LedgerService
from core.services.pack_catalog import PackCatalogService
from core.services.parser import SourceParser
from core.services.placeholders import PlaceholderService
from core.services.project import ProjectService
from core.services.settings import SettingsService
from core.services.source import SourceService
from core.services.tasks import TaskService
from core.services.uploads import UploadService
from core.services.validation import run_checks
from core.security.access import AccessControl
from core.storage.business import configured_backend, postgres_backend, task_store
from core.storage.settings import SettingsRepository


class CoreService:
    def __init__(
        self,
        projects_root: Path | str = "projects",
        packs_dir: Path | str | None = None,
        *,
        model: Any | None = None,
        model_router: ModelRouterConfig | None = None,
    ) -> None:
        raw_root = Path(projects_root).expanduser()
        self.projects_root_raw = raw_root if raw_root.is_absolute() else Path.cwd() / raw_root
        self.projects_root = self.projects_root_raw.resolve()
        self.db_backend = configured_backend()
        self.storage_backend = postgres_backend()
        self.packs = PackRegistry(Path(packs_dir) if packs_dir else None)
        self.model = model
        self.model_router = model_router
        self.access = AccessControl(
            enforce=os.environ.get("GAW_ACL_ENFORCE", "").lower() in {"1", "true", "yes"},
            backend=self.storage_backend,
        )
        self.settings = SettingsService(
            SettingsRepository(
                self.projects_root,
                self.storage_backend,
                raw_projects_root=self.projects_root_raw,
            ),
            self.access,
        )
        self.projects = ProjectService(self.projects_root, self.packs, raw_projects_root=self.projects_root_raw)
        self.sources = SourceService(self.projects_root, settings=self.settings)
        self.ledger = LedgerService(self.projects_root)
        self.addendum = AddendumService(self.projects_root)
        self.tasks = TaskService(
            self.projects_root,
            self.packs,
            store=task_store(self.projects_root, self.storage_backend),
            core=self,
        )
        self.assets = AssetService(self.projects_root)
        self.placeholders = PlaceholderService(self.projects_root)
        self.artifacts = ArtifactService(self.projects_root, self.packs, self.storage_backend, access=self.access)
        self.document = WorkingDocumentService(
            self.projects_root,
            artifacts=self.artifacts,
            access=self.access,
        )
        self.pack_catalog = PackCatalogService(self.packs)
        self.parser = SourceParser()
        self.uploads = UploadService(self.projects_root, self.parser, settings=self.settings)
        from core.services.workbench import WorkbenchService

        self.workbench = WorkbenchService(self)

    # Project / lot -----------------------------------------------------

    def create_project(self, req: CreateProject, actor: ActorContext) -> ProjectView:
        return self.projects.create_project(req, actor)

    def list_projects(self, req: ListProjects, actor: ActorContext) -> ProjectPage:
        return self.projects.list_projects(req, actor)

    def create_lot(self, req: CreateLot, actor: ActorContext) -> LotView:
        return self.projects.create_lot(req, actor)

    def list_lots(self, req: ListLots, actor: ActorContext) -> LotPage:
        return self.projects.list_lots(req, actor)

    # Sources -----------------------------------------------------------

    def register_source(self, req: RegisterSource, actor: ActorContext) -> SourceView:
        return self.sources.register_source(req, actor)

    def list_sources(self, scope: Scope, actor: ActorContext, *, include_history: bool = False) -> list[SourceView]:
        return self.sources.list_sources(scope, actor, include_history=include_history)

    def source_units(self, scope: Scope, source_doc_id: str, actor: ActorContext) -> list[dict]:
        return self.sources.source_units(scope, source_doc_id, actor)

    def search_sources(self, req: SourceSearch, actor: ActorContext) -> SourceHitPage:
        return self.sources.search_sources(req, actor)

    # Ledger / evidence ------------------------------------------------

    def query_ledger(self, req: LedgerQuery, actor: ActorContext) -> LedgerPage:
        return self.ledger.query_ledger(req, actor)

    def register_evidence(self, req: RegisterEvidence, actor: ActorContext) -> EvidenceView:
        return self.ledger.register_evidence(req, actor)

    def export_ledger(self, req: ExportLedger, actor: ActorContext) -> ExportResult:
        return self.ledger.export_ledger(req, actor)

    def evidence_snapshot_at(
        self,
        scope: Scope,
        evidence_id: str,
        revision: int,
        actor: ActorContext | None = None,
    ) -> dict[str, Any] | None:
        actor = actor or ActorContext(operator="local_user")
        _, conn, repo = load_repo(self.projects_root, scope, actor)
        try:
            return repo.evidence_snapshot_at(scope, evidence_id, revision)
        finally:
            conn.close()

    # Checks -----------------------------------------------------------

    def run_checks(self, req: CheckRequest, actor: ActorContext) -> CheckReport:
        _, conn, repo = load_repo(self.projects_root, req.scope, actor)
        try:
            project = repo.get_project()
            pack = self.packs.load(project["pack_id"])
            return run_checks(
                repo,
                repo.paths,
                req.scope,
                pack,
                stage=req.stage,
                item_ids=req.item_ids or None,
            )
        finally:
            conn.close()

    # Addendum / workflow ---------------------------------------------

    def confirm_addendum(self, req: ConfirmAddendum, actor: ActorContext) -> RerunPlanView:
        return self.addendum.confirm_addendum(req, actor)

    # Phase 2 tasks -----------------------------------------------------

    def submit_task(self, scope: Scope, req: SubmitTask, actor: ActorContext) -> TaskView:
        return self.tasks.submit_task(scope, req, actor)

    def get_task(self, req: TaskQuery, actor: ActorContext) -> TaskView:
        return self.tasks.get_task(req, actor)

    def list_tasks(self, req: TaskListQuery, actor: ActorContext) -> list[TaskView]:
        return self.tasks.list_tasks(req, actor)

    def task_events(self, req: TaskQuery, actor: ActorContext) -> TaskEventPage:
        return self.tasks.events(req, actor)

    def decide_task(self, scope: Scope, task_id: str, req: DecisionRequest, actor: ActorContext) -> TaskDecisionReceipt:
        return self.tasks.decide(scope, task_id, req, actor)

    # Phase 2 uploads ----------------------------------------------------

    def create_upload(self, req: UploadIntent, actor: ActorContext) -> UploadView:
        return self.uploads.create_intent(req, actor)

    def ingest_upload(
        self,
        scope: Scope,
        upload_id: str,
        data: bytes,
        actor: ActorContext,
        *,
        source_kind: str = "procurement",
        version_label: str = "上传版本",
        auto_index: bool = True,
        max_upload_bytes: int | None = None,
        max_expanded_bytes: int | None = None,
    ):
        return self.uploads.ingest(
            scope,
            upload_id,
            data,
            actor,
            source_kind=source_kind,
            version_label=version_label,
            auto_index=auto_index,
            max_upload_bytes=max_upload_bytes,
            max_expanded_bytes=max_expanded_bytes,
        )

    def get_upload(self, scope: Scope, upload_id: str, actor: ActorContext) -> UploadView:
        return self.uploads.get(scope, upload_id, actor)

    # Phase 2 assets / placeholders / rewrite / export -------------------

    def create_asset(self, req: AssetCreate, actor: ActorContext) -> AssetView:
        return self.assets.create_asset(req, actor)

    def list_assets(self, scope: Scope, actor: ActorContext, asset_type: str | None = None) -> list[AssetView]:
        return self.assets.list_assets(scope, actor, asset_type=asset_type)

    def archive_asset(self, scope: Scope, asset_id: str, operation_key: str, actor: ActorContext) -> AssetView:
        return self.assets.archive_asset(scope, asset_id, operation_key, actor)

    def scan_placeholders(self, scope: Scope, actor: ActorContext, item_id: str | None = None) -> list[PlaceholderView]:
        return self.placeholders.scan(scope, actor, item_id=item_id)

    def list_placeholders(self, scope: Scope, actor: ActorContext, item_id: str | None = None) -> list[PlaceholderView]:
        return self.placeholders.list(scope, actor, item_id=item_id)

    def batch_fill_placeholders(self, req: BatchFillRequest, actor: ActorContext) -> BatchFillResult:
        return self.placeholders.batch_fill(req, actor)

    def export_docx(
        self,
        scope: Scope,
        run_id: str,
        operation_key: str,
        actor: ActorContext,
        *,
        export_mode: str = "formal",
        title: str = "投标应答文件（审核导出）",
        confirm_open_marks: bool = False,
        expected_marks_revision: int | None = None,
        export_profile_id: str | None = None,
        confirmed_owner_ids: list[str] | None = None,
        vendor_label: str | None = None,
        unlabelled_only: bool = False,
        salutation: str | None = None,
    ) -> ArtifactView:
        return self.artifacts.export_docx(
            scope,
            run_id,
            operation_key,
            actor,
            export_mode=export_mode,
            title=title,
            confirm_open_marks=confirm_open_marks,
            expected_marks_revision=expected_marks_revision,
            export_profile_id=export_profile_id,
            confirmed_owner_ids=confirmed_owner_ids,
            vendor_label=vendor_label,
            unlabelled_only=unlabelled_only,
            salutation=salutation,
        )

    def get_artifact(self, scope: Scope, artifact_id: str, actor: ActorContext) -> ArtifactView:
        return self.artifacts.get_artifact(scope, artifact_id, actor)

    def list_artifacts(self, scope: Scope, actor: ActorContext) -> list[ArtifactView]:
        return self.artifacts.list_artifacts(scope, actor)

    def read_artifact(self, scope: Scope, artifact_id: str, actor: ActorContext) -> bytes:
        return self.artifacts.read_artifact(scope, artifact_id, actor)

    def list_pack_catalog(self) -> PackCatalogPage:
        return self.pack_catalog.list_catalog()

    def get_pack_catalog(self, pack_id: str, version: str | None = None) -> PackCatalogItem:
        return self.pack_catalog.get_catalog_item(pack_id, version)

    # Diagnostics ------------------------------------------------------

    def pack_manifests(self) -> list[dict[str, Any]]:
        return [pack.manifest.model_dump(mode="json") for pack in self.packs.list_packs()]

    # Document previews -------------------------------------------------

    def preview_source_document(
        self, scope: Scope, source_doc_id: str, actor: ActorContext, *, source_version: str | None = None
    ):
        return self.document.build_source(scope, source_doc_id, actor, source_version=source_version)

    def preview_artifact_document(self, scope: Scope, artifact_id: str, actor: ActorContext):
        return self.document.build_artifact(scope, artifact_id, actor)
