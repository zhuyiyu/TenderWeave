from __future__ import annotations

from typing import Any
from core.services.core import CoreService
from core.services.workbench.repository import WorkbenchRepository
from .crud import _DeviationCrudMixin
from .mutations import _DeviationMutationMixin
from .ai_draft import _DeviationDraftMixin
from .ai_draft_batch import _DeviationDraftBatchMixin
from .sync import _DeviationSyncMixin
from .importer import _DeviationImportMixin
from .import_edited import _DeviationImportEditedMixin
from .exporter import _DeviationExportMixin

class DeviationService(_DeviationCrudMixin, _DeviationMutationMixin, _DeviationDraftMixin, _DeviationDraftBatchMixin, _DeviationSyncMixin, _DeviationImportMixin, _DeviationImportEditedMixin, _DeviationExportMixin):
    def __init__(self, core: CoreService) -> None:
        self.core = core
        self.repo = WorkbenchRepository(core.projects_root, getattr(core, "storage_backend", None))
        from core.services.workbench.deviation_template import DeviationTemplateService

        self.template = DeviationTemplateService(core)
        self._last_draft_checkpoint: dict[str, Any] | None = None
