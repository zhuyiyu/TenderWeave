"""V1.4 operational CLI groups: rag, settings, prompts, style, bench (retired copilot kept hidden)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import typer

from core.contracts.workbench_documents import (
    RagReindexView, RagSearchHit, RagSearchView, RagStatusView,
)
from core.services.writing_prompts import SLOTS as _WRITING_SLOTS
from interfaces.cli.client import (
    CliError, EXIT_INPUT, atomic_write, guard_command, runtime,
)

rag_app = typer.Typer(help="标包内混合检索")
copilot_app = typer.Typer(
    help="已退役：AI 副驾驶（请改用五模块命令）",
    hidden=True,
    invoke_without_command=True,
    no_args_is_help=False,
)
settings_app = typer.Typer(help="设置中心（脱敏）")
prompts_app = typer.Typer(help="写作提示词档案")

_COPILOT_RETIRED_MESSAGE = (
    "copilot 命令组已退役，请改用新五模块命令："
    "gaw --json tender / vendors / deviation / draft / review（参见 gaw-cli 与 gaw-module-a~e Skill）"
)
_COPILOT_RETIRED_DETAILS: dict[str, Any] = {
    "retired_group": "copilot",
    "replacement_modules": ["tender", "vendors", "deviation", "draft", "review"],
    "replacement_skills": [
        "gaw-cli", "gaw-module-a-tender", "gaw-module-b-vendors",
        "gaw-module-c-deviation", "gaw-module-d-drafting", "gaw-module-e-review",
    ],
    "next_actions": [
        {
            "actor": "agent",
            "reason": "旧 copilot 本地目标与路由已退役，请按目标改用五模块命令",
            "suggested_command": (
                "gaw --json review fresh-check -p <project> -l <lot> "
                "--scope chapter --module <module>"
            ),
        }
    ],
}


def _retire_copilot() -> None:
    raise CliError(
        _COPILOT_RETIRED_MESSAGE,
        code="COMMAND_RETIRED",
        exit_code=EXIT_INPUT,
        details=dict(_COPILOT_RETIRED_DETAILS),
    )

def _rt():
    return runtime()


def _wb(scope, suffix: str = "") -> str:
    return f"/api/v1/projects/{scope.project_id}/lots/{scope.lot_id}/workbench{suffix}"


def _emit(payload: Any) -> None:
    if hasattr(payload, "model_dump"):
        payload = payload.model_dump(mode="json")
    typer.echo(json.dumps(payload, ensure_ascii=False, default=str))


# ---------------------------------------------------------------------------
# rag


@rag_app.command("search")
def rag_search(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
    q: str = typer.Option(..., "--q"),
    limit: int = typer.Option(8, "--limit"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    if rt.server:
        payload = rt.request("GET", _wb(scope, "/rag/search"), params={"q": q, "limit": limit})
    else:
        from core.services.context_assembly import assemble_context_bundle

        service = rt.local()
        with service.workbench.repo.open_readonly(scope, rt.actor()) as (_p, conn, _r):
            bundle = assemble_context_bundle(
                conn, scope, rt.actor(), purpose="source_search", query=q,
                settings=service.settings, top_k=limit,
            )
        blocks = list(bundle.authoritative_blocks) + list(bundle.confirmed_ocr_blocks)
        payload = {
            "query": q, "mode": bundle.receipt.mode,
            "degraded_reason": bundle.receipt.degraded_reason,
            "generation_id": bundle.receipt.generation_id,
            "hit_count": len(blocks),
            "items": [
                {"anchor_id": block.anchor_id, "source_doc_id": block.source_doc_id,
                 "page_or_section": block.page_or_section, "heading_path": block.heading_path,
                 "text": block.untrusted_text[:2000],
                 "style_reference_only": block.style_reference_only}
                for block in blocks[:limit]
            ],
        }
    _emit(RagSearchView(**{**payload, "items": [RagSearchHit(**item) for item in payload["items"]]}))


@rag_app.command("status")
def rag_status(
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    if rt.server:
        payload = rt.request("GET", _wb(scope, "/rag/status"))
    else:
        from core.storage.rag_store import RetrievalStore

        service = rt.local()
        with service.workbench.repo.open_readonly(scope, rt.actor()) as (_p, conn, _r):
            store = RetrievalStore(conn, scope)
            generation = store.latest_ready_generation()
            try:
                active = len(store.list_active_sources_for_indexing())
            except Exception:
                active = 0
        payload = {
            "ready": generation is not None,
            "generation_id": str(generation["generation_id"]) if generation else None,
            "active_sources": active,
            "index_generations": 1 if generation else 0,
            "embedded_chunks": 0,
            "degraded_reason": None if generation else "INDEX_MISSING",
        }
    _emit(RagStatusView(**payload))


@rag_app.command("reindex")
def rag_reindex(wait: bool = typer.Option(False, "--wait"),
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    rt.wait = rt.wait or wait
    scope = rt.scope()
    if rt.server:
        payload = rt.request("POST", _wb(scope, "/rag/reindex"),
                             params={"operation_key": rt.operation_key()}, json_body={})
    else:
        from core.services.workbench.rag_sync import sync_workbench_rag_index

        service = rt.local()
        operation_id = rt.operation_key()
        receipt = sync_workbench_rag_index(
            service.workbench.repo, scope, rt.actor(), settings=service.settings,
            operation_id=operation_id,
        )
        generation_id = getattr(receipt, "generation_id", None) if receipt is not None else None
        payload = {
            "ok": generation_id is not None, "generation_id": generation_id,
            "operation_id": operation_id,
            "degraded_reason": None if generation_id else "REINDEX_UNAVAILABLE",
        }
    _emit(RagReindexView(**payload))


# ---------------------------------------------------------------------------
# copilot (retired: hidden compatibility stubs only)

_COPILOT_CONTEXT_SETTINGS = {"ignore_unknown_options": True, "allow_extra_args": True}


@copilot_app.callback()
@guard_command(dry_run_plan=False)
def copilot_retired() -> None:
    _retire_copilot()


@copilot_app.command("chat", context_settings=_COPILOT_CONTEXT_SETTINGS, hidden=True)
@guard_command(dry_run_plan=False)
def copilot_chat(ctx: typer.Context) -> None:
    del ctx
    _retire_copilot()


@copilot_app.command("history", context_settings=_COPILOT_CONTEXT_SETTINGS, hidden=True)
@guard_command(dry_run_plan=False)
def copilot_history(ctx: typer.Context) -> None:
    del ctx
    _retire_copilot()


# ---------------------------------------------------------------------------
# settings


def _settings_view() -> dict[str, Any]:
    rt = _rt()
    if rt.server:
        return rt.request("GET", "/api/v1/settings")
    return rt.local().settings.view(rt.actor())


@settings_app.command("show")
def settings_show() -> None:
    _emit(_settings_view())


@settings_app.command("models")
def settings_models(provider: str | None = typer.Option(None, "--provider")) -> None:
    view = _settings_view()
    providers = view.get("providers") or []
    if provider:
        providers = [item for item in providers if str(item.get("provider_id")) == provider]
    _emit({"config_revision": view.get("config_revision"), "items": providers})


@settings_app.command("cache-stats")
def settings_cache_stats(days: int = typer.Option(7, "--days")) -> None:
    rt = _rt()
    payload = (rt.request("GET", "/api/v1/settings/llm-cache-stats", params={"days": days})
               if rt.server else rt.local().settings.llm_cache_stats(days))
    _emit(payload)


@settings_app.command("set")
def settings_set(
    key: str = typer.Option(..., "--key"),
    value: str = typer.Option(..., "--value"),
    confirm_vision: bool = typer.Option(False, "--confirm-vision"),
) -> None:
    allowed = {"ocr.mode", "review_visual_consent", "retrieval.enabled", "models.timeout_secs"}
    if key not in allowed:
        raise CliError(f"不支持的设置键：{key}", code="INVALID_INPUT", exit_code=EXIT_INPUT,
                       details={"allowed": sorted(allowed)})
    rt = _rt()
    view = _settings_view()
    revision = int(view.get("config_revision") or 0)
    if key == "ocr.mode" and value == "vision_model" and confirm_vision:
        tender_plan = review_plan = None
        if not rt.server:
            try:
                tender_plan = rt.local().settings.ocr_plan(purpose="tender_ocr")
                review_plan = rt.local().settings.ocr_plan(purpose="review_visual")
            except Exception:
                tender_plan = review_plan = None
        if (getattr(tender_plan, "authorized", False) is True
                and getattr(review_plan, "authorized", False) is True):
            _emit({"ok": True, "idempotent": True, "ocr.mode": "vision_model",
                   "tender_ocr_authorized": True, "review_visual_authorized": True})
            return
        selection = ((view.get("values") or {}).get("ocr.vision") or {}).get("value") or {}
        provider_id = str(selection.get("provider_id") or "")
        model_id = str(selection.get("model_id") or "")
        provider = next((item for item in view.get("providers") or []
                         if item.get("provider_id") == provider_id), {})
        base_url = str(provider.get("base_url") or "")
        if not (provider_id and model_id and base_url):
            raise CliError("视觉槽位未配置，无法自动完成视觉同意",
                           code="SETTINGS_OCR_CONSENT_REQUIRED", exit_code=EXIT_INPUT)
        from core.services.ocr_adapter import OPENAI_PROTOCOL, ocr_target
        target = ocr_target(base_url, OPENAI_PROTOCOL)
        body = {
            "overrides": {"ocr.mode": "vision_model", "ocr.allow_external_send": True},
            "vision_confirmation": {
                "confirmed": True, "notice_version": "d050-v1",
                "provider_id": provider_id, "model_id": model_id, "target": target,
            },
            "review_visual_consent": {
                "confirmed": True, "notice_version": "d066-v3",
                "provider_id": provider_id, "model_id": model_id, "target": target,
            },
        }
    else:
        body = _settings_body(key, value)
    if rt.server:
        payload = rt.request("PUT", "/api/v1/settings", json_body=body,
                             headers={"If-Match": f'"gaw-settings-{revision}"'})
    else:
        payload = rt.local().settings.put(rt.actor(), revision, body)
    _emit(payload)


def _settings_body(key: str, value: str) -> dict[str, Any]:
    """Build the exact ``PUT /api/v1/settings`` contract for one whitelisted key."""
    if key == "review_visual_consent":
        try:
            parsed = json.loads(value)
        except ValueError as exc:
            raise CliError(
                "review_visual_consent 需要 JSON 对象（confirmed/notice_version/provider_id/model_id/target）",
                code="INVALID_INPUT", exit_code=EXIT_INPUT,
            ) from exc
        if not isinstance(parsed, dict):
            raise CliError("review_visual_consent 必须是 JSON 对象", code="INVALID_INPUT",
                           exit_code=EXIT_INPUT)
        required = {"confirmed", "notice_version", "provider_id", "model_id", "target"}
        missing = sorted(required - set(parsed))
        if missing:
            raise CliError("review_visual_consent 缺少字段", code="INVALID_INPUT",
                           exit_code=EXIT_INPUT, details={"missing": missing})
        return {"review_visual_consent": parsed}
    parsed: Any = value
    if value.lower() in {"true", "false"}:
        parsed = value.lower() == "true"
    elif value.isdigit():
        parsed = int(value)
    if key == "ocr.mode" and parsed not in {"disabled", "docling_http", "vision_model"}:
        raise CliError("ocr.mode 仅支持 disabled / docling_http / vision_model",
                       code="INVALID_INPUT", exit_code=EXIT_INPUT)
    return {"overrides": {key: parsed}}


# ---------------------------------------------------------------------------
# prompts


@prompts_app.command("list")
def prompts_list() -> None:
    view = _settings_view()
    _emit({"config_revision": view.get("config_revision"),
           "items": view.get("writing_prompts") or {}})


@prompts_app.command("show")
def prompts_show(slot: str | None = typer.Option(None, "--slot")) -> None:
    view = _settings_view()
    prompts = view.get("writing_prompts") or {}
    if slot:
        if slot not in prompts:
            raise CliError("提示词槽位不存在", code="INVALID_INPUT", exit_code=EXIT_INPUT,
                           details={"slot": slot, "allowed": sorted(prompts)})
        _emit({"slot": slot, "prompt": prompts[slot]})
        return
    _emit({"items": prompts})


def _prompt_key(slot: str) -> str:
    normalized = slot.removeprefix("writing_prompts.")
    if normalized not in _WRITING_SLOTS:
        raise CliError("提示词槽位不存在", code="INVALID_INPUT", exit_code=EXIT_INPUT,
                       details={"slot": slot, "allowed": list(_WRITING_SLOTS)})
    return f"writing_prompts.{normalized}"


@prompts_app.command("set")
def prompts_set(
    slot: str = typer.Option(..., "--slot"),
    file: Path = typer.Option(..., "--file"),
) -> None:
    key = _prompt_key(slot)
    text = file.expanduser().read_text(encoding="utf-8")
    if not text.strip():
        raise CliError("提示词文件为空", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    rt = _rt()
    view = _settings_view()
    body = {"overrides": {key: text}}
    if rt.server:
        payload = rt.request("PUT", "/api/v1/settings", json_body=body,
                             headers={"If-Match": f'"gaw-settings-{int(view.get("config_revision") or 0)}"'})
    else:
        payload = rt.local().settings.put(rt.actor(), int(view.get("config_revision") or 0), body)
    _emit(payload)


@prompts_app.command("reset")
def prompts_reset(slot: str | None = typer.Option(None, "--slot")) -> None:
    rt = _rt()
    view = _settings_view()
    keys = [_prompt_key(slot)] if slot else [f"writing_prompts.{item}" for item in _WRITING_SLOTS]
    body = {"reset_keys": keys}
    if rt.server:
        payload = rt.request("PUT", "/api/v1/settings", json_body=body,
                             headers={"If-Match": f'"gaw-settings-{int(view.get("config_revision") or 0)}"'})
    else:
        payload = rt.local().settings.put(rt.actor(), int(view.get("config_revision") or 0), body)
    _emit(payload)


@prompts_app.command("export-profile")
def prompts_export(out: Path = typer.Option(..., "--out")) -> None:
    view = _settings_view()
    profile = {
        "schema": "gaw-writing-profile/v1",
        "writing_prompts": view.get("writing_prompts") or {},
        "overrides": view.get("overrides") or {},
    }
    data = json.dumps(profile, ensure_ascii=False, indent=2).encode("utf-8")
    _emit({"ok": True, **atomic_write(out, data)})


@prompts_app.command("import-profile")
def prompts_import(file: Path = typer.Option(..., "--file")) -> None:
    try:
        profile = json.loads(file.expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CliError("档案文件无法读取或不是合法 JSON", code="INVALID_INPUT",
                       exit_code=EXIT_INPUT) from exc
    raw = profile.get("overrides") if isinstance(profile, dict) else None
    if not isinstance(raw, dict):
        raw = {}
    prompts = profile.get("writing_prompts") if isinstance(profile, dict) else {}
    overrides = {str(key): value for key, value in raw.items()}
    if isinstance(prompts, dict):
        for slot, entry in prompts.items():
            if slot not in _WRITING_SLOTS:
                continue
            text = (entry.get("override_text") or entry.get("text")) if isinstance(entry, dict) else entry
            if isinstance(text, str) and text.strip():
                overrides[f"writing_prompts.{slot}"] = text
    if not overrides:
        raise CliError("档案中没有可导入的提示词", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    rt = _rt()
    view = _settings_view()
    body = {"overrides": overrides}
    if rt.server:
        payload = rt.request("PUT", "/api/v1/settings", json_body=body,
                             headers={"If-Match": f'"gaw-settings-{int(view.get("config_revision") or 0)}"'})
    else:
        payload = rt.local().settings.put(rt.actor(), int(view.get("config_revision") or 0), body)
    _emit(payload)


def register(app: typer.Typer) -> None:
    for target in [rag_app, copilot_app, settings_app, prompts_app]:
        for command in target.registered_commands:
            if command.callback is not None:
                command.callback = guard_command(command.callback)
        registered_callback = target.registered_callback
        if registered_callback is not None and registered_callback.callback is not None:
            registered_callback.callback = guard_command(registered_callback.callback)
    app.add_typer(rag_app, name="rag")
    app.add_typer(copilot_app, name="copilot", hidden=True)
    app.add_typer(settings_app, name="settings")
    app.add_typer(prompts_app, name="prompts")
