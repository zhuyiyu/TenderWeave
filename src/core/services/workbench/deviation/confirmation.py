"""偏离表四项确认与拆标范围确认账本（项目账本受域幂等记录，不另建存储）。"""

from __future__ import annotations

import json
import re
from contextlib import contextmanager
from typing import Any

from core.errors import ChecksBlockedError, InvalidInputError, ScopeDeniedError
from core.models import ActorContext, Scope
from core.services.workbench.repository import WorkbenchRepository, digest, iso, json_dump, json_load, new_id
from core.storage.db import ProjectPaths

TEMPLATE_MODES = ("reuse_original", "supply_template", "rebuild")
TABLE_KINDS = ("technical", "commercial", "both", "unified")
CALIBERS = ("zero_deviation_draft", "actual_fill")
STATE_FILENAME = "deviation_confirmation.json"
SCOPE_KIND = "tender_scope"
DEVIATION_KIND = "deviation_four_items"
_ACTIVE = "_lot_"  # legacy read-only fallback only; never written (PG RLS requires actor_subject = gaw.subject)
_MODEL_RE = re.compile(r"^(?:agent|llm|auto|ai|bot|model|system|assistant)(?:$|[\s:_.-])", re.I)
_LABELS = {"template_mode": "原格式（沿用原表/补模板/重建样式）", "table_kind": "表种（技术/商务/两份/统一表）", "scope": "范围（all 或章节/条款列表）", "caliber": "口径（按无偏离起草/按实际填写）"}
_OPTS = {"template_mode": list(TEMPLATE_MODES), "table_kind": list(TABLE_KINDS), "scope": ["all"], "caliber": list(CALIBERS)}
FOUR_ITEMS_PREVIEW: dict[str, Any] = {k: {"label": v, "options": _OPTS[k]} for k, v in _LABELS.items()}
_DETAILS = {"legacy_reconfirm_required": "旧版独立 JSON 确认记录仅只读兼容，已失效并要求重新确认", "confirmation_not_found": "指定的确认记录不存在或不属于当前项目/标段，需重新确认", "superseded": "旧确认记录已被更新的确认取代（superseded），已拒绝写入，请使用最新确认", "scope_out_of_bounds": "确认范围未覆盖当前请求（范围越界），已拒绝写入", "table_kind_mismatch": "确认表种与当前操作表种不符，已拒绝写入", "identity_mismatch": "确认主体与当前操作者身份不一致，已拒绝写入"}


class ConfirmationRequiredError(ChecksBlockedError):
    code = "CONFIRMATION_REQUIRED"
    http_status = 409


def _fail(reason: str, message: str, kind: str, **extra: Any) -> ConfirmationRequiredError:
    details = {"reason": reason, "operation_kind": kind, "confirmation_preview": FOUR_ITEMS_PREVIEW, "four_items": FOUR_ITEMS_PREVIEW,
               "next_actions": [{"action": "deviation_confirm", "reason": "请由经认证的自然人重新确认后再执行"}]}
    details.update(extra)
    return ConfirmationRequiredError(message, details=details)


def _legacy_state(repo: WorkbenchRepository, scope: Scope) -> dict[str, Any] | None:
    work_dir = ProjectPaths.for_project(repo.projects_root, scope.project_id).work_lot(scope.lot_id)
    target = work_dir / STATE_FILENAME
    if work_dir.is_symlink() or target.is_symlink():
        raise ScopeDeniedError("标段工作目录或偏离确认状态文件不允许符号链接", field="lot_id")
    if not target.is_file():
        return None
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InvalidInputError("偏离确认状态文件损坏或不可读，已拒绝静默忽略", code="CONFIRMATION_STATE_INVALID") from exc
    if not isinstance(data, dict):
        raise InvalidInputError("偏离确认状态文件格式非法", code="CONFIRMATION_STATE_INVALID")
    active = data.get("active")
    return active if isinstance(active, dict) else None


def _snapshot(conn: Any, scope: Scope) -> tuple[int, str, dict[str, int]]:
    row = conn.execute("SELECT baseline_revision FROM lot_workbench_state WHERE project_id=? AND lot_id=?", (scope.project_id, scope.lot_id)).fetchone()
    rows = conn.execute("SELECT req_id,revision,requirement_domain,source_quote FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1 ORDER BY req_id", (scope.project_id, scope.lot_id)).fetchall()
    baseline = int(row["baseline_revision"]) if row is not None else 0
    items = [(str(r["req_id"]), int(r["revision"]), str(r["requirement_domain"] or ""), str(r["source_quote"] or "")) for r in rows]
    return baseline, digest(items), {str(r["req_id"]): int(r["revision"]) for r in rows}


def _has_detected_original(repo: WorkbenchRepository, scope: Scope, actor: ActorContext, table_kind: str) -> bool:
    domain = "commercial" if table_kind == "commercial" else "technical"
    with repo.open_readonly(scope, actor) as (_, conn, _repo):
        rows = conn.execute("SELECT spec_id, domain, detection_mode, columns_json FROM deviation_template_specs WHERE project_id=? AND lot_id=? AND is_active=1", (scope.project_id, scope.lot_id)).fetchall()
    for r in rows:
        if not (str(r["domain"]) in (domain, "all") or table_kind in ("both", "unified")):
            continue
        mode = str(r["detection_mode"] or "")
        try:
            cols = json.loads(str(r["columns_json"] or "[]"))
        except ValueError:
            cols = []
        if str(r["spec_id"] or "").strip() and mode and not mode.startswith("default_") and isinstance(cols, list) and cols:
            return True
    return False


def _normalize_scope(raw: Any) -> tuple[list[str], str]:
    if isinstance(raw, (list, tuple)):
        items = [str(item).strip() for item in raw if str(item).strip()]
    else:
        text = str(raw or "").strip()
        if not text:
            return [], ""
        if text.casefold() == "all":
            return ["all"], "all"
        items = [p.strip() for p in re.split(r"[,，;；、\s]+", text) if p.strip()]
    items = list(dict.fromkeys(items))
    if not items:
        return [], ""
    return (["all"], "all") if len(items) == 1 and items[0].casefold() == "all" else (items, ",".join(items)[:500])


def _human_subject(actor: ActorContext, display: str | None) -> tuple[str, str]:
    if actor.actor_type != "human":
        raise ScopeDeniedError("确认操作必须由经认证的具名自然人发起", field="confirmed_by")
    subject = str(actor.operator or "").strip()
    if not subject or _MODEL_RE.match(subject):
        raise InvalidInputError("确认主体必须为可验证的具名自然人", field="confirmed_by")
    actor.approver_id()
    name = str(subject if display is None else display).strip()
    if not name or _MODEL_RE.match(name):
        raise InvalidInputError("确认人必须为具名自然人，不能为空或使用 agent/llm/auto 等模型身份", field="confirmed_by")
    return subject, name[:64]


def _receipt(conn: Any, scope: Scope, where: str, params: tuple[Any, ...]) -> dict[str, Any] | None:
    row = conn.execute(f"SELECT receipt_json FROM workbench_commands WHERE project_id=? AND lot_id=? AND {where}", (scope.project_id, scope.lot_id, *params)).fetchone()
    parsed = json_load(row["receipt_json"], None) if row is not None else None
    return parsed if isinstance(parsed, dict) else None


def _audit_record(conn: Any, scope: Scope, kind: str, confirmation_id: str | None = None) -> dict[str, Any] | None:
    # audit_logs RLS is lot-scoped (org_id, project_id, lot_id), so all lot operators read the same latest confirmation.
    sql = "SELECT details_json FROM audit_logs WHERE project_id=? AND lot_id=? AND org_id=? AND target_type=? AND event_type=?"
    params: list[Any] = [scope.project_id, scope.lot_id, scope.org_id, "workbench_confirmation", f"confirmation.{kind}"]
    if confirmation_id is not None:
        sql, params = f"{sql} AND target_id=?", [*params, confirmation_id]
    row = conn.execute(f"{sql} ORDER BY rowid DESC LIMIT 1", tuple(params)).fetchone()
    parsed = json_load(row["details_json"], None) if row is not None else None
    return parsed if isinstance(parsed, dict) else None


def _load_active(conn: Any, scope: Scope, kind: str) -> dict[str, Any] | None:
    record = _audit_record(conn, scope, kind)
    if record is not None:
        return record
    record = _receipt(conn, scope, "actor_subject=? AND command=? AND operation_key=?", (_ACTIVE, f"confirmation.active.{kind}", "active"))
    return record or _receipt(conn, scope, "command=? ORDER BY created_at DESC LIMIT 1", (f"confirmation.{kind}",))


def _load_by_id(conn: Any, scope: Scope, kind: str, confirmation_id: str) -> dict[str, Any] | None:
    record = _audit_record(conn, scope, kind, confirmation_id) or _receipt(conn, scope, "command=? AND operation_key=? ORDER BY created_at DESC LIMIT 1", (f"confirmation.{kind}", confirmation_id))
    if record is None or record.get("confirmation_id") != confirmation_id:
        return None
    if str(record.get("project_id") or "") != scope.project_id or str(record.get("lot_id") or "") != scope.lot_id:
        return None
    return record


def _load_paired_by_id(conn: Any, scope: Scope, kind: str, confirmation_id: str) -> dict[str, Any] | None:
    record = _load_by_id(conn, scope, kind, confirmation_id)
    if record is not None:
        return record
    if kind == SCOPE_KIND:
        other = _load_by_id(conn, scope, DEVIATION_KIND, confirmation_id)
        linked = str((other or {}).get("scope_confirmation_id") or "")
        return _load_by_id(conn, scope, SCOPE_KIND, linked) if linked else None
    other = _load_by_id(conn, scope, SCOPE_KIND, confirmation_id)
    linked = str((other or {}).get("deviation_confirmation_id") or "")
    return _load_by_id(conn, scope, DEVIATION_KIND, linked) if linked else None


def _put(conn: Any, scope: Scope, subject: str, command: str, key: str, record: dict[str, Any], created: str) -> None:
    conn.execute("INSERT INTO workbench_commands(project_id,lot_id,actor_subject,command,operation_key,request_digest,receipt_json,task_id,created_at) VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(project_id,lot_id,actor_subject,command,operation_key) DO NOTHING",
                 (scope.project_id, scope.lot_id, subject, command, key, digest(record), json_dump(record), None, created))


def _insert(conn: Any, scope: Scope, record: dict[str, Any]) -> None:
    kind, created = str(record["operation_kind"]), str(record["confirmed_at"])
    subject, cid = str(record["confirmed_by_subject"]), str(record["confirmation_id"])
    # Per-actor receipts stay in workbench_commands with the real subject; lot-wide active pointer appends to audit_logs.
    _put(conn, scope, subject, f"confirmation.{kind}", cid, record, created)
    conn.execute("INSERT INTO audit_logs(project_id,lot_id,audit_id,event_type,target_type,target_id,operator,operation_key,request_digest,details_json,occurred_at,org_id,actor_id,actor_type) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 (scope.project_id, scope.lot_id, new_id("CFMA"), f"confirmation.{kind}", "workbench_confirmation", cid, subject, None, digest(record), json_dump(record), created, scope.org_id, subject, "human"))


def _migrate_legacy(conn: Any, repo: WorkbenchRepository, scope: Scope, kind: str, subject: str) -> bool:
    legacy = _legacy_state(repo, scope)
    if legacy is None:
        return False
    legacy_id = str(legacy.get("confirmation_id") or digest(legacy)[:24].upper())
    migrated = {**legacy, "confirmation_id": legacy_id, "operation_kind": kind, "status": "legacy_readonly", "migrated_at": iso(), "source": "legacy_json_readonly"}
    _put(conn, scope, subject, "confirmation.legacy", legacy_id, migrated, iso())
    return True


def _reason(record: dict[str, Any] | None, baseline: int, req_digest: str, req_revs: dict[str, int]) -> tuple[str, list[str]]:
    if record is None:
        return "not_confirmed", []
    reason = "baseline_changed" if int(record.get("baseline_revision") or 0) != baseline else ("ok" if record.get("requirement_digest") == req_digest else "requirements_changed")
    if not req_revs:
        reason = "empty_baseline"
    if reason == "ok":
        return reason, []
    old = {str(k): int(v) for k, v in (record.get("req_revs") or {}).items()}
    return reason, sorted(k for k in set(old) | set(req_revs) if old.get(k) != req_revs.get(k))[:50]


def _reopened_scope(record: dict[str, Any] | None, req_revs: dict[str, int], changed: list[str], valid: bool) -> list[str]:
    if valid or record is None:
        return [] if valid else ["all"]
    confirmed = list(record.get("scope_items") or ["all"])
    old = {str(k): int(v) for k, v in (record.get("req_revs") or {}).items()}
    if not changed or set(old) != set(req_revs):
        return confirmed  # no revision delta or structural add/remove -> whole confirmed scope stays reopened
    return [req_id for req_id in changed if confirmed == ["all"] or req_id in confirmed]


def _status(record: dict[str, Any] | None, baseline: int, req_digest: str, req_revs: dict[str, int], kind: str, *, legacy: bool = False) -> dict[str, Any]:
    reason, changed = _reason(record, baseline, req_digest, req_revs)
    if legacy and record is not None:
        reason = "legacy_reconfirm_required"
    valid = record is not None and reason == "ok" and not legacy
    base = {k: (record or {}).get(k) for k in ("template_mode", "table_kind", "scope", "scope_items", "caliber", "confirmed_by", "confirmed_by_subject", "confirmed_by_display", "operation_kind")}
    base["operation_kind"] = base.get("operation_kind") or kind
    status = "confirmed" if valid else ("legacy_reconfirm_required" if legacy and record else ("stale" if record else "unconfirmed"))
    return {"ok": True, "valid": valid, "stale": record is not None and not valid, "reason": reason, "confirmation": record, **base,
            "status": status, "confirmation_id": (record or {}).get("confirmation_id"), "baseline_revision": baseline, "current_baseline_revision": baseline,
            "confirmed_baseline_revision": (record or {}).get("baseline_revision"), "reopened_scope": _reopened_scope(record, req_revs, changed, valid),
            "changed_req_ids": changed, "legacy_reconfirm_required": legacy and record is not None, "four_items": FOUR_ITEMS_PREVIEW, "confirmation_preview": FOUR_ITEMS_PREVIEW}


def _check_scope(conn: Any, scope: Scope, record: dict[str, Any], *, requested_scope: Any = None, req_ids: list[str] | None = None, check_all: bool = False, domain: str | None = None) -> None:
    confirmed = list(record.get("scope_items") or ["all"])
    if confirmed == ["all"]:
        return
    out: list[str] = []
    if requested_scope is not None:
        requested, _text = _normalize_scope(requested_scope)
        out.extend(item for item in requested if item not in confirmed)
    ids = list(req_ids or [])
    if check_all:
        sql, params = "SELECT req_id FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1", [scope.project_id, scope.lot_id]
        if domain in {"technical", "commercial"}:
            sql, params = sql + " AND requirement_domain=?", [*params, domain]
        for row in conn.execute(sql, tuple(params)).fetchall():
            if str(row["req_id"]) not in ids:
                ids.append(str(row["req_id"]))
    for req_id in ids:
        if req_id in confirmed:
            continue
        row = conn.execute("SELECT clause_label, title FROM v11_requirements WHERE project_id=? AND lot_id=? AND req_id=? AND is_current=1 LIMIT 1", (scope.project_id, scope.lot_id, req_id)).fetchone()
        labels = {str(row["clause_label"] or ""), str(row["title"] or "")} if row is not None else set()
        if not (labels & set(confirmed)):
            out.append(req_id)
    if out:
        raise _fail("scope_out_of_bounds", "确认范围未覆盖当前请求，已拒绝写入", str(record.get("operation_kind") or ""), out_of_scope=sorted(set(out))[:50], confirmed_scope=confirmed)


def _validate(conn: Any, scope: Scope, actor: ActorContext, record: dict[str, Any], baseline: int, req_digest: str, req_revs: dict[str, int], *, kind: str, requested_scope: Any = None, req_ids: list[str] | None = None, check_all: bool = False, domain: str | None = None) -> dict[str, Any]:
    reason, changed = _reason(record, baseline, req_digest, req_revs)
    if reason != "ok":
        status = _status(record, baseline, req_digest, req_revs, kind)
        raise build_confirmation_required(scope, {**status, "reason": reason, "changed_req_ids": changed}, kind=kind)
    if actor.actor_type != "human" or str(record.get("confirmed_by_subject") or "") != actor.operator:
        raise _fail("identity_mismatch", "确认主体与当前操作者不一致，已拒绝写入", kind, confirmed_by_subject=record.get("confirmed_by_subject"))
    _check_scope(conn, scope, record, requested_scope=requested_scope, req_ids=req_ids, check_all=check_all, domain=domain)
    if domain is not None:
        normalized, table_kind = str(domain).strip().casefold(), str(record.get("table_kind") or "")
        allowed = {"both", "unified"} if normalized in {"both", "all", "unified"} else ({"technical", "both", "unified"} if normalized == "technical" else ({"commercial", "both", "unified"} if normalized == "commercial" else {table_kind}))
        if normalized not in {"", "none"} and table_kind not in allowed:
            raise _fail("table_kind_mismatch", "确认表种与当前操作不符，已拒绝写入", kind, table_kind=table_kind, requested_domain=normalized)
    return record


@contextmanager
def _conn_ctx(repo: WorkbenchRepository, scope: Scope, actor: ActorContext, conn: Any):
    if conn is not None:
        yield conn
        return
    with repo.open_readonly(scope, actor) as (_, ro_conn, _repo):
        yield ro_conn


def _missing(repo: WorkbenchRepository, scope: Scope, kind: str, baseline: int, req_digest: str, req_revs: dict[str, int], confirmation_id: str | None) -> ConfirmationRequiredError:
    legacy = _legacy_state(repo, scope)
    if legacy is not None:
        status = _status(legacy, baseline, req_digest, req_revs, kind, legacy=True)
    else:
        status = _status(None, baseline, req_digest, req_revs, kind)
        if confirmation_id:
            status["reason"] = "confirmation_not_found"
    return build_confirmation_required(scope, status, kind=kind)


def _load_valid(active: Any, repo: WorkbenchRepository, scope: Scope, actor: ActorContext, kind: str, confirmation_id: str | None, *, requested_scope: Any, req_ids: list[str] | None, check_all: bool, domain: str | None) -> dict[str, Any]:
    baseline, req_digest, req_revs = _snapshot(active, scope)
    record = _load_paired_by_id(active, scope, kind, confirmation_id) if confirmation_id else _load_active(active, scope, kind)
    if record is None:
        raise _missing(repo, scope, kind, baseline, req_digest, req_revs, confirmation_id)
    if confirmation_id:
        current = _load_active(active, scope, kind)
        if current is None or str(current.get("confirmation_id") or "") != str(record.get("confirmation_id") or ""):
            raise _fail("superseded", "旧确认记录已被更新的确认取代（superseded），已拒绝写入", kind,
                        confirmation_id=confirmation_id, superseded_by=(current or {}).get("confirmation_id"),
                        table_kind=record.get("table_kind"), requested_domain=domain)
    return _validate(active, scope, actor, record, baseline, req_digest, req_revs, kind=kind, requested_scope=requested_scope, req_ids=req_ids, check_all=check_all, domain=domain)


def require_scope_confirmation(repo: WorkbenchRepository, scope: Scope, actor: ActorContext, *, conn: Any = None, confirmation_id: str | None = None, domain: str | None = None, req_ids: list[str] | None = None, requested_scope: Any = None, check_all: bool = False) -> dict[str, Any]:
    with _conn_ctx(repo, scope, actor, conn) as active:
        return _load_valid(active, repo, scope, actor, SCOPE_KIND, confirmation_id, requested_scope=requested_scope, req_ids=req_ids, check_all=check_all, domain=domain)


def require_deviation_write_confirmation(repo: WorkbenchRepository, scope: Scope, actor: ActorContext, *, conn: Any = None, confirmation_id: str | None = None, domain: str | None = None, req_ids: list[str] | None = None, requested_scope: Any = None, check_all: bool = False) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"requested_scope": requested_scope, "req_ids": req_ids, "check_all": check_all, "domain": domain}
    with _conn_ctx(repo, scope, actor, conn) as active:
        scope_rec = _load_valid(active, repo, scope, actor, SCOPE_KIND, confirmation_id, **kwargs)
        record = _load_valid(active, repo, scope, actor, DEVIATION_KIND, confirmation_id, **kwargs)
        return {**record, "scope_confirmation_id": scope_rec.get("confirmation_id")}


require_answer_write_confirmation = require_scope_confirmation


def _base_record(kind: str, scope: Scope, actor: ActorContext, snapshot: tuple[int, str, dict[str, int]], scope_text: str, scope_items: list[str], table_kind: str, subject: str, display: str, fp: str, cid: str, op_key: str | None) -> dict[str, Any]:
    baseline, req_digest, req_revs = snapshot
    return {"confirmation_id": cid, "fingerprint": fp, "operation_kind": kind, "project_id": scope.project_id, "lot_id": scope.lot_id, "baseline_revision": baseline, "requirement_digest": req_digest, "req_revs": req_revs, "table_kind": table_kind, "scope": scope_text, "scope_items": scope_items, "confirmed_by_subject": subject, "confirmed_by_display": display, "confirmed_by": display, "confirmed_org_id": str(actor.org_id or "default"), "confirmed_actor_type": "human", "confirmed_delegated_by": actor.delegated_by, "operation_key": op_key, "confirmed_at": iso(), "status": "confirmed", "source": "project_ledger"}


def _idempotent_op(conn: Any, repo: WorkbenchRepository, scope: Scope, actor: ActorContext, kind: str, op_key: str | None, request: dict[str, Any]) -> dict[str, Any] | None:
    previous = repo.idempotent(conn, scope, actor, f"confirmation.{kind}.op", op_key, request) if op_key else None
    return {**previous, "ok": True, "valid": True, "idempotent": True, "reused": True, "reopened_scope": []} if previous else None


def _remember_op(conn: Any, repo: WorkbenchRepository, scope: Scope, actor: ActorContext, kind: str, op_key: str | None, request: dict[str, Any], record: dict[str, Any]) -> None:
    if op_key:
        repo.remember(conn, scope, actor, f"confirmation.{kind}.op", op_key, request, record)


def _prep_common(params: dict[str, Any], actor: ActorContext) -> tuple[list[str], str, str, str, str | None]:
    items, text = _normalize_scope(params.get("scope"))
    if not text:
        raise InvalidInputError("确认范围 scope 不能为空（all 或章节/条款列表）", field="scope")
    subject, display = _human_subject(actor, params.get("confirmed_by"))
    return items, text, subject, display, str(params.get("operation_key") or "").strip() or None


def _ensure_baseline(scope_items: list[str], req_revs: dict[str, int]) -> None:
    if scope_items == ["all"] and not req_revs:
        raise InvalidInputError("当前标段无有效招标条款基线（0 条），不可确认 scope=all；请先 ingest 有效招标文件拆标", code="EMPTY_TENDER_BASIS", field="scope", details={"reason_code": "EMPTY_TENDER_BASIS", "requirement_count": 0})


def _fingerprint(scope: Scope, snapshot: tuple[int, str, dict[str, int]], scope_text: str, table_kind: str, **extra: Any) -> str:
    baseline, req_digest, _revs = snapshot
    return digest({"p": scope.project_id, "l": scope.lot_id, "b": baseline, "rd": req_digest, "sc": scope_text, "tk": table_kind, **extra})


def _confirm(repo: WorkbenchRepository, scope: Scope, actor: ActorContext, *, kind: str, scope_items: list[str], scope_text: str, table_kind: str, subject: str, display: str, op_key: str | None, extra_fields: dict[str, Any], migrate_legacy: bool = False) -> dict[str, Any]:
    with repo.transaction(scope, actor) as (_, conn, _repo):
        if getattr(conn, "is_postgres", False):
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(?), hashtext(?))",
                         (f"gaw-confirmation:{scope.org_id or 'default'}", f"{scope.project_id}:{scope.lot_id}")).fetchone()
        baseline, req_digest, req_revs = _snapshot(conn, scope)
        _ensure_baseline(scope_items, req_revs)
        snap = (baseline, req_digest, req_revs)
        fp = _fingerprint(scope, snap, scope_text, table_kind, **extra_fields)
        request = {**extra_fields, "scope": scope_text, "table_kind": table_kind, "baseline_revision": baseline, "requirement_digest": req_digest}
        previous = _idempotent_op(conn, repo, scope, actor, kind, op_key, request)
        if previous is not None:
            return previous
        legacy_migrated = _migrate_legacy(conn, repo, scope, DEVIATION_KIND, subject) if migrate_legacy else False
        active = _load_active(conn, scope, kind)
        if active is not None and active.get("fingerprint") == fp:
            _remember_op(conn, repo, scope, actor, kind, op_key, request, active)
            return {**active, "ok": True, "valid": True, "idempotent": True, "reused": True, "reopened_scope": [], **({"legacy_migrated": legacy_migrated} if migrate_legacy else {})}
        prefix = "CFM" if kind == DEVIATION_KIND else "SCF"
        record = _base_record(kind, scope, actor, snap, scope_text, scope_items, table_kind, subject, display, fp, f"{prefix}-{fp[:24].upper()}", op_key)
        record.update(extra_fields)
        scope_fp = _fingerprint(scope, snap, scope_text, table_kind)
        scope_record = _base_record(SCOPE_KIND, scope, actor, snap, scope_text, scope_items, table_kind, subject, display, scope_fp, f"SCF-{scope_fp[:24].upper()}", op_key)
        record["generation"] = int((active or {}).get("generation") or 0) + 1
        scope_prev = active if kind == SCOPE_KIND else _load_active(conn, scope, SCOPE_KIND)
        scope_record["generation"] = int((scope_prev or {}).get("generation") or 0) + 1
        scope_record["supersedes"] = (scope_prev or {}).get("confirmation_id")
        record["supersedes"] = (active or {}).get("confirmation_id")
        if kind == DEVIATION_KIND:
            scope_record["deviation_confirmation_id"] = record["confirmation_id"]
            record["scope_confirmation_id"] = scope_record["confirmation_id"]
        _insert(conn, scope, scope_record)
        if kind == DEVIATION_KIND:
            _insert(conn, scope, record)
        _remember_op(conn, repo, scope, actor, kind, op_key, request, record)
        result = {**record, "ok": True, "valid": True, "idempotent": False, "reused": False, "reopened_scope": []}
        if kind == DEVIATION_KIND:
            result["scope_confirmation_id"] = scope_record["confirmation_id"]
            result["legacy_migrated"] = legacy_migrated
        return result


def confirm_tender_scope(repo: WorkbenchRepository, scope: Scope, actor: ActorContext, params: dict[str, Any]) -> dict[str, Any]:
    scope_items, scope_text, subject, display, op_key = _prep_common(params, actor)
    table_kind = str(params.get("table_kind") or "both").strip()
    if table_kind not in TABLE_KINDS:
        raise InvalidInputError(f"table_kind 非法，仅支持 {'/'.join(TABLE_KINDS)}", field="table_kind")
    return _confirm(repo, scope, actor, kind=SCOPE_KIND, scope_items=scope_items, scope_text=scope_text, table_kind=table_kind,
                    subject=subject, display=display, op_key=op_key, extra_fields={})


def get_tender_scope_confirmation(repo: WorkbenchRepository, scope: Scope, actor: ActorContext) -> dict[str, Any]:
    with repo.open_readonly(scope, actor) as (_, conn, _repo):
        baseline, req_digest, req_revs = _snapshot(conn, scope)
        record = _load_active(conn, scope, SCOPE_KIND)
    return _status(record, baseline, req_digest, req_revs, SCOPE_KIND)


def confirm_deviation_settings(repo: WorkbenchRepository, scope: Scope, actor: ActorContext, params: dict[str, Any]) -> dict[str, Any]:
    checked: dict[str, str] = {}
    for field, allowed in (("template_mode", TEMPLATE_MODES), ("table_kind", TABLE_KINDS), ("caliber", CALIBERS)):
        val = str(params.get(field) or "").strip()
        if val not in allowed:
            raise InvalidInputError(f"{field} 非法，仅支持 {'/'.join(allowed)}", field=field)
        checked[field] = val
    scope_items, scope_text, subject, display, op_key = _prep_common(params, actor)
    if checked["template_mode"] == "reuse_original" and not _has_detected_original(repo, scope, actor, checked["table_kind"]):
        raise InvalidInputError("未识别到招标原表模板，不可确认沿用原表 reuse_original；请改用补模板(supply_template)或重建样式(rebuild)", code="DEVIATION_TEMPLATE_UNSUPPORTED", field="template_mode",
                                details={"reason_code": "DEVIATION_TEMPLATE_UNSUPPORTED", "template_mode": "reuse_original", "suggested_modes": ["supply_template", "rebuild"]})
    return _confirm(repo, scope, actor, kind=DEVIATION_KIND, scope_items=scope_items, scope_text=scope_text, table_kind=checked["table_kind"],
                    subject=subject, display=display, op_key=op_key, extra_fields={"template_mode": checked["template_mode"], "caliber": checked["caliber"]}, migrate_legacy=True)


def get_deviation_confirmation(repo: WorkbenchRepository, scope: Scope, actor: ActorContext) -> dict[str, Any]:
    with repo.open_readonly(scope, actor) as (_, conn, _repo):
        baseline, req_digest, req_revs = _snapshot(conn, scope)
        record = _load_active(conn, scope, DEVIATION_KIND)
        scope_record = _load_active(conn, scope, SCOPE_KIND)
    if record is not None:
        status = _status(record, baseline, req_digest, req_revs, DEVIATION_KIND)
        status["scope_confirmation_id"] = (scope_record or {}).get("confirmation_id")
        return status
    legacy = _legacy_state(repo, scope)
    status = _status(legacy, baseline, req_digest, req_revs, DEVIATION_KIND, legacy=True) if legacy is not None else _status(None, baseline, req_digest, req_revs, DEVIATION_KIND)
    status["scope_confirmation_id"] = None
    return status


def build_confirmation_required(scope: Scope, status: dict[str, Any], *, kind: str | None = None) -> ConfirmationRequiredError:
    reason = str(status.get("reason") or "not_confirmed")
    operation_kind = kind or str(status.get("operation_kind") or DEVIATION_KIND)
    if reason == "not_confirmed":
        detail = "尚未完成拆标范围确认" if operation_kind == SCOPE_KIND else "尚未完成四项人工确认"
    else:
        detail = _DETAILS.get(reason) or f"原确认已失效（{reason}，确认时基线 {status.get('confirmed_baseline_revision')} → 当前基线 {status.get('baseline_revision')}），需重新确认"
    cmd = f"gaw deviation confirm -p {scope.project_id} -l {scope.lot_id} --template-mode supply_template --table-kind both --scope all --caliber zero_deviation_draft"
    reopened = status.get("reopened_scope")
    changed = status.get("changed_req_ids")
    details = {"reason": reason, "operation_kind": operation_kind,
               "reopened_scope": list(reopened) if isinstance(reopened, (list, tuple)) else ["all"],
               "changed_req_ids": list(changed) if isinstance(changed, (list, tuple)) else [],
               "baseline_revision": status.get("baseline_revision"),
               "confirmed_baseline_revision": status.get("confirmed_baseline_revision"), "out_of_scope": status.get("out_of_scope") or [], "table_kind": status.get("table_kind"),
               "confirmation_preview": FOUR_ITEMS_PREVIEW, "four_items": FOUR_ITEMS_PREVIEW, "next_actions": [{"action": "deviation_confirm", "command": cmd, "reason": "由经认证的自然人完成确认后再执行应答写入"}]}
    return ConfirmationRequiredError(f"{detail}。请一次确认：原格式(template_mode)、表种(table_kind)、范围(scope)、口径(caliber)。", details=details)
