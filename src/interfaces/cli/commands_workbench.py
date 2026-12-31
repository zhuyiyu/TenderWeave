"""V1.4 workbench CLI commands (``--server`` HTTP or isolated ``--root``)."""

from __future__ import annotations

import json as json
import time as time

import typer

from interfaces.cli.client import guard_command

from interfaces.cli.workbench.apps import (
    assets_app, assembly_app, auth_app, deviation_app, draft_app, gaps_app, outline_app,
    review_app, tender_app, vendors_app,
)
from interfaces.cli.workbench.transport import (
    _TERMINAL_STATES as _TERMINAL_STATES, _artifact_id as _artifact_id, _dry_run as _dry_run,
    _emit_payload as _emit_payload, _local_export_bytes as _local_export_bytes,
    _local_task_view as _local_task_view, _out as _out, _read_file as _read_file,
    _resolve_task_payload as _resolve_task_payload, _rt as _rt,
    _server_export_bytes as _server_export_bytes, _wait_local_task as _wait_local_task,
    _wb_path as _wb_path, _write_export as _write_export,
)
from interfaces.cli.workbench.auth import (
    auth_logout as auth_logout, auth_status as auth_status, login_session as login_session,
    sys_stdin_line as sys_stdin_line,
)
from interfaces.cli.workbench.tender import (
    _find_server_requirement as _find_server_requirement,
    _server_patch_requirement as _server_patch_requirement, tender_ingest as tender_ingest,
    tender_intake as tender_intake, tender_list as tender_list, tender_patch as tender_patch,
    tender_timeline as tender_timeline, tender_view as tender_view,
)
from interfaces.cli.workbench.tender_followup import (
    addendum_apply as addendum_apply, addendum_show as addendum_show,
    tender_extract_chapter as tender_extract_chapter, tender_resume as tender_resume,
    tender_verify as tender_verify, tender_warning_resolve as tender_warning_resolve,
    tender_warnings as tender_warnings,
)
from interfaces.cli.workbench.project import _register_project_v14
from interfaces.cli.workbench.vendors import (
    _resolve_export_pack_scope as _resolve_export_pack_scope,
    vendors_assign as vendors_assign, vendors_audit_batch as vendors_audit_batch,
    vendors_create as vendors_create, vendors_export_pack as vendors_export_pack,
    vendors_export_tracker as vendors_export_tracker, vendors_fill_letters as vendors_fill_letters,
    vendors_list as vendors_list, vendors_reconcile as vendors_reconcile,
    vendors_upload_return as vendors_upload_return, vendors_verify as vendors_verify,
    vendors_verify_report as vendors_verify_report,
)
from interfaces.cli.workbench.deviation import (
    _accepted_kwargs as _accepted_kwargs, _deviation_domain as _deviation_domain,
    _deviation_view as _deviation_view, _xlsx_only_header as _xlsx_only_header,
    deviation_confirm as deviation_confirm, deviation_draft as deviation_draft,
    deviation_export_xlsx as deviation_export_xlsx, deviation_frame as deviation_frame,
    deviation_import_edited as deviation_import_edited, deviation_list as deviation_list,
    deviation_sync_vendors as deviation_sync_vendors, deviation_template_show as deviation_template_show,
    deviation_update as deviation_update, deviation_verify as deviation_verify,
)
from interfaces.cli.workbench.outline import (
    _outline_revision as _outline_revision, outline_adopt as outline_adopt,
    outline_generate as outline_generate, outline_lock as outline_lock,
    outline_patch as outline_patch, outline_show as outline_show,
)
from interfaces.cli.workbench.assembly import (
    assembly_build as assembly_build, assembly_compose as assembly_compose,
    assembly_export_docx as assembly_export_docx,
)
from interfaces.cli.workbench.draft import (
    _CHAPTER_APPLY_FIELDS as _CHAPTER_APPLY_FIELDS,
    _apply_with_replace_confirm as _apply_with_replace_confirm,
    _challenge_from_error as _challenge_from_error,
    _chapter_apply_body as _chapter_apply_body,
    _draft_body as _draft_body,
    _extract_rewrite_suggestion as _extract_rewrite_suggestion,
    _run_draft as _run_draft, _validate_replace_reason as _validate_replace_reason,
    draft_chapter as draft_chapter, draft_commercial as draft_commercial,
    draft_import_edited as draft_import_edited, draft_p2p as draft_p2p,
    draft_rewrite as draft_rewrite, draft_show as draft_show,
)
from interfaces.cli.workbench.draft_delivery import (
    draft_assemble as draft_assemble, draft_audit_rubric as draft_audit_rubric,
    draft_export_chapter as draft_export_chapter, draft_pdf_book as draft_pdf_book,
    draft_replace_chapter as draft_replace_chapter, draft_tech_proof as draft_tech_proof,
    draft_verify as draft_verify,
)
from interfaces.cli.workbench.review import (
    _review_baseline as _review_baseline, _review_flags as _review_flags,
    _review_report as _review_report, _review_report_id as _review_report_id,
    review_diff as review_diff, review_export_checklist as review_export_checklist,
    review_fresh_check as review_fresh_check, review_report as review_report,
    review_resume as review_resume, review_run as review_run,
    review_sanitize_docx as review_sanitize_docx, review_scoped_audit as review_scoped_audit,
    review_upload as review_upload,
)
from interfaces.cli.workbench.gaps import (
    _gaps_list_payload as _gaps_list_payload, _load_decisions_file as _load_decisions_file,
    gaps_answer as gaps_answer, gaps_apply as gaps_apply, gaps_export as gaps_export,
    gaps_list as gaps_list, gaps_sync as gaps_sync,
)
from interfaces.cli.workbench.assets import (
    assets_add as assets_add, assets_audit_reuse as assets_audit_reuse,
    assets_bind as assets_bind, assets_list as assets_list,
)


def _guard_all(apps: list[typer.Typer]) -> None:
    for target in apps:
        for command in target.registered_commands:
            callback = command.callback
            if callback is not None and not getattr(callback, "__gaw_guarded__", False):
                command.callback = guard_command(callback)


_guard_all([auth_app])


def register(app: typer.Typer, *, project_app: typer.Typer | None = None,
             auth: typer.Typer | None = None) -> None:
    """Mount the V1.4 command groups on the root Typer application."""
    _guard_all([tender_app, vendors_app, deviation_app, outline_app, draft_app,
                assembly_app, review_app, gaps_app, assets_app])
    app.add_typer(tender_app, name="tender")
    app.add_typer(vendors_app, name="vendors")
    app.add_typer(deviation_app, name="deviation")
    app.add_typer(outline_app, name="outline")
    app.add_typer(draft_app, name="draft")
    app.add_typer(assembly_app, name="assembly")
    app.add_typer(review_app, name="review")
    app.add_typer(gaps_app, name="gaps")
    app.add_typer(assets_app, name="assets")
    if project_app is not None:
        _register_project_v14(project_app)
    if auth is not None:
        for command in auth_app.registered_commands:
            auth.registered_commands.append(command)
