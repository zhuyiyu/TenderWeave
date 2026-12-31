"""Typer + Rich CLI (thin adapter over CoreService)."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import typer
from rich.console import Console

from core.contracts.receipt import EXIT_VERIFY_FAILED, QUALITY_FAIL
from core.errors import InvalidInputError
from core.models_phase2 import DecisionRequest, SubmitTask, TaskQuery
from core.models import (
    ActorContext,
    CheckRequest,
    CreateLot,
    CreateProject,
    ListLots,
    ListProjects,
    RegisterSource,
    Scope,
    SourceSearch,
)
from core.packs.loader import PackRegistry
from core.services.core import CoreService
from core.services.pack_catalog import PackCatalogService
from interfaces.cli import commands_ops, commands_style, commands_templates, commands_workbench
from interfaces.cli.client import (
    CliGroup, configure as configure_cli, emit as emit_result, guard_command as guard_cli_command,
    runtime as cli_runtime,
)

LEGACY_CLI_NAME = "general-agent-workflow"
LEGACY_HELP = "通用可验证 Agent 工作流 CLI（gaw 兼容入口）"
TW_BRAND = "织标工作台 · TenderWeave"
TW_HELP = "织标工作台 · TenderWeave CLI（兼容 gaw 命令）"


def _program_name(ctx: typer.Context | None = None) -> str:
    candidate = ""
    if ctx is not None:
        candidate = str(ctx.find_root().info_name or "").strip()
    if not candidate and sys.argv:
        candidate = str(sys.argv[0])
    name = os.path.basename(candidate.replace("\\", "/")).strip().casefold()
    if name.endswith(".exe"):
        name = name[:-4]
    return name


def _is_tw_invocation(ctx: typer.Context | None = None) -> bool:
    return _program_name(ctx) == "tw"


def _help_text(ctx: typer.Context | None = None) -> str:
    return TW_HELP if _is_tw_invocation(ctx) else LEGACY_HELP


class BrandCliGroup(CliGroup):
    def format_help(self, ctx: Any, formatter: Any) -> None:
        self.help = _help_text(ctx)
        super().format_help(ctx, formatter)


app = typer.Typer(
    cls=BrandCliGroup, add_completion=False, help=LEGACY_HELP
)
project_app = typer.Typer(help="项目与标包")
lot_app = typer.Typer(help="标包管理")
source_app = typer.Typer(help="资料登记与检索")
app.add_typer(project_app, name="project")
app.add_typer(lot_app, name="lot")
app.add_typer(source_app, name="source")
task_app = typer.Typer(help="Phase 2 持久任务")
pack_app = typer.Typer(help="Domain Pack 安全目录")
auth_app = typer.Typer(help="自然人登录与会话运维")
workbench_app = typer.Typer(help="V1.1 五工作区与任务")
app.add_typer(workbench_app, name="workbench")
app.add_typer(task_app, name="task")
app.add_typer(pack_app, name="pack")
app.add_typer(auth_app, name="auth")

console = Console()
STATE: dict[str, Any] = {}


def _actor() -> ActorContext:
    operator = STATE.get("operator", "local_user")
    return ActorContext(
        operator=operator,
        approver=STATE.get("approver") or operator,
        actor_type="human",
        request_id="cli",
    )


def _service() -> CoreService:
    model = None
    if STATE.get("offline_fixture"):
        from core.fixture_model import build_fixture_model

        model = build_fixture_model()
    return CoreService(
        projects_root=Path(STATE["root"]),
        packs_dir=Path(STATE["packs"]) if STATE.get("packs") else None,
        model=model,
    )


def command(func: Any) -> Any:
    return guard_cli_command(func)


def _emit(payload: Any) -> None:
    emit_result(payload)


actions_app = typer.Typer(help="ActionRegistry Pi Tool Manifest 元数据")
app.add_typer(actions_app, name="actions")


@actions_app.command("manifest")
@command
def actions_manifest(json_output: bool = typer.Option(False, "--json")) -> None:
    if json_output:
        STATE["json_output"] = True
    from core.actions import global_registry

    registry = global_registry()
    payload = {
        "ok": True,
        "actions": registry.export_pi_tool_manifest(),
        "cli": registry.project_cli_metadata(),
        "openapi_extensions": registry.project_openapi_extensions(),
    }
    _emit(payload)


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    root: Path = typer.Option(
        Path(os.environ.get("GAW_WORKSPACE_ROOT", "projects")), "--root",
        help="隔离运行数据根目录（本地模式）",
    ),
    packs: Path | None = typer.Option(None, "--packs", help="Domain Packs 目录"),
    server: str | None = typer.Option(
        None, "--server", help="服务端地址（或 GAW_SERVER_URL），与 --root 二选一"
    ),
    token_file: Path | None = typer.Option(None, "--token-file", help="0600 服务令牌文件"),
    session_file: Path | None = typer.Option(None, "--session-file", help="CLI 人类会话文件"),
    as_human: bool = typer.Option(False, "--as-human", help="强制使用人类登录会话"),
    wait: bool = typer.Option(False, "--wait", help="等待异步任务到终态"),
    timeout: int = typer.Option(0, "--timeout", help="等待超时秒数（0=按命令自适应）"),
    idempotency_key: str | None = typer.Option(None, "--idempotency-key"),
    bypass_cache: bool = typer.Option(False, "--bypass-cache", help="跳过 L2 结果缓存"),
    out: Path | None = typer.Option(None, "--out", help="导出文件原子落盘路径"),
    operator: str = typer.Option("local_user", "--operator"),
    approver: str | None = typer.Option(None, "--approver"),
    json_output: bool = typer.Option(False, "--json", help="结构化 JSON 输出"),
    summary: bool = typer.Option(False, "--summary", help="折叠大数组并保留门禁摘要"),
    fields: str | None = typer.Option(None, "--fields", help="顶层/一层点路径字段投影，逗号分隔"),
    dry_run: bool = typer.Option(False, "--dry-run", help="写命令预演，不提交数据库或磁盘"),
    offline_fixture: bool = typer.Option(
        False, "--offline-fixture", help="使用教学夹具模型（离线确定性演示）"
    ),
    version: bool = typer.Option(False, "--version", is_eager=True, help="显示版本并退出"),
) -> None:
    if version:
        from importlib.metadata import PackageNotFoundError, version as package_version

        installed = ""
        source_pyproject = Path(__file__).resolve().parents[3] / "pyproject.toml"
        if source_pyproject.is_file():
            try:
                import tomllib

                installed = str(tomllib.loads(source_pyproject.read_text(encoding="utf-8"))["project"]["version"])
            except Exception:
                installed = ""
        if not installed:
            try:
                installed = package_version("general-agent-workflow")
            except PackageNotFoundError:
                installed = "1.0.0"
        if _is_tw_invocation(ctx):
            console.print(f"{TW_BRAND} {installed}")
        else:
            console.print(f"{LEGACY_CLI_NAME} {installed}")
        raise typer.Exit()
    if ctx.invoked_subcommand is None:
        console.print(ctx.get_help())
        raise typer.Exit()
    resolved_server = (
        (server or "").strip()
        or os.environ.get("GAW_SERVER_URL", "").strip()
        or os.environ.get("GAW_SERVER", "").strip()
        or None
    )
    if timeout < 0:
        raise typer.BadParameter("--timeout 不能为负数", param_hint="--timeout")
    from interfaces.cli.envelope import configure_envelope, validate_fields
    if fields:
        try:
            validate_fields(fields)
        except InvalidInputError as exc:
            raise typer.BadParameter(str(exc), param_hint="--fields") from exc
    configure_envelope(summary=summary, fields=fields, dry_run=dry_run)
    STATE.update(
        root=str(root),
        packs=str(packs) if packs else None,
        operator=operator,
        approver=approver,
        json_output=json_output,
        summary=summary,
        fields=fields,
        dry_run=dry_run,
        offline_fixture=offline_fixture,
        server=resolved_server,
    )
    context = configure_cli(
        root=root, server=resolved_server, token_file=token_file, session_file=session_file,
        as_human=as_human, json_output=json_output, wait=wait, timeout=timeout,
        idempotency_key=idempotency_key, bypass_cache=bypass_cache, out=out,
        operator=operator, approver=approver, offline_fixture=offline_fixture,
    )
    context.reset()


# ---------------------------------------------------------------------------
# project / lot


@project_app.command("create")
@guard_cli_command
def project_create(
    name: str = typer.Argument(...),
    project_id: str | None = typer.Option(None, "--project-id"),
    lot_id: str = typer.Option("LOT-01", "--lot", "-l"),
    lot_name: str = typer.Option("默认标包", "--lot-name"),
    pack: str = typer.Option("bidding", "--pack"),
) -> None:
    if not project_id:
        import uuid

        project_id = f"PRJ-{uuid.uuid4().hex[:8].upper()}"
    rt = cli_runtime()
    if rt.server:
        payload = rt.request("POST", "/api/v1/projects", json_body={
            "project_id": project_id, "name": name, "pack_id": pack,
            "lot_id": lot_id, "lot_name": lot_name,
        })
        _emit(payload)
        return
    view = _service().create_project(
        CreateProject(project_id=project_id, name=name, pack_id=pack, lot_id=lot_id,
                      lot_name=lot_name),
        _actor(),
    )
    _emit(view)


@project_app.command("list")
@guard_cli_command
def project_list(
    limit: int = typer.Option(100, "--limit", min=1, max=500),
) -> None:
    rt = cli_runtime()
    if rt.server:
        _emit(rt.request("GET", "/api/v1/projects", params={"limit": limit}))
        return
    _emit(_service().list_projects(ListProjects(limit=limit), _actor()))


@lot_app.command("create")
@guard_cli_command
def lot_create(
    project_id: str = typer.Option(..., "--project", "-p"),
    lot_id: str = typer.Option(..., "--lot-id"),
    name: str = typer.Option(..., "--name"),
    bid_deadline: str | None = typer.Option(None, "--bid-deadline", help="YYYY-MM-DD"),
) -> None:
    ext = {"bid_deadline": bid_deadline} if bid_deadline else {}
    from interfaces.cli.envelope import dry_run_enabled
    if dry_run_enabled():
        _emit({"ok": True, "dry_run": True,
               "planned_changes": [{"action": "lot.create", "project_id": project_id,
                                    "lot_id": lot_id, "name": name}]})
        return
    rt = cli_runtime()
    if rt.server:
        if bid_deadline:
            sys.stderr.write("提示：--bid-deadline 需在创建后通过工作台截止时间接口设置\n")
            sys.stderr.flush()
        _emit(rt.request("POST", f"/api/v1/projects/{project_id}/lots",
                         json_body={"lot_id": lot_id, "name": name}))
        return
    _emit(
        _service().create_lot(
            CreateLot(project_id=project_id, lot_id=lot_id, name=name, ext_json=ext),
            _actor(),
        )
    )


@lot_app.command("list")
@guard_cli_command
def lot_list(project_id: str = typer.Option(..., "--project", "-p")) -> None:
    rt = cli_runtime()
    if rt.server:
        _emit(rt.request("GET", f"/api/v1/projects/{project_id}/lots"))
        return
    _emit(_service().list_lots(ListLots(project_id=project_id), _actor()))


# ---------------------------------------------------------------------------
# source / ledger / evidence


@source_app.command("register")
@command
def source_register(
    project_id: str = typer.Option(..., "--project"),
    lot_id: str = typer.Option(..., "--lot"),
    path: str = typer.Option(..., "--path", help="01_originals/<lot>/ 内相对路径"),
    source_doc_id: str = typer.Option(..., "--doc-id"),
    source_key: str = typer.Option(..., "--source-key"),
    version: int = typer.Option(1, "--version"),
    label: str = typer.Option("v1.0", "--label"),
    kind: str = typer.Option("procurement", "--kind"),
    origin: str = typer.Option("local", "--origin"),
    role: str = typer.Option("official_rfp", "--role"),
    page_count: int | None = typer.Option(None, "--page-count", help="应发总页数"),
    missing_pages: str = typer.Option("", "--missing-pages", help="缺失页码，逗号分隔，如 2"),
    parse_status: str = typer.Option("parsed", "--parse-status"),
    operation_key: str = typer.Option(..., "--operation-key"),
) -> None:
    ext = {
        "role": role,
        "parse_status": parse_status,
        "page_count_expected": page_count,
        "missing_pages": [
            int(value) for value in missing_pages.split(",") if value.strip().isdigit()
        ],
    }
    view = _service().register_source(
        RegisterSource(
            scope=Scope(project_id=project_id, lot_id=lot_id),
            operation_key=operation_key,
            source_doc_id=source_doc_id,
            source_key=source_key,
            version=version,
            version_label=label,
            source_kind=kind,  # type: ignore[arg-type]
            relative_path=path,
            origin_label=origin,
            ext_json={key: value for key, value in ext.items() if value is not None},
        ),
        _actor(),
    )
    _emit(view)


@source_app.command("search")
@command
def source_search(
    query: str = typer.Argument(...),
    project_id: str = typer.Option(..., "--project"),
    lot_id: str = typer.Option(..., "--lot"),
    limit: int = typer.Option(20, "--limit"),
) -> None:
    _emit(
        _service().search_sources(
            SourceSearch(
                scope=Scope(project_id=project_id, lot_id=lot_id), query=query, limit=limit
            ),
            _actor(),
        )
    )


@app.command("check")
@command
def check(
    project_id: str = typer.Option(..., "--project"),
    lot_id: str = typer.Option(..., "--lot"),
    stage: int | None = typer.Option(None, "--stage"),
) -> None:
    report = _service().run_checks(
        CheckRequest(scope=Scope(project_id=project_id, lot_id=lot_id), stage=stage), _actor()
    )
    if hasattr(report, "model_dump"):
        payload = report.model_dump(mode="json")
    elif isinstance(report, dict):
        payload = dict(report)
    else:
        payload = {"result": report}
    if getattr(report, "blocker_count", 0):
        payload.update({"ok": False, "exit_code": EXIT_VERIFY_FAILED, "quality_gate": QUALITY_FAIL})
    _emit(payload)


# ---------------------------------------------------------------------------
# Phase 2 tasks / packs / service


@task_app.command("submit")
@command
def task_submit(
    project_id: str = typer.Option(..., "--project"),
    lot_id: str = typer.Option(..., "--lot"),
    kind: str = typer.Option("start", "--kind"),
    operation_key: str = typer.Option(..., "--operation-key"),
    plan_id: str | None = typer.Option(None, "--plan-id"),
    export_profile_id: str | None = typer.Option(None, "--export-profile-id"),
    source_run_id: str | None = typer.Option(None, "--source-run-id"),
    source_revision: int | None = typer.Option(None, "--source-revision"),
) -> None:
    view = _service().submit_task(
        Scope(project_id=project_id, lot_id=lot_id),
        SubmitTask(
            kind=kind,  # type: ignore[arg-type]
            operation_key=operation_key,
            plan_id=plan_id,
            export_profile_id=export_profile_id,
            source_run_id=source_run_id,
            source_revision=source_revision,
        ),
        _actor(),
    )
    _emit(view)


@task_app.command("status")
@command
def task_status(
    project_id: str = typer.Option(..., "--project"),
    lot_id: str = typer.Option(..., "--lot"),
    task_id: str = typer.Option(..., "--task-id"),
) -> None:
    _emit(
        _service().get_task(
            TaskQuery(scope=Scope(project_id=project_id, lot_id=lot_id), task_id=task_id),
            _actor(),
        )
    )


@task_app.command("decision")
@command
def task_decision(
    project_id: str = typer.Option(..., "--project"),
    lot_id: str = typer.Option(..., "--lot"),
    task_id: str = typer.Option(..., "--task-id"),
    checkpoint_id: str = typer.Option(..., "--checkpoint-id"),
    expected_revision: int = typer.Option(..., "--expected-revision"),
    action: str = typer.Option(..., "--action"),
    operation_key: str = typer.Option(..., "--operation-key"),
    reason: str = typer.Option("", "--reason"),
    return_stage: int | None = typer.Option(None, "--return-stage"),
) -> None:
    _emit(
        _service().decide_task(
            Scope(project_id=project_id, lot_id=lot_id),
            task_id,
            DecisionRequest(
                checkpoint_id=checkpoint_id,
                expected_revision=expected_revision,
                operation_key=operation_key,
                action=action,  # type: ignore[arg-type]
                reason=reason,
                return_stage=return_stage,
            ),
            _actor(),
        )
    )


@workbench_app.command("get")
@command
def workbench_get(
    project_id: str = typer.Option(..., "--project"),
    lot_id: str = typer.Option(..., "--lot"),
) -> None:
    _emit(_service().workbench.view(Scope(project_id=project_id, lot_id=lot_id), _actor()))


@workbench_app.command("dashboard")
@command
def workbench_dashboard(limit: int = typer.Option(20, "--limit")) -> None:
    _emit(_service().workbench.list_dashboard(_actor(), limit=min(max(limit, 1), 50)))


@workbench_app.command("task")
@command
def workbench_task(
    project_id: str = typer.Option(..., "--project"),
    lot_id: str = typer.Option(..., "--lot"),
    task_id: str = typer.Option(..., "--task-id"),
) -> None:
    _emit(_service().workbench.get_task(Scope(project_id=project_id, lot_id=lot_id), _actor(), task_id))


@pack_app.command("list")
@guard_cli_command(dry_run_plan=False)
def pack_list() -> None:
    packs_dir = Path(STATE["packs"]) if STATE.get("packs") else None
    _emit(PackCatalogService(PackRegistry(packs_dir)).list_catalog())


@pack_app.command("describe")
@guard_cli_command(dry_run_plan=False)
def pack_describe(
    pack_id: str = typer.Argument(...),
    version: str | None = typer.Option(None, "--version"),
) -> None:
    packs_dir = Path(STATE["packs"]) if STATE.get("packs") else None
    _emit(PackCatalogService(PackRegistry(packs_dir)).get_catalog_item(pack_id, version))


@auth_app.command("hash-password")
@command
def auth_hash_password(
    from_stdin: bool = typer.Option(False, "--stdin", help="从标准输入读取凭据"),
) -> None:
    from interfaces.api.auth import hash_password

    if from_stdin:
        value = sys.stdin.readline(1026).removesuffix("\n").removesuffix("\r")
    else:
        value = typer.prompt("登录密码", hide_input=True, confirmation_prompt=True)
    if not value or len(value.encode()) > 1024:
        raise InvalidInputError("密码不能为空或超过 1024 字节")
    typer.echo(hash_password(value))


@auth_app.command("revoke-sessions")
@command
def auth_revoke_sessions(
    subject: str | None = typer.Option(None, "--subject", help="仅吊销指定主体的会话"),
    db: Path | None = typer.Option(None, "--db", help="会话数据库路径"),
) -> None:
    from interfaces.api.auth import SqliteSessionStore

    configured_db = os.environ.get("GAW_SESSION_DB_PATH")
    workspace = Path(os.environ.get("GAW_WORKSPACE_ROOT") or str(STATE.get("root") or "projects")).expanduser()
    path = db or (Path(configured_db) if configured_db else workspace / ".gaw_sessions.db")
    path = path.expanduser()
    if not path.exists() and not path.is_symlink():
        _emit({"revoked": 0})
        return
    sessions = SqliteSessionStore(path)
    revoked = sessions.revoke_subject(subject) if subject is not None else sessions.revoke_all()
    _emit({"revoked": revoked})


@app.command("serve")
@command
def serve(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(8000, "--port"),
    allow_service_only_remote: bool = typer.Option(False, "--allow-service-only-remote"),
) -> None:
    from interfaces.api.app import run_server

    run_server(host=host, port=port, allow_service_only_remote=allow_service_only_remote)


@app.command("mcp")
@command
def mcp_stdio() -> None:
    from interfaces.mcp.server import run_stdio

    run_stdio(_service(), _actor())


commands_workbench.register(app, project_app=project_app, auth=auth_app)
commands_ops.register(app)
commands_style.register(app)
commands_templates.register(app)


def _run_cli() -> None:
    app()


if __name__ == "__main__":  # pragma: no cover
    _run_cli()
