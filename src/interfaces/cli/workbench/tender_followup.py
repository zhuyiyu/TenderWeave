"""Tender addendum, warnings, chapter extraction, resume and verify commands."""
from __future__ import annotations

from typing import Any

import typer

from interfaces.cli.client import EXIT_INPUT, CliError, guard_command

from .apps import tender_app
from .transport import _emit_payload, _resolve_task_payload, _rt, _wb_path

@tender_app.command("addendum-show")
def addendum_show(
    addendum_id: str | None = typer.Option(None, "--addendum-id"),
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    addendum: str | None = typer.Option(None, "--addendum"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    del json_output
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    target = addendum_id or addendum or ""
    if not target:
        raise CliError("请传入 --addendum <ID>", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    if rt.server:
        payload = rt.request("GET", _wb_path(scope, f"/tender/addenda/{target}"))
    else:
        service = rt.local()
        impact = None
        try:
            impact = service.workbench.compute_addendum_impact(scope, rt.actor(), target)
        except Exception:
            impact = None
        resolved_target = str(impact.get("addendum_id") or "") if impact else target
        try:
            payload = service.workbench.addendum(scope, rt.actor(), resolved_target)
        except Exception:
            if impact is None:
                raise
            payload = {"addendum_id": resolved_target, "changes": impact.get("changes") or [],
                       "state": "candidate"}
        if impact is not None:
            payload = {**payload, "impact_id": impact.get("impact_id"),
                       "affected_req_ids": impact.get("affected_req_ids") or [],
                       "affected_deviation_row_ids": impact.get("affected_deviation_row_ids") or [],
                       "affected_module_ids": impact.get("affected_module_ids") or [],
                       "locked_conflicts": impact.get("locked_conflicts") or [],
                       "diff_summary": impact.get("diff_summary") or {},
                       "changes": impact.get("changes") or payload.get("changes") or []}
    _emit_payload(payload)


@tender_app.command("addendum-apply")
def addendum_apply(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    addendum_id: str | None = typer.Option(None, "--addendum-id"),
    targets: list[str] = typer.Option([], "--target"),
    timeline_fields: list[str] = typer.Option([], "--timeline-field"),
    expected_revision: int | None = typer.Option(None, "--expected-revision"),
    expected_baseline_revision: int | None = typer.Option(None, "--expected-baseline-revision"),
    impact_id: str | None = typer.Option(None, "--impact"),
    force_unlock_ids: str | None = typer.Option(None, "--force-unlock-ids"),
    addendum: str | None = typer.Option(None, "--addendum"),
    confirmed_by: str | None = typer.Option(None, "--confirmed-by"),
    wait: bool = typer.Option(False, "--wait"),
) -> None:
    del wait
    from core.models import ActorContext
    from core.services.outbound_http import active_engine
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    actor = rt.actor()
    if active_engine() == "agent":
        by = (confirmed_by or "").strip()
        if not by or by == "local_user":
            aid_hint = addendum_id or addendum or "<ADD-ID>"
            raise CliError("零 API 模式应用补遗须自然人显式确认：请先 addendum-show 核对差异，再传 --confirmed-by <具名自然人>",
                           code="CONFIRMATION_REQUIRED", exit_code=3,
                           details={"reason_code": "CONFIRMATION_REQUIRED", "addendum_id": aid_hint,
                                    "next_actions": [{"action": "addendum_show", "command": f"tw --root {rt.root} --json tender addendum-show -p {scope.project_id} -l {scope.lot_id} --addendum {aid_hint}"}]})
        actor = ActorContext(operator=by, approver=by, actor_type="human", request_id="cli")
    resolved_addendum = addendum_id or addendum
    if not rt.server and (impact_id or force_unlock_ids or (resolved_addendum and not targets and not timeline_fields)):
        force_ids = [item.strip() for item in (force_unlock_ids or "").split(",") if item.strip()]
        payload = rt.local().workbench.apply_addendum_impact(
            scope, actor, impact_id=impact_id, addendum_id=resolved_addendum,
            force_unlock_ids=force_ids, operation_key=rt.operation_key())
        _emit_payload(payload)
        return
    if not resolved_addendum:
        raise CliError("请传入 --addendum <ID> 或 --impact <ID>", code="INVALID_INPUT",
                       exit_code=EXIT_INPUT)
    service = None if rt.server else rt.local()

    def _view() -> dict[str, Any]:
        if rt.server:
            return rt.request("GET", _wb_path(scope, f"/tender/addenda/{resolved_addendum}"))
        return service.workbench.addendum(scope, rt.actor(), resolved_addendum)

    def _tender() -> dict[str, Any]:
        if rt.server:
            return rt.request("GET", _wb_path(scope, "/tender"))
        return service.workbench.tender_view(scope, rt.actor())

    current_view = _view()
    from core.services.workbench.service_parts.addenda import plan_addendum_apply

    plan = plan_addendum_apply(current_view, targets=targets, timeline_fields=timeline_fields)
    if plan["state"] == "no_targets":
        raise CliError(str(plan.get("error") or "指定的补遗变更不存在或已生效"),
                       code="INVALID_INPUT", exit_code=EXIT_INPUT)
    if plan["state"] == "already_effective":
        _emit_payload({**current_view, "already_effective": True, "applied_targets_count": 0,
                       "applied_timeline_fields": []})
        return
    selected_timeline = list(plan.get("timeline_fields") or [])
    tender_view_payload = _tender() if expected_baseline_revision is None else {}
    applied_targets = 0
    applied_timeline: list[str] = []
    base_op = rt.operation_key()
    batches = list(plan.get("batches") or [[]])
    last_payload: dict[str, Any] = dict(current_view)
    for index, batch_targets in enumerate(batches):
        view = _view() if index else current_view
        current_tender = tender_view_payload if index == 0 and tender_view_payload else _tender()
        exp_rev = (expected_revision if expected_revision is not None and index == 0
                   else int(view.get("revision") or 1))
        exp_base = (expected_baseline_revision if expected_baseline_revision is not None and index == 0
                    else int(current_tender.get("baseline_revision")
                             or view.get("baseline_revision") or 0))
        body = {
            "expected_revision": exp_rev,
            "expected_baseline_revision": exp_base,
            "targets": batch_targets,
            "timeline_fields": selected_timeline if index == 0 else [],
            "operation_key": base_op if len(batches) == 1 else f"{base_op}-b{index + 1}",
        }
        if rt.server:
            last_payload = rt.request(
                "POST", _wb_path(scope, f"/tender/addenda/{resolved_addendum}/apply"), json_body=body)
        else:
            from core.contracts.workbench_documents import AddendumApplyBody

            last_payload = service.workbench.apply_addendum(
                scope, actor, resolved_addendum, AddendumApplyBody.model_validate(body))
        applied_targets += len(batch_targets)
        if index == 0:
            applied_timeline = selected_timeline
    _emit_payload({**last_payload, "applied_targets_count": applied_targets,
                   "applied_timeline_fields": applied_timeline})

@tender_app.command("warnings")
def tender_warnings(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    state: str = typer.Option("open", "--state"),
    level: str | None = typer.Option(None, "--level"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    if rt.server:
        params: dict[str, Any] = {"state": state}
        if level:
            params["importance_level"] = level
        payload = rt.request("GET", _wb_path(scope, "/tender/warnings"), params=params)
    else:
        payload = rt.local().workbench.tender.list_warnings(
            scope, rt.actor(), state=state, importance_level=level,
        )
    _emit_payload(payload)


@tender_app.command("warning-resolve")
def tender_warning_resolve(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    warning_id: str = typer.Option(..., "--id"),
    action: str = typer.Option(..., "--action"),
    note: str = typer.Option("", "--note"),
    title: str | None = typer.Option(None, "--title"),
) -> None:
    if action not in {"include", "dismiss"}:
        raise CliError("action 仅支持 include / dismiss", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    body = {"action": action, "note": note, "operation_key": rt.operation_key()}
    if title:
        body["title"] = title
    if rt.server:
        payload = rt.request(
            "POST", _wb_path(scope, f"/tender/warnings/{warning_id}/resolve"), json_body=body,
        )
    else:
        from core.contracts.workbench_documents import TenderWarningResolveBody

        payload = rt.local().workbench.tender.resolve_warning(
            scope, rt.actor(), warning_id,
            TenderWarningResolveBody.model_validate(
                {"action": action, "note": note, "title": title,
                 "operation_key": rt.operation_key()}),
        )
    _emit_payload(payload)


@tender_app.command("extract-chapter")
def tender_extract_chapter(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    chapter_id: str = typer.Option(..., "--chapter-id"),
    wait: bool = typer.Option(False, "--wait"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    rt.wait = rt.wait or wait
    scope = rt.scope()
    body = {"operation_key": rt.operation_key(), "bypass_cache": rt.bypass_cache}
    if rt.server:
        service = None
        payload = rt.request("POST", _wb_path(scope, f"/tender/chapters/{chapter_id}/extract"),
                             json_body=body)
    else:
        service = rt.local()
        payload = service.workbench.tender.extract_chapter(
            scope, rt.actor(), chapter_id, operation_key=rt.operation_key(),
            bypass_cache=rt.bypass_cache,
        )
    payload = _resolve_task_payload(scope, payload, service=service, wait=rt.wait,
                                    default_timeout=900)
    _emit_payload(payload)


@tender_app.command("resume")
def tender_resume(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    checkpoint_id: str | None = typer.Option(None, "--checkpoint-id"),
    wait: bool = typer.Option(False, "--wait"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    rt.wait = rt.wait or wait
    scope = rt.scope()
    body: dict[str, Any] = {"operation_key": rt.operation_key(), "bypass_cache": rt.bypass_cache}
    if checkpoint_id:
        body["checkpoint_id"] = checkpoint_id
    if rt.server:
        service = None
        payload = rt.request("POST", _wb_path(scope, "/tender/resume"), json_body=body)
    else:
        service = rt.local()
        payload = service.workbench.tender.resume_ingest(
            scope, rt.actor(), checkpoint_id=checkpoint_id,
            bypass_cache=rt.bypass_cache, operation_key=rt.operation_key(),
        )
    payload = _resolve_task_payload(scope, payload, service=service, wait=rt.wait,
                                    default_timeout=900,
                                    promote_keys=("checkpoint_id", "source_ref", "source_doc_id",
                                                  "batches", "completed_batches", "total_batches",
                                                  "cumulative_calls"))
    _emit_payload(payload)


@tender_app.command("verify")
@guard_command
def tender_verify(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    del json_output
    rt = _rt()
    scope = rt.scope(project, lot)
    if rt.server:
        raise CliError("tender verify 仅支持 --root 本地模式", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    _emit_payload(rt.local().workbench.verify_tender(scope, rt.actor()))
