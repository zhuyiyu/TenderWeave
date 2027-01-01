"""V1.1 WorkbenchService facade (HTTP/MCP/CLI thin adapters)."""

from __future__ import annotations
from typing import Any
from core.errors import InvalidInputError as InvalidInputError, NotFoundError as NotFoundError
from core.security.desensitize import verify_office_artifact_clean as verify_office_artifact_clean
from core.models import ActorContext, Scope
from core.services.core import CoreService
from core.services.workbench.assembly import AssemblyService
from core.services.workbench.artifacts import V11Artifacts, build_docx as build_docx
from core.services.workbench.dashboard import DashboardService
from core.services.workbench.documents import DeviationService, TenderService, VendorService
from core.services.workbench.overrides import OverrideService
from core.services.workbench.repository import (
    StaleRevisionError as StaleRevisionError,
    WorkbenchRepository,
    digest as digest,
    iso as iso,
    json_dump as json_dump,
    json_load as json_load,
    new_id as new_id,
)
from core.services.workbench.review import ReviewService
from core.services.workbench.check_upload import CheckUploadMixin
from core.services.workbench.llm_client import WorkbenchLLMClient
from core.services.workbench.gaps import GapService
from core.services.workbench.events import SqliteWorkspaceEventBus
from core.services.workbench.service_parts.deviation_export import DeviationExportMixin
from core.services.workbench.service_parts.chapter_import import ChapterImportMixin
from core.services.workbench.service_parts.word_template import WordTemplateMixin
from core.services.workbench.service_parts.editing import EditingMixin
from core.services.workbench.service_parts.document_export import DocumentExportMixin
from core.services.workbench.service_parts.reviews import ReviewsMixin
from core.services.workbench.service_parts.addenda import AddendaMixin
from core.services.workbench.service_parts.check_queue import CheckQueueMixin, _IdempotentReplay as _IdempotentReplay
from core.services.workbench.service_parts.deviation_import import DeviationImportMixin
from core.services.workbench.service_parts.deviation_ops import DeviationOpsMixin
from core.services.workbench.service_parts.export_content import (
    _append_composition_images as _append_composition_images,
    _attachment_bindings as _attachment_bindings,
    _build_reference_docx as _build_reference_docx,
    _export_sanitize_ctx as _export_sanitize_ctx,
    _formal_export_blocks as _formal_export_blocks,
    _sanitize_nested as _sanitize_nested,
    _sanitize_text_value as _sanitize_text_value,
)
from core.services.workbench.service_parts.model_policy import ModelPolicyMixin
from core.services.workbench.service_parts.tasks import TaskEventsMixin
from core.services.workbench.service_parts.tender_ingest import TenderIngestMixin
from core.services.workbench.service_parts.vendor_ops import VendorOpsMixin


class WorkbenchService(
    CheckUploadMixin,
    TaskEventsMixin,
    ModelPolicyMixin,
    CheckQueueMixin,
    TenderIngestMixin,
    AddendaMixin,
    VendorOpsMixin,
    DeviationOpsMixin,
    DeviationImportMixin,
    DeviationExportMixin,
    ChapterImportMixin,
    WordTemplateMixin,
    EditingMixin,
    DocumentExportMixin,
    ReviewsMixin,
):
    def __init__(self, core: CoreService) -> None:
        self.core = core
        self.repo = WorkbenchRepository(core.projects_root, getattr(core, "storage_backend", None))
        self.dashboard = DashboardService(core)
        self.tender = TenderService(core)
        self.vendors = VendorService(core)
        self.deviations = DeviationService(core)
        self.deviation_template = self.deviations.template
        from core.services.workbench.assets import AssetService

        self.assets = AssetService(core)
        self.assembly = AssemblyService(core)
        self.review = ReviewService(core)
        self.overrides = OverrideService(core.projects_root)
        self.artifacts = V11Artifacts(core)
        self.llm = WorkbenchLLMClient(core)
        self.gaps = GapService(core, repo=self.repo)
        from core.services.workbench.harvest import HarvestService
        from core.services.workbench.verify import WorkbenchVerifyService
        from core.services.workbench.rubric_audit import RubricAuditService
        from core.services.workbench.template_packs import TemplatePackService
        from core.services.workbench.docx_assembler import DocxAssemblerService

        self.harvest = HarvestService(core)
        self.events = SqliteWorkspaceEventBus(self.repo)
        self.verify = WorkbenchVerifyService(core, repo=self.repo)
        self.rubric_audit = RubricAuditService(core, repo=self.repo)
        self.template_packs = TemplatePackService(core, repo=self.repo)
        self.assembler = DocxAssemblerService(core, repo=self.repo)
        from core.services.workbench.fresh_review import FreshReviewService
        from core.services.workbench.style_profiles import StyleProfileService

        self.fresh_review = FreshReviewService(core, repo=self.repo)
        self.style_profiles = StyleProfileService(core, repo=self.repo)

    def list_gaps(self, scope: Scope, actor: ActorContext, **kwargs: Any) -> dict[str, Any]:
        return self.gaps.list_gaps(scope, actor, **kwargs)

    def sync_gaps(self, scope: Scope, actor: ActorContext, body: Any) -> dict[str, Any]:
        result = self.gaps.sync_gaps(scope, actor, body)
        self._emit_workspace_event(
            scope, actor, "gaps.updated", "gaps", [], {"created_count": int(result.get("created_count") or 0)}
        )
        return result

    def export_gaps(self, scope: Scope, actor: ActorContext, **kwargs: Any) -> dict[str, Any]:
        return self.gaps.export_gaps(scope, actor, **kwargs)

    def answer_gap(self, scope: Scope, actor: ActorContext, gap_id: str, body: Any) -> dict[str, Any]:
        return self.gaps.answer_gap(scope, actor, gap_id, body)

    def batch_answer_gaps(self, scope: Scope, actor: ActorContext, body: Any) -> dict[str, Any]:
        return self.gaps.batch_answer(scope, actor, body)

    def apply_gap_decisions(self, scope: Scope, actor: ActorContext, body: Any) -> dict[str, Any]:
        return self.gaps.apply_decisions(scope, actor, body)

    def export_decision_sheet(self, scope: Scope, actor: ActorContext, **kwargs: Any) -> dict[str, Any]:
        return self.gaps.export_decision_sheet(scope, actor, **kwargs)

    def apply_gap_decisions_file(
        self, scope: Scope, actor: ActorContext, file_path: Any, *, operation_key: str | None = None
    ) -> dict[str, Any]:
        result = self.gaps.apply_decisions_file(scope, actor, file_path, operation_key=operation_key)
        self._emit_workspace_event(
            scope,
            actor,
            "gaps.updated",
            "gaps",
            list(result.get("applied_gap_ids") or []),
            {"applied_count": len(result.get("applied_gap_ids") or [])},
        )
        return result

    def rollback_gap_apply(self, scope: Scope, actor: ActorContext, event_id: str) -> dict[str, Any]:
        return self.gaps.rollback_gap_apply(scope, actor, event_id)

    def import_edited_deviation(
        self, scope: Scope, actor: ActorContext, *, filename: str, data: bytes
    ) -> dict[str, Any]:
        from core.services.workbench.deviation.confirmation import require_deviation_write_confirmation

        # 局部确认范围只校验实际发生变更的匹配行，范围枚举交由 import_edited_xlsx 按 changed_req_ids 执行。
        record = require_deviation_write_confirmation(self.repo, scope, actor, check_all=False)
        result = self.deviations.import_edited_xlsx(
            scope, actor, filename=filename, data=data, confirmation_id=str(record.get("confirmation_id") or "")
        )
        self._emit_workspace_event(
            scope,
            actor,
            "deviation.updated",
            "deviation",
            list(result.get("locked_row_ids") or []),
            {"changed_count": int(result.get("changed_and_locked_rows") or 0)},
        )
        return result

    def import_edited_module(
        self,
        scope: Scope,
        actor: ActorContext,
        module_id: str,
        *,
        filename: str,
        data: bytes,
        lock_module: bool = False,
    ) -> dict[str, Any]:
        from core.services.workbench.deviation.confirmation import require_answer_write_confirmation

        req_ids = self._module_mapped_req_ids(scope, actor, module_id)
        record = require_answer_write_confirmation(
            self.repo, scope, actor, req_ids=req_ids or None, check_all=not bool(req_ids)
        )
        result = self.assembly.import_edited_module(
            scope, actor, module_id, filename=filename, data=data, lock_module=lock_module,
            confirmation_id=str(record.get("confirmation_id") or ""),
        )
        self._emit_workspace_event(
            scope,
            actor,
            "draft.updated",
            "draft",
            [module_id],
            {"changed_count": int(result.get("changed_and_locked_count") or 0)},
        )
        return result

    def harvest_create_plan(self, scope: Scope, actor: ActorContext, **kwargs: Any) -> dict[str, Any]:
        return self.harvest.create_plan(scope, actor, **kwargs)

    def create_harvest_plan(self, scope: Scope, actor: ActorContext, **kwargs: Any) -> dict[str, Any]:
        return self.harvest.create_plan(scope, actor, **kwargs)

    def harvest_confirm_plan(self, scope: Scope, actor: ActorContext, plan_id: str) -> dict[str, Any]:
        return self.harvest.confirm_plan(scope, actor, plan_id)

    def confirm_harvest_plan(self, scope: Scope, actor: ActorContext, plan_id: str) -> dict[str, Any]:
        return self.harvest.confirm_plan(scope, actor, plan_id)

    def harvest_reject_plan(self, scope: Scope, actor: ActorContext, plan_id: str) -> dict[str, Any]:
        return self.harvest.reject_plan(scope, actor, plan_id)

    def verify_tender(self, scope: Scope, actor: ActorContext) -> dict[str, Any]:
        return self.verify.verify_tender(scope, actor)

    def verify_deviation(self, scope: Scope, actor: ActorContext, **kwargs: Any) -> dict[str, Any]:
        return self.verify.verify_deviation(scope, actor, **kwargs)

    def verify_vendors(self, scope: Scope, actor: ActorContext, **kwargs: Any) -> dict[str, Any]:
        return self.verify.verify_vendors(scope, actor, **kwargs)

    def verify_draft(self, scope: Scope, actor: ActorContext, **kwargs: Any) -> dict[str, Any]:
        return self.verify.verify_draft(scope, actor, **kwargs)

    def audit_rubric_module(self, scope: Scope, actor: ActorContext, module_id: str, **kwargs: Any) -> dict[str, Any]:
        return self.rubric_audit.audit_module(scope, actor, module_id, **kwargs)

    def audit_rubric_core(self, scope: Scope, actor: ActorContext, **kwargs: Any) -> dict[str, Any]:
        return self.rubric_audit.audit_core_modules(scope, actor, **kwargs)

    def get_document_rubric(self, scope: Scope, actor: ActorContext, module_id: str) -> dict[str, Any]:
        return self.rubric_audit.get_module_rubric(scope, actor, module_id)

    def register_template(self, scope: Scope, actor: ActorContext, **kwargs: Any) -> dict[str, Any]:
        return self.template_packs.register_template(scope, actor, **kwargs)

    def plan_template_mappings(self, scope: Scope, actor: ActorContext) -> dict[str, Any]:
        return self.template_packs.plan_mappings(scope, actor)

    def confirm_template_mappings(self, scope: Scope, actor: ActorContext, **kwargs: Any) -> dict[str, Any]:
        return self.template_packs.confirm_mappings(scope, actor, **kwargs)

    def export_chapter_docx(self, scope: Scope, actor: ActorContext, **kwargs: Any) -> dict[str, Any]:
        return self.template_packs.export_chapter_docx(scope, actor, **kwargs)

    def replace_chapter_docx(self, scope: Scope, actor: ActorContext, **kwargs: Any) -> dict[str, Any]:
        return self.template_packs.replace_chapter_docx(scope, actor, **kwargs)

    def assemble_docx(self, scope: Scope, actor: ActorContext, **kwargs: Any) -> dict[str, Any]:
        return self.assembler.assemble(scope, actor, **kwargs)

    def run_fresh_check(self, scope: Scope, actor: ActorContext, **kwargs: Any) -> dict[str, Any]:
        return self.fresh_review.run_fresh_check(scope, actor, **kwargs)

    def get_fresh_review(self, scope: Scope, actor: ActorContext, run_id: str) -> dict[str, Any]:
        return self.fresh_review.get_run(scope, actor, run_id)

    def apply_review_objective_fixes(
        self, scope: Scope, actor: ActorContext, run_id: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        return self.fresh_review.apply_objective_fixes(scope, actor, run_id, body)

    def undo_review_objective_fixes(
        self, scope: Scope, actor: ActorContext, run_id: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        return self.fresh_review.undo_objective_fixes(scope, actor, run_id, body)

    def style_learn_from_bids(self, actor: ActorContext, **kwargs: Any) -> dict[str, Any]:
        return self.style_profiles.learn_from_bids(actor, **kwargs)

    def style_learn_from_bid_paths(self, actor: ActorContext, **kwargs: Any) -> dict[str, Any]:
        return self.style_profiles.learn_from_bid_paths(actor, **kwargs)

    def register_template_local_path(self, scope: Scope, actor: ActorContext, **kwargs: Any) -> dict[str, Any]:
        return self.template_packs.register_template(scope, actor, **kwargs)

    def register_uploaded_template(
        self,
        scope: Scope,
        actor: ActorContext,
        *,
        staged_path: Any,
        kind: str,
        name: str,
        is_workspace_shared: bool = False,
    ) -> dict[str, Any]:
        return self.template_packs.register_uploaded_template(
            scope, actor, staged_path=staged_path, kind=kind, name=name, is_workspace_shared=is_workspace_shared
        )

    def style_learn_from_harvest(self, scope: Scope, actor: ActorContext, **kwargs: Any) -> dict[str, Any]:
        return self.style_profiles.learn_from_harvest(scope, actor, **kwargs)

    def style_confirm_rules(self, actor: ActorContext, **kwargs: Any) -> dict[str, Any]:
        return self.style_profiles.confirm_rules(actor, **kwargs)

    def style_list_profiles(self, **kwargs: Any) -> list[dict[str, Any]]:
        actor = kwargs.pop("actor", None)
        org_id = (
            (getattr(actor, "org_id", None) if actor is not None else None) or kwargs.pop("org_id", None) or "default"
        )
        return self.style_profiles.store.list_profiles(org_id=org_id, **kwargs)

    def style_show_profile(self, profile_id: str, *, org_id: str | None = None, actor: Any = None) -> dict[str, Any]:
        from core.errors import NotFoundError

        effective_org = str((getattr(actor, "org_id", None) if actor is not None else None) or org_id or "default")
        profile = self.style_profiles.store.get_profile(profile_id, org_id=effective_org)
        if profile is None:
            raise NotFoundError("风格档案不存在", field="profile_id")
        return profile

    def style_bind_profile(self, scope: Scope, actor: ActorContext, profile_id: str) -> dict[str, Any]:
        return self.style_profiles.bind_profile(scope, actor, profile_id)

    def style_resolve_effective_rules(
        self, scope: Scope, *, tender_constraints: list[str] | tuple[str, ...] = ()
    ) -> Any:
        return self.style_profiles.resolve_effective_rules(scope, tender_constraints=tender_constraints)

    def style_create_profile(self, actor: ActorContext, *, payload: dict[str, Any]) -> dict[str, Any]:
        return self.style_profiles.create_profile(actor, payload=payload)

    def style_update_profile(self, actor: ActorContext, profile_id: str, *, payload: dict[str, Any]) -> dict[str, Any]:
        return self.style_profiles.update_profile(actor, profile_id, payload=payload)

    def style_delete_profile(self, actor: ActorContext, profile_id: str) -> dict[str, Any]:
        return self.style_profiles.delete_profile(actor, profile_id)

    def style_create_rule(
        self, actor: ActorContext, profile_id: str, rule_id: str, *, payload: dict[str, Any]
    ) -> dict[str, Any]:
        return self.style_profiles.create_rule(actor, profile_id, rule_id, payload=payload)

    def style_update_rule(
        self, actor: ActorContext, profile_id: str, rule_id: str, *, payload: dict[str, Any]
    ) -> dict[str, Any]:
        return self.style_profiles.update_rule(actor, profile_id, rule_id, payload=payload)

    def style_delete_rule(self, actor: ActorContext, profile_id: str, rule_id: str) -> dict[str, Any]:
        return self.style_profiles.delete_rule(actor, profile_id, rule_id)

    def reject_harvest_plan(self, scope: Scope, actor: ActorContext, plan_id: str) -> dict[str, Any]:
        return self.harvest.reject_plan(scope, actor, plan_id)
