from __future__ import annotations

from core.services.core import CoreService
from core.services.workbench.artifacts import V11Artifacts
from core.services.workbench.repository import WorkbenchRepository
from .normalize import _clean_timeline_data
from .warnings_and_resume import _rollover_open_warnings
from .view_and_patch import _TenderViewPatchMixin
from .ocr_and_prepare import _TenderOcrPrepareMixin
from .batch_runner import _TenderBatchRunnerMixin
from .extract_stage import _TenderExtractStageMixin
from .publish import _TenderPublishMixin
from .ingest_orchestrator import _TenderIngestOrchestratorMixin
from .warnings_and_resume import _TenderWarningsResumeMixin
from .addendum import _TenderAddendumMixin
from .normalize import _TenderNormalizeMixin

class TenderService(_TenderViewPatchMixin, _TenderOcrPrepareMixin, _TenderBatchRunnerMixin, _TenderExtractStageMixin, _TenderPublishMixin, _TenderIngestOrchestratorMixin, _TenderWarningsResumeMixin, _TenderAddendumMixin, _TenderNormalizeMixin):
    def __init__(self, core: CoreService) -> None:
        self.core = core
        self.repo = WorkbenchRepository(core.projects_root, getattr(core, "storage_backend", None))
        self.artifacts = V11Artifacts(core)
        self.clean_timeline = _clean_timeline_data
    _rollover_open_warnings = staticmethod(_rollover_open_warnings)
    _ADDENDUM_NON_SOURCE_QUOTE_KEYS = frozenset({"original_quote", "old_quote", "old_text"})
    _ADDENDUM_SOURCE_QUOTE_ALIAS_KEYS = frozenset({
        "addendum_quote", "new_quote", "new_text",
        "source_quote", "source_text", "excerpt", "addendum_text",
    })
    _ADDENDUM_SCALAR_STR_KEYS = frozenset({
        "change_id", "diff_type", "change_type", "action", "op", "change",
        "target_section_path", "section_path", "target_clause_id",
        "target_clause_no", "new_clause_no", "clause_no", "addendum_no",
        "impact_summary", "note", "target_req_id", "req_id", "target_kind",
        "matched_requirement_id", "source_unit_id",
    })
    _ADDENDUM_ALLOWED_SURFACES = frozenset({"deviation", "draft", "vendor"})
    _ADDENDUM_SURFACE_MAPPING_KEYS = frozenset({"surface", "section_path"})
    _ADDENDUM_CHANGE_TYPE_MAP = {
        "added": "add", "新增": "add", "add": "add",
        "modified": "modify", "修改": "modify", "modify": "modify",
        "revoked": "revoke", "撤销": "revoke", "withdraw": "revoke",
        "withdrawn": "revoke", "deleted": "revoke", "revoke": "revoke",
        "conflict": "conflict", "冲突": "conflict",
        "clarified": "clarify", "澄清": "clarify", "note": "clarify",
    }

