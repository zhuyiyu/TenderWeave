"""Workbench assets CLI commands: public asset pool and reuse audit."""
from __future__ import annotations

import json
from pathlib import Path

import typer

from interfaces.cli.client import CliError, EXIT_INPUT
from interfaces.cli.workbench.apps import assets_app
from interfaces.cli.workbench.transport import _dry_run, _emit_payload, _rt


def _norm_name(v: object) -> str:
    return "".join(str(v or "").split()).casefold()

@assets_app.command("add")
def assets_add(
    vendor: str = typer.Option(..., "--vendor"),
    model: str = typer.Option(..., "--model", "--product-model"),
    asset_type: str = typer.Option(..., "--type", "--asset-type"),
    title: str | None = typer.Option(None, "--title"),
    file: Path = typer.Option(..., "--file"),
    valid_from: str | None = typer.Option(None, "--valid-from"),
    valid_until: str | None = typer.Option(None, "--valid-until"),
    covered_models: str | None = typer.Option(None, "--covered-models"),
    specs_json: str | None = typer.Option(None, "--specs-json", "--verified-specs-json"),
    scan_traces: bool = typer.Option(True, "--scan-traces/--no-scan-traces"),
) -> None:
    rt = _rt()
    scope = rt.scope() if rt.project_id and rt.lot_id else None
    specs = None
    if specs_json:
        raw = specs_json[1:] if specs_json.startswith("@") else specs_json
        try:
            if specs_json.startswith("@"):
                raw = Path(specs_json[1:]).read_text(encoding="utf-8")
            specs = json.loads(raw)
        except Exception as exc:
            raise CliError("--specs-json 必须是合法 JSON 或 @文件", code="INVALID_INPUT",
                           exit_code=EXIT_INPUT) from exc
    if not file.is_file():
        raise CliError("资产文件不存在", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    if _dry_run():
        _emit_payload({"ok": True, "dry_run": True, "planned_changes": [{
            "action": "assets.add", "vendor": vendor, "model": model,
            "asset_type": asset_type, "file": str(file)}]})
        return
    payload = rt.local().workbench.assets_add(
        vendor_name=vendor, product_model=model, asset_type=asset_type,
        title=title or f"{vendor} {model} {asset_type}", file_path=file,
        valid_from=valid_from, valid_until=valid_until,
        covered_models=[item.strip() for item in (covered_models or "").split(",") if item.strip()] or None,
        verified_specs=specs, source_project_id=scope.project_id if scope else None,
        created_by=rt.actor().operator, scan_traces=scan_traces,
    )
    _emit_payload(payload)


@assets_app.command("list")
def assets_list(
    vendor: str | None = typer.Option(None, "--vendor"),
    model: str | None = typer.Option(None, "--model", "--product-model"),
    asset_type: str | None = typer.Option(None, "--type", "--asset-type"),
    trace_status: str | None = typer.Option(None, "--trace-status"),
) -> None:
    rt = _rt()
    items = rt.local().workbench.assets_list(vendor=vendor, model=model, asset_type=asset_type,
                                               trace_status=trace_status)
    _emit_payload({"items": items, "count": len(items)})


@assets_app.command("bind")
def assets_bind(
    asset_id: str | None = typer.Option(None, "--asset", "--asset-id"),
    auto: bool = typer.Option(False, "--auto"),
    product_group: str = typer.Option("", "--product-group", "--group"),
    vendor_id: str | None = typer.Option(None, "--vendor-id", "--vendor"),
    vendor_name: str = typer.Option("", "--vendor-name"),
    model: str = typer.Option("", "--model", "--product-model"),
    bid_deadline: str | None = typer.Option(None, "--bid-deadline"),
    notes: str = typer.Option("", "--notes"),
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    if not asset_id and auto:
        candidates = rt.local().workbench.assets_list(vendor=vendor_name or None, model=model or None)
        if vendor_id:
            candidates = [c for c in candidates if str(c.get("vendor_id") or "") == vendor_id or c.get("vendor_name") == vendor_id]
        exact = [c for c in candidates if (not vendor_name or _norm_name(c.get("vendor_name")) == _norm_name(vendor_name))
                 and (not model or _norm_name(c.get("product_model")) == _norm_name(model))]
        uniq = {str(c.get("asset_id")): c for c in (exact or candidates) if c.get("asset_id")}
        if not uniq:
            raise CliError("公共资产池中没有符合指定条件的可自动绑定资产", code="NOT_FOUND", exit_code=EXIT_INPUT)
        if len(uniq) > 1:
            preview = "、".join(f"{a}({u.get('vendor_name')}/{u.get('product_model')})" for a, u in list(uniq.items())[:5])
            raise CliError(f"匹配到 {len(uniq)} 个候选资产，存在同名资产歧义，拒绝自动取首个；请用 --asset 明确指定（{preview}）",
                           code="ASSET_AMBIGUOUS", exit_code=EXIT_INPUT, details={"candidate_asset_ids": list(uniq)})
        asset_id = next(iter(uniq))
    if not asset_id:
        raise CliError("请传入 --asset <AID> 或 --auto", code="INVALID_INPUT", exit_code=EXIT_INPUT)
    payload = rt.local().workbench.assets_bind(
        scope, rt.actor(), asset_id=asset_id, product_group=product_group,
        vendor_id=vendor_id, vendor_name=vendor_name, product_model=model,
        bid_deadline=bid_deadline, notes=notes,
    )
    _emit_payload(payload)


@assets_app.command("audit-reuse")
def assets_audit_reuse(
    from_bid_file: Path | None = typer.Option(None, "--from-bid-file"),
    bid_deadline: str | None = typer.Option(None, "--bid-deadline"),
    vendor_id: str | None = typer.Option(None, "--vendor-id", "--vendor"),
    bidder: str | None = typer.Option(None, "--bidder"),
    project: str | None = typer.Option(None, "--project", "-p"),
    lot: str | None = typer.Option(None, "--lot", "-l"),
) -> None:
    rt = _rt()
    rt.project_id = project
    rt.lot_id = lot
    scope = rt.scope()
    payload = rt.local().workbench.assets_audit_reuse(
        scope, rt.actor(), from_bid_file=from_bid_file, bid_deadline=bid_deadline,
        vendor_id=vendor_id, bidder_name=bidder,
    )
    _emit_payload(payload)
