"""V1.4 Wave 3 style CLI: offline distillation and desensitization check."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import typer

from core.models import ActorContext, Scope
from core.security.desensitize import DesensitizationViolation, scanner_for_corpus
from core.style.extractor import (
    StyleEmissionBlocked, StyleExtractionError, StyleExtractor, assert_model_allowed,
    write_report,
)
from interfaces.cli.client import (
    CliError, EXIT_INPUT, EXIT_SECURITY, EXIT_UPSTREAM, guard_command, note_progress, runtime,
)

style_app = typer.Typer(help="V1.4 六维风格提炼与脱敏检查")

_STYLE_PROJECT_ID = "PRJ-STYLE-V14"
_STYLE_LOT_ID = "LOT-01"


def _emit(payload: Any) -> None:
    typer.echo(json.dumps(payload, ensure_ascii=False, default=str))


def _cli(exc: Exception) -> CliError:
    code = str(getattr(exc, "code", "") or "STYLE_OPERATION_FAILED")
    exit_code = EXIT_SECURITY if code in {"DESENSITIZATION_VIOLATION", "BANNED_MODEL"} else EXIT_INPUT
    return CliError(str(getattr(exc, "message", None) or exc), code=code,
                    exit_code=exit_code, details=getattr(exc, "details", {}) or {})


def _style_workspace() -> tuple[Any, Scope, ActorContext]:
    """Isolated local workspace so real model calls land in llm_invocation_logs."""
    rt = runtime()
    service = rt.local()
    actor = rt.actor()
    scope = Scope(project_id=_STYLE_PROJECT_ID, lot_id=_STYLE_LOT_ID)
    if not (Path(rt.root) / _STYLE_PROJECT_ID).is_dir():
        from core.models import CreateProject

        service.create_project(
            CreateProject(project_id=_STYLE_PROJECT_ID, name="V1.4 风格提炼工作区",
                          lot_id=_STYLE_LOT_ID), actor)
    service.settings.initialize()
    return service, scope, actor


class WorkbenchStyleLLM:
    """Real logged adapter over ``WorkbenchLLMClient`` (no template stub)."""

    def __init__(self, service: Any, scope: Scope, actor: ActorContext, *, model_id: str) -> None:
        self._service = service
        self._scope = scope
        self._actor = actor
        self.model_id = model_id

    def _call(self, system: str, user: str, schema: type[Any]) -> Any:
        from core.services.workbench.llm_client import CallContext, ChatMessage

        return self._service.workbench.llm.chat_json_sync(
            "draft_rewrite",
            [ChatMessage("system", system), ChatMessage("user", user)],
            schema,
            context=CallContext(self._scope, self._actor, "style:extract", purpose="regular",
                                task_call_kind="style_distill", thinking="none"),
        )

    def distil(self, system: str, user: str) -> tuple[dict[str, Any], str | None]:
        from pydantic import BaseModel, Field

        class _AbstractionOut(BaseModel):
            methodology: list[str] = Field(default_factory=list)
            skeleton: list[str] = Field(default_factory=list)
            sentence_redlines: list[str] = Field(default_factory=list)
            placeholders: list[str] = Field(default_factory=list)

        result = self._call(system, user, _AbstractionOut)
        return result.value.model_dump(mode="json"), result.invocation.log_id

    def redact(self, text: str) -> str:
        from pydantic import BaseModel, Field

        class _RedactedOut(BaseModel):
            text: str = Field(min_length=1)

        system = ("你是脱敏审校员。删除文本中的真实客户名、项目编号、联系信息、金额与具体年份，"
                  "用中性占位保留全部方法论含义，禁止新增事实。只输出 JSON。")
        result = self._call(system, "<REPORT_TEXT>" + text + "</REPORT_TEXT>", _RedactedOut)
        return str(result.value.text)


def _resolve_llm(requested_model: str | None):
    if runtime().server:
        raise CliError("style extract 仅支持本地离线模式", code="LOCAL_ONLY", exit_code=EXIT_INPUT)
    service, scope, actor = _style_workspace()
    resolved = service.settings.resolve_workbench_model("draft_rewrite")
    model_id = assert_model_allowed(resolved.model_id)
    configured = f"{resolved.provider_id}/{resolved.model_id}"
    if requested_model and requested_model not in {resolved.model_id, configured}:
        raise StyleExtractionError(
            "设置中心 draft_rewrite 槽位未绑定该模型，请先在设置中心切换后再提炼",
            code="MODEL_OVERRIDE_MISMATCH",
            details={"requested": requested_model, "configured": configured},
        )
    note_progress(f"风格提炼模型：{configured}（真实调用并写入 llm_invocation_logs）")
    return WorkbenchStyleLLM(service, scope, actor, model_id=model_id)


@style_app.command("extract")
@guard_command
def style_extract(
    corpus_root: Path = typer.Option(..., "--corpus-root", exists=True, file_okay=False),
    cases: str | None = typer.Option(None, "--cases"),
    model: str | None = typer.Option(None, "--model"),
    out: Path = typer.Option(Path("style-distillation-report.md"), "--out"),
    emit_pack_dir: Path | None = typer.Option(
        Path("packs/bidding/prompts/style_v14"), "--emit-pack-dir"),
    style_version: str = typer.Option("v1.4.0", "--style-version"),
    dry_run: bool = typer.Option(False, "--dry-run"),
) -> None:
    selected = [item.strip() for item in (cases or "").split(",") if item.strip()]
    try:
        extractor = StyleExtractor(corpus_root, cases=selected, style_version=style_version)
        llm = None
        if not dry_run:
            from core.storage.settings import SettingsError

            try:
                llm = _resolve_llm(model)
            except SettingsError as exc:
                raise CliError(
                    "风格提炼模型未配置：请在设置中心为“起草与改写”槽位选择可用模型后重试",
                    code=exc.code, exit_code=EXIT_UPSTREAM, details=exc.details) from exc
        if not extractor.scanner.denylist:
            note_progress("警告：未加载外置 .desensitize-denylist.json，仅执行静态正则层")
        result = extractor.run(llm=llm, generated_at=datetime.now().astimezone().isoformat())
        if not dry_run:
            write_report(out, result.report, extractor.scanner)
            if emit_pack_dir is not None:
                extractor.emit_assets(emit_pack_dir)
    except (DesensitizationViolation, StyleEmissionBlocked, StyleExtractionError) as exc:
        raise _cli(exc) from exc
    _emit({
        "ok": True, "command": "style extract", "style_version": result.style_version,
        "cases": [item.case_id for item in result.signals],
        "out": None if dry_run else str(out), "dry_run": dry_run,
        "pack_dir": None if dry_run or emit_pack_dir is None else str(emit_pack_dir),
        **result.summary(),
    })


@style_app.command("check-clean")
@guard_command
def style_check_clean(
    corpus_root: Path | None = typer.Option(None, "--corpus-root"),
    paths: str = typer.Option(
        "packs/bidding/prompts,src", "--paths"),
) -> None:
    root_list = [Path(item.strip()) for item in paths.split(",") if item.strip()]
    missing = [str(item) for item in root_list if not item.exists()]
    if missing:
        raise CliError("扫描路径不存在", code="INVALID_INPUT", exit_code=EXIT_INPUT,
                       details={"missing": missing})
    scanner = scanner_for_corpus(corpus_root)
    if corpus_root is not None and not scanner.denylist:
        note_progress("警告：校标库未加载动态黑名单，仅执行静态正则层")
    report = scanner.scan_paths(root_list)
    if not report.clean:
        raise CliError("发现未脱敏内容", code="DESENSITIZATION_VIOLATION",
                       exit_code=EXIT_SECURITY, details=report.to_dict())
    _emit({"ok": True, "command": "style check-clean", **report.to_dict(),
           "denylist_loaded": bool(scanner.denylist)})



@style_app.command("learn")
@guard_command
def style_learn(
    from_bids: list[Path] = typer.Option(..., "--from-bids"),
    layer: str = typer.Option("personal_base", "--layer"),
    industry: str = typer.Option("", "--industry"),
    profile: str | None = typer.Option(None, "--profile"),
    dry_run: bool = typer.Option(False, "--dry-run"),
) -> None:
    rt = runtime()
    actor = rt.actor()
    payload = rt.local().workbench.style_learn_from_bid_paths(
        actor, inputs=list(from_bids), layer=layer, industry_tag=industry,
        profile_id=profile, org_id=getattr(actor, "org_id", "default"), dry_run=dry_run)
    _emit(payload)


@style_app.command("list")
@guard_command
def style_list(
    layer: str | None = typer.Option(None, "--layer"),
    status: str | None = typer.Option(None, "--status"),
) -> None:
    rt = runtime()
    payload = {"items": rt.local().workbench.style_list_profiles(
        layer=layer, status=status, actor=rt.actor())}
    _emit(payload)


@style_app.command("show")
@guard_command
def style_show(profile: str = typer.Option(..., "--profile")) -> None:
    rt = runtime()
    _emit(rt.local().workbench.style_show_profile(profile, actor=rt.actor()))


@style_app.command("confirm")
@guard_command
def style_confirm(
    profile: str = typer.Option(..., "--profile"),
    rule_ids: str = typer.Option(..., "--rule-ids"),
    reject_rule_ids: str = typer.Option("", "--reject-rule-ids"),
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
) -> None:
    rt = runtime()
    approve = [item.strip() for item in rule_ids.split(",") if item.strip()]
    reject = [item.strip() for item in reject_rule_ids.split(",") if item.strip()]
    scope = rt.scope(project, lot) if project else None
    payload = rt.local().workbench.style_confirm_rules(
        rt.actor(), profile_id=profile, approve_rule_ids=approve,
        reject_rule_ids=reject, scope=scope)
    _emit(payload)


@style_app.command("bind")
@guard_command
def style_bind(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    profile: str = typer.Option(..., "--profile"),
) -> None:
    rt = runtime()
    scope = rt.scope(project, lot)
    payload = rt.local().workbench.style_bind_profile(scope, rt.actor(), profile)
    _emit(payload)


def register(app: typer.Typer) -> None:
    remaining = []
    for group in app.registered_groups:
        if getattr(group, "name", None) == "style":
            continue
        remaining.append(group)
    app.registered_groups = remaining  # type: ignore[misc]
    app.add_typer(style_app, name="style")


__all__ = ["style_app", "register"]
