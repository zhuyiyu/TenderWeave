"""Host-driven work packet kernel (prepare/status/apply/finish) with pluggable domain handlers."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from contextlib import closing as contextlib_closing, contextmanager
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from core.errors import IdempotencyConflictError, InvalidInputError, InvalidStateError, NotFoundError
from core.models import ActorContext, Scope
from core.services.context_assembly import load_registered_source_bytes
from core.services.parser import SourceParser
from core.services.workbench.repository import StaleRevisionError, WorkbenchRepository, digest, iso, json_dump, json_load, next_source_version, source_key
from core.storage.db import ProjectPaths
from core.storage.worldirs import read_work_nested_bytes, write_work_nested_bytes_atomic

_CMD_RUN, _CMD_PART = "tw.work.run", "tw.work.part"
_CMD_PREPARE, _CMD_APPLY, _CMD_FINISH = "tw.work.prepare", "tw.work.apply", "tw.work.finish"
_RUN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{1,63}$")
_CLASSES = ("technical_core", "commercial_core", "template_skip")
_NO_SIDE = {"database": False, "files": False, "tasks": False, "model_calls": False}

@dataclass(frozen=True)
class WorkDomain:
    kind: str
    output_schema: str
    validate_item: Callable[[dict[str, Any]], dict[str, Any]]
    build_chapters: Callable[[list[tuple[int, dict[str, Any]]]], list[dict[str, Any]]] | None = None
    allow_unread: bool = False
    prepare_hook: Callable[..., tuple[list[list[dict[str, Any]]], dict[str, Any]]] | None = None
    packet_hook: Callable[..., dict[str, Any]] | None = None
    check_part: Callable[..., tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], dict[str, Any]]] | None = None
    reuse_parts: Callable[..., dict[str, dict[str, Any]]] | None = None
    publish_domain: Callable[..., dict[str, Any]] | None = None
    read_extra: Callable[..., dict[str, Any]] | None = None
    source_optional: bool = False

DOMAINS: dict[str, WorkDomain] = {}

def register_work_domain(domain: WorkDomain) -> None:
    DOMAINS[domain.kind] = domain

def _validate_map_item(item: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(item, dict) or set(item) != {"unit_id", "chapter", "classification"}:
        raise InvalidInputError("item 字段须严格为 {unit_id, chapter, classification}")
    uid, title, cls = item["unit_id"], item["chapter"], item["classification"]
    if not isinstance(uid, str) or not 1 <= len(uid) <= 80 or not isinstance(title, str) or not 1 <= len(title.strip()) <= 160 or any(ord(c) < 32 for c in title):
        raise InvalidInputError("item.unit_id 或 item.chapter 不合法（chapter 须 1..160 字且无控制符）")
    if cls not in _CLASSES:
        raise InvalidInputError("classification 仅允许 technical_core / commercial_core / template_skip")
    return {"unit_id": uid, "chapter": title.strip(), "classification": cls}

def _map_chapters(ordered: list[tuple[int, dict[str, Any]]]) -> list[dict[str, Any]]:
    chapters: list[dict[str, Any]] = []
    for idx, item in ordered:
        title, cls = item["chapter"], item["classification"]
        if chapters and chapters[-1]["path"] == title and chapters[-1]["classification"] == cls:
            chapters[-1]["ordinal_end"], chapters[-1]["unit_count"] = idx, chapters[-1]["unit_count"] + 1
        else:
            chapters.append({"chapter_id": f"CH-{len(chapters) + 1:03d}", "parent_id": None, "path": title, "chapter_path": title, "ordinal_start": idx,
                             "ordinal_end": idx, "classification": cls, "classification_source": "host_agent", "unit_count": 1, "revision": 1})
    return chapters

register_work_domain(WorkDomain("tender.map", "tender.map/1", _validate_map_item, _map_chapters))

_DOMAINS_READY = False

def _ensure_domains() -> None:
    global _DOMAINS_READY
    if _DOMAINS_READY:
        return
    _DOMAINS_READY = True
    from core.services.workbench.deviation import agent as _deviation_agent
    from core.services.workbench.review_graph import agent as _review_agent
    from core.services.workbench.slice3 import agent as _slice3_agent
    from core.services.workbench.tender import agent as _tender_agent
    from core.services.workbench.vendor_parts import agent as _vendor_agent
    _ = (_tender_agent, _vendor_agent, _deviation_agent, _slice3_agent, _review_agent)

def supported_kinds() -> list[str]:
    _ensure_domains()
    return sorted(DOMAINS)

@contextmanager
def _readonly_scope(projects_root: Path, scope: Scope, actor: ActorContext):
    """Truly zero-write scoped read: immutable=1 + query_only never create -wal/-shm or touch mtimes."""
    paths = ProjectPaths.for_project(projects_root, scope.project_id)
    if paths.project_db.is_symlink() or not paths.project_db.is_file():
        raise NotFoundError(f"项目不存在: {scope.project_id}")
    conn = sqlite3.connect(f"file:{paths.project_db}?mode=ro&immutable=1", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        row = conn.execute("SELECT project_id FROM projects LIMIT 1").fetchone()
        if row is None or row["project_id"] != scope.project_id:
            raise InvalidInputError("项目数据库标识与目录不一致")
        if conn.execute("SELECT 1 FROM lots WHERE project_id=? AND lot_id=?", (scope.project_id, scope.lot_id)).fetchone() is None:
            raise NotFoundError("标包不存在或不属于该项目", details={"lot_id": scope.lot_id})
        yield paths, conn, None
    finally:
        conn.close()

@contextmanager
def _rw_tx(repo: WorkbenchRepository, scope: Scope, actor: ActorContext):
    with repo.transaction(scope, actor) as (paths, conn, r):
        yield paths, conn, r
    try:
        with contextlib_closing(sqlite3.connect(str(paths.project_db), timeout=5.0)) as c:
            c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.Error:
        pass

def _get_row(conn: Any, scope: Scope, cmd: str, key: str) -> Any:
    return conn.execute("SELECT * FROM workbench_commands WHERE project_id=? AND lot_id=? AND command=? AND operation_key=?", (scope.project_id, scope.lot_id, cmd, key)).fetchone()

def _save_row(conn: Any, scope: Scope, subject: str, cmd: str, key: str, req_digest: str, receipt: dict[str, Any], upsert: bool = False) -> None:
    sql = "INSERT INTO workbench_commands(project_id,lot_id,actor_subject,command,operation_key,request_digest,receipt_json,task_id,created_at) VALUES(?,?,?,?,?,?,?,NULL,?) "
    if upsert:
        sql += "ON CONFLICT(project_id,lot_id,actor_subject,command,operation_key) DO UPDATE SET request_digest=excluded.request_digest,receipt_json=excluded.receipt_json"
    conn.execute(sql, (scope.project_id, scope.lot_id, subject, cmd, key, req_digest, json_dump(receipt), iso()))

def _load_run(conn: Any, scope: Scope, run: str) -> dict[str, Any]:
    if not run or not _RUN_RE.fullmatch(run):
        raise InvalidInputError("运行编号 run 不合法或缺失", field="run")
    row = _get_row(conn, scope, _CMD_RUN, run)
    if row is None:
        raise NotFoundError("运行不存在或不属于当前标包（拒绝跨标包操作）", details={"run": run, "lot_id": scope.lot_id, "reason": "run_not_in_lot"})
    m = json_load(row["receipt_json"], {})
    if m.get("scope") != {"project": scope.project_id, "lot": scope.lot_id}:
        raise InvalidInputError("运行标包与当前标包不一致", details={"reason": "lot_mismatch"})
    return m

def _baseline(conn: Any, scope: Scope) -> int:
    row = conn.execute("SELECT baseline_revision FROM lot_workbench_state WHERE project_id=? AND lot_id=?", (scope.project_id, scope.lot_id)).fetchone()
    return int(row[0]) if row is not None else 0

def _assert_snapshot(conn: Any, scope: Scope, paths: ProjectPaths, m: dict[str, Any]) -> None:
    current, snap = _baseline(conn, scope), int(m["baseline_revision"])
    if current != snap:
        raise StaleRevisionError("标包基线版本已推进，运行快照已过期，拒绝写入/发布", details={"reason": "stale_baseline", "snapshot_baseline": snap, "current_baseline": current})
    ref = m["source_ref"]
    src = conn.execute("SELECT version,sha256 FROM sources WHERE project_id=? AND lot_id=? AND source_doc_id=?", (scope.project_id, scope.lot_id, ref["source_doc_id"])).fetchone()
    if src is None or int(src["version"]) != int(ref["version"]) or str(src["sha256"]) != str(ref["sha256"]):
        raise StaleRevisionError("来源文档版本或摘要已变化，拒绝写入/发布", details={"reason": "source_changed"})
    parts = PurePosixPath(str(ref["relative_path"])).parts
    raw = read_work_nested_bytes(paths, scope.lot_id, list(parts[2:])) if len(parts) >= 3 else None
    if raw is None or hashlib.sha256(raw).hexdigest() != ref["sha256"]:
        raise StaleRevisionError("暂存原件缺失或摘要变化，拒绝写入/发布", details={"reason": "source_blob_changed"})

def _check_idem(conn: Any, scope: Scope, cmd: str, key: str, req_obj: Any) -> dict[str, Any] | None:
    row = _get_row(conn, scope, cmd, key) if key else None
    if row is None:
        return None
    if row["request_digest"] != digest(req_obj):
        raise IdempotencyConflictError("同一幂等键已用于不同请求内容，拒绝重放", details={"command": cmd, "idempotency_key": key})
    return {**json_load(row["receipt_json"], {}), "idempotent_replay": True}

def _dump(paths: ProjectPaths, lot_id: str, segs: list[str], payload: dict[str, Any] | bytes) -> str:
    data = payload if isinstance(payload, bytes) else (json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    write_work_nested_bytes_atomic(paths, lot_id, segs, data)
    if read_work_nested_bytes(paths, lot_id, segs) != data:
        raise InvalidStateError("制品写入后回读校验失败，已回滚事务")
    return str(paths.work_lot(lot_id).joinpath(*segs))

def _part_entry(m: dict[str, Any], part_id: str) -> dict[str, Any]:
    for e in m["parts"]:
        if e["part"] == part_id:
            return e
    raise InvalidInputError("分片编号不属于该运行", details={"part": part_id, "reason": "unknown_part"})

def _part_rows(conn: Any, scope: Scope, run_id: str) -> dict[str, dict[str, Any]]:
    rows = conn.execute("SELECT receipt_json FROM workbench_commands WHERE project_id=? AND lot_id=? AND command=? AND operation_key LIKE ?", (scope.project_id, scope.lot_id, _CMD_PART, f"{run_id}/%")).fetchall()
    return {d["part"]: d for d in (json_load(r["receipt_json"], {}) for r in rows) if isinstance(d.get("part"), str)}

def _read_published(conn: Any, scope: Scope, m: dict[str, Any]) -> list[dict[str, Any]]:
    ref = m["source_ref"]
    rows = conn.execute("SELECT chapter_id,parent_id,path,classification,classification_source,ordinal_start,ordinal_end,revision FROM tender_chapter_map WHERE project_id=? AND lot_id=? AND source_doc_id=? AND source_version=? ORDER BY ordinal_start,chapter_id",
                        (scope.project_id, scope.lot_id, ref["source_doc_id"], ref["version"])).fetchall()
    return [{"chapter_id": r["chapter_id"], "parent_id": r["parent_id"], "path": r["path"], "chapter_path": r["path"], "classification": r["classification"],
             "classification_source": r["classification_source"], "ordinal_start": int(r["ordinal_start"]), "ordinal_end": int(r["ordinal_end"]), "revision": int(r["revision"])} for r in rows]

def _parse_units(filename: str, data: bytes) -> list[dict[str, Any]]:
    parser = SourceParser()
    if len(data) > parser.max_bytes:
        raise InvalidInputError("输入文件超过解析大小上限", field="file")
    blocks, issues = parser.project_blocks(filename, data, isolate=False)
    blocking = [i for i in issues if getattr(i, "blocking", False)]
    if blocking:
        raise InvalidInputError(f"文档结构解析失败：{getattr(blocking[0], 'detail', '')}", details={"parse_code": getattr(blocking[0], "code", "")})
    units, headings = [], []
    for idx, b in enumerate(blocks):
        lvl, text = int(getattr(b, "heading_level", 0) or 0), str(getattr(b, "text", "") or "").strip()
        if lvl > 0:
            headings = [(lv, t) for lv, t in headings if lv < lvl] + [(lvl, text)]
        units.append({"id": f"U{idx + 1:04d}", "locator": str(getattr(b, "locator", "")), "kind": str(b.kind), "heading_level": lvl, "heading_path": " / ".join(t for _, t in headings), "text": text})
    if not units:
        raise InvalidInputError("文档无可切分的正文结构块")
    return units

def _split_units(units: list[dict[str, Any]], parts_count: int | None, units_per_part: int | None) -> list[list[dict[str, Any]]]:
    if parts_count is not None:
        k, n = min(max(1, int(parts_count)), len(units)), len(units)
        return [units[i * n // k:(i + 1) * n // k] for i in range(k)]
    step = max(1, min(500, int(units_per_part or 40)))
    return [units[i:i + step] for i in range(0, len(units), step)]

def _make_packet(domain: WorkDomain, run_id: str, scope: Scope, part_id: str, base_rev: int, ref: dict[str, Any], chunk: list[dict[str, Any]], info: dict[str, Any] | None = None) -> dict[str, Any]:
    if domain.packet_hook is not None:
        return domain.packet_hook(domain, run_id, scope, part_id, base_rev, ref, chunk, info or {})
    core = {"schema": "tw.work/1", "kind": domain.kind, "run": run_id, "part": part_id, "epoch": 1, "scope": {"org": "default", "project": scope.project_id, "lot": scope.lot_id},
            "revisions": {"baseline": base_rev, "source_version": ref["version"]}, "source_ref": {k: ref[k] for k in ("source_doc_id", "version", "sha256", "origin_label")},
            "targets": [{"id": u["id"], "locator": u["locator"], "kind": u["kind"], "heading_level": u["heading_level"]} for u in chunk],
            "sources": [{"id": u["id"], "doc_id": ref["source_doc_id"], "version": ref["version"], "sha256": ref["sha256"], "locator": u["locator"], "heading_path": u["heading_path"], "text": u["text"]} for u in chunk],
            "context_only": [], "limits": {"max_result_bytes": max(32768, 256 * len(chunk) + 4096), "max_items": len(chunk)}, "output_schema": domain.output_schema}
    in_d = "sha256:" + digest(core)
    tpl = {"schema": "tw.result/1", "kind": domain.kind, "run": run_id, "part": part_id, "epoch": 1, "input_digest": in_d, "skipped": [], "unread": [], "origin": {"executor": "host_agent"},
           "items": [{"unit_id": chunk[0]["id"], "chapter": "<所属章节标题>", "classification": "technical_core"}]}
    return {**core, "input_digest": in_d, "result_template": tpl, "instructions_zh": (
        "对 targets 每个 id 恰好提交一次归属：items（unit_id/chapter/classification）、skipped（unit_id/reason）或 unread 三集合互斥且并集等于本包 targets。"
        "classification 仅取 technical_core/commercial_core/template_skip。result_template.items 仅为字段示例，须替换为本片全部目标后再通过 work apply --input 提交。")}

def _load_source(conn: Any, paths: ProjectPaths, scope: Scope, file: Path | None, doc_id: str | None, *, kind: str = "tender.map") -> tuple[str, bytes, dict[str, Any] | None]:
    if bool(file is None) == bool(doc_id is None):
        raise InvalidInputError(f"{kind} 需且只需指定 --file 或 --source-doc-id 之一")
    if doc_id is not None:
        src = conn.execute("SELECT * FROM sources WHERE project_id=? AND lot_id=? AND source_doc_id=?", (scope.project_id, scope.lot_id, doc_id)).fetchone()
        if src is None:
            raise NotFoundError("指定 source_doc_id 在当前标包不存在", details={"source_doc_id": doc_id})
        loaded = load_registered_source_bytes(paths, scope, dict(src))
        if loaded is None:
            raise InvalidInputError("无法读取受管原件（路径或摘要校验未通过）")
        fn, data = loaded
        return fn, data, {"source_doc_id": src["source_doc_id"], "version": int(src["version"]), "sha256": src["sha256"], "relative_path": src["relative_path"], "origin_label": fn}
    assert file is not None
    fp = file.expanduser()
    allowed = {".docx"} if kind == "tender.map" else ({".docx", ".xlsx"} if kind == "deviation.vendor_diff" else {".docx", ".docm", ".pdf", ".txt", ".md"})
    if kind == "tender.extract":
        allowed = {".docx", ".docm", ".pdf", ".txt", ".md", ".xlsx"}
    if kind in {"outline.plan", "draft.blocks", "draft.rewrite", "draft.rubric", "gaps.fuse", "review.blind", "review.recheck"}:
        allowed = {".json", ".docx", ".pdf", ".txt", ".md"}
    if fp.is_symlink() or not fp.is_file() or fp.suffix.lower() not in allowed:
        raise InvalidInputError(f"--file 须为存在的非符号链接常规文件（支持：{', '.join(sorted(allowed))}）", field="file")
    return fp.name, fp.read_bytes(), None

def _packet_out(pkt: dict[str, Any] | None, m: dict[str, Any], engine: str, dry_run: bool, part_state: str, paths: ProjectPaths) -> dict[str, Any]:
    parts, run_id, lot = m["parts"], m["run"], m["scope"]["lot"]
    acc = [p["part"] for p in parts if p["state"] == "accepted"]
    missing = [p["part"] for p in parts if p["state"] != "accepted"]
    path = str(paths.work_lot(lot) / "agent_work" / run_id / "packets" / f"{pkt['part']}.json") if pkt else None
    nxt = ([{"actor": "agent", "type": "work_apply", "reason": "宿主完成本片后提交结果", "part": pkt["part"]}] if pkt is not None and part_state != "accepted" else
           [{"actor": "agent", "type": "work_prepare", "reason": f"领取下一片 {missing[0]}", "part": missing[0]}] if missing else
           [{"actor": "agent", "type": "work_finish", "reason": "全部片已交，执行 finish 发布", "run": run_id}] if m["state"] != "published" else
           [{"actor": "agent", "type": "work_status", "reason": "运行已发布，回读章节清单", "run": run_id}])
    ws = "published" if m["state"] == "published" else ("needs_agent" if missing else "ready")
    return {"ok": True, "dry_run": dry_run, "engine": engine, "action": "work.prepare", "schema": "tw.work.prepare/1", "run": run_id, "kind": m["kind"],
            "part": pkt["part"] if pkt else None, "epoch": pkt["epoch"] if pkt else None, "part_state": part_state, "work_state": ws, "total_parts": len(parts),
            "accepted_count": len(acc), "accepted_part_ids": acc, "missing_part_ids": missing, "input_digest": pkt["input_digest"] if pkt else None,
            "reused_part_ids": [p["part"] for p in parts if p.get("reused")],
            "rework_part_ids": [p["part"] for p in parts if not p.get("reused")],
            "packet": pkt, "packet_path": path, "next_actions": nxt, "side_effects": dict(_NO_SIDE)}

def _opt_source(domain: WorkDomain, conn: Any, paths: Any, scope: Scope, file: Path | None, source_doc_id: str | None, *, kind: str):
    if domain.source_optional and file is None and source_doc_id is None:
        return "scope-snapshot.txt", b"", None
    return _load_source(conn, paths, scope, file, source_doc_id, kind=kind)

_TEXT_KEYS = ("text", "raw_text", "quote", "source_quote", "requirement_text", "requirement", "answer_text", "effective_answer",
              "question", "instruction", "response_text", "actual", "model", "title", "issue", "fix", "evidence", "summary", "message", "body")
_NESTED_KEYS = ("reqs", "sources", "blocks", "before", "after_blocks", "gaps", "answered_gaps", "prev_findings", "tender_basis",
                "tender_sources", "snap", "existing", "targets", "unresolved_gaps", "scoring", "evs", "facts", "devs")

def _chunk_texts(value: Any, depth: int = 0, seen: set[int] | None = None) -> list[str]:
    """Safely collect body text from any domain chunk shape without assuming top-level text."""
    if depth > 8:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if value is None or isinstance(value, (int, float, bool)):
        return []
    seen = set() if seen is None else seen
    if isinstance(value, (list, tuple)):
        return [t for item in value for t in _chunk_texts(item, depth + 1, seen)]
    if not isinstance(value, dict) or id(value) in seen:
        return []
    seen.add(id(value))
    out: list[str] = []
    for key in _TEXT_KEYS:
        val = value.get(key)
        if isinstance(val, str) and val.strip():
            out.append(val)
    for key in _NESTED_KEYS:
        if key in value:
            out.extend(_chunk_texts(value[key], depth + 1, seen))
    for key, val in value.items():
        if key in _TEXT_KEYS or key in _NESTED_KEYS:
            continue
        if isinstance(val, (dict, list, tuple)):
            out.extend(_chunk_texts(val, depth + 1, seen))
    return out

def _as_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0

def _chunk_targets(chunk: list[Any]) -> int:
    total = 0
    for item in chunk:
        if isinstance(item, dict):
            if isinstance(item.get("targets"), list):
                total += len(item["targets"])
            elif isinstance(item.get("snap"), dict) and isinstance(item["snap"].get("block_ids"), list):
                total += max(1, len(item["snap"]["block_ids"]))
            else:
                total += 1
        else:
            total += 1
    return total

def _chunk_budget(chunk: list[Any]) -> tuple[int, int]:
    """Estimate page and image budgets from domain fields without touching files or DB."""
    pages = images = 0
    for item in chunk:
        if not isinstance(item, dict):
            continue
        bm = item.get("bid_meta") if isinstance(item.get("bid_meta"), dict) else {}
        vc = item.get("visual_coverage") if isinstance(item.get("visual_coverage"), dict) else {}
        images += max(_as_int(bm.get("image_count")), _as_int(vc.get("images_total")))
        p0, p1 = _as_int(item.get("page_start")), _as_int(item.get("page_end"))
        if p1:
            pages += max(1, p1 - (p0 or p1) + 1)
        elif _as_int(item.get("page")):
            pages += 1
        for key in ("targets", "sources"):
            rows = item.get(key)
            if not isinstance(rows, list):
                continue
            for row in rows:
                if isinstance(row, dict):
                    rp0, rp1 = _as_int(row.get("page_start")), _as_int(row.get("page_end")) or _as_int(row.get("page"))
                    if rp1:
                        pages += max(1, rp1 - (rp0 or rp1) + 1)
    return pages, images

def prepare_work(projects_root: Path, scope: Scope, actor: ActorContext, *, engine: str, kind: str | None = None, run: str | None = None, part: str | None = None,
                 file: Path | None = None, source_doc_id: str | None = None, parts_count: int | None = None, units_per_part: int | None = None,
                 idempotency_key: str | None = None, dry_run: bool = False, supplement_run: str | None = None,
                 merge_mode: str = "replace") -> dict[str, Any]:
    _ensure_domains()
    repo = WorkbenchRepository(projects_root)
    if run:
        with _readonly_scope(projects_root, scope, actor) as (paths, conn, _):
            m = _load_run(conn, scope, run)
            target = _part_entry(m, part)["part"] if part else next((p["part"] for p in m["parts"] if p["state"] != "accepted"), None)
            if target is None:
                return _packet_out(None, m, engine, dry_run, "none", paths)
            raw = read_work_nested_bytes(paths, scope.lot_id, ["agent_work", run, "packets", f"{target}.json"])
            if raw is None:
                raise InvalidStateError("任务包文件缺失，拒绝继续", details={"part": target})
            pkt = json.loads(raw.decode("utf-8"))
            meta = _part_entry(m, target)
            core = {k: v for k, v in pkt.items() if k not in {"input_digest", "result_template", "instructions_zh"}}
            if ("sha256:" + digest(core)) != meta["input_digest"] or pkt.get("input_digest") != meta["input_digest"]:
                raise InvalidStateError("任务包内容摘要校验失败（可能被篡改）", details={"part": target})
            return _packet_out(pkt, m, engine, dry_run, meta["state"], paths)
    if not kind or kind not in DOMAINS:
        raise InvalidInputError(f"首次 work prepare 需指定已接入的 --kind（当前支持：{', '.join(supported_kinds())}）", field="kind")
    domain = DOMAINS[kind]
    if dry_run:
        with _readonly_scope(projects_root, scope, actor) as (paths, conn, _):
            fn, data, ref = _opt_source(domain, conn, paths, scope, file, source_doc_id, kind=kind)
            if domain.prepare_hook is not None:
                chunks, info = domain.prepare_hook(
                    fn, data, parts_count, units_per_part, conn, scope,
                    {"supplement_run": supplement_run, "dry_run": True, "merge_mode": merge_mode},
                )
            else:
                chunks, info = _split_units(_parse_units(fn, data), parts_count, units_per_part), {}
            pref = ref or {"source_doc_id": "<prepare 时分配>", "version": 1, "sha256": hashlib.sha256(data).hexdigest(), "origin_label": fn}
            planned_parts = []
            for i, c in enumerate(chunks):
                pages, images = _chunk_budget(c)
                planned_parts.append({"part": f"P{i + 1}", "unit_count": len(c), "chars": sum(len(t) for t in _chunk_texts(c)),
                                      "target_count": _chunk_targets(c), "page_budget": pages, "image_budget": images})
            out = {"ok": True, "dry_run": True, "engine": engine, "action": "work.prepare", "kind": kind, "work_state": "planned", "would_write": False,
                   "total_parts": len(chunks), "total_units": sum(len(c) for c in chunks), "baseline_revision": _baseline(conn, scope), "source_ref": pref,
                   "planned_parts": planned_parts,
                   "total_chars": sum(p["chars"] for p in planned_parts), "total_targets": sum(p["target_count"] for p in planned_parts),
                   "total_page_budget": sum(p["page_budget"] for p in planned_parts), "total_image_budget": sum(p["image_budget"] for p in planned_parts),
                   "side_effects": dict(_NO_SIDE), "message": "预演完成：未写入数据库、未落盘任务包或收据、未调用模型"}
            out.update(info.get("plan_extra") or {})
            return out
    with _rw_tx(repo, scope, actor) as (paths, conn, _):
        prep_req = {"kind": kind, "project": scope.project_id, "lot": scope.lot_id, "file": str(file.expanduser().resolve()) if file else None,
                    "source_doc_id": source_doc_id, "parts": parts_count, "units_per_part": units_per_part,
                    "supplement_run": supplement_run, "merge_mode": merge_mode}
        if idempotency_key and (replay := _check_idem(conn, scope, _CMD_PREPARE, idempotency_key, prep_req)):
            return {**replay, "ok": True, "dry_run": False}
        run_id = "R-" + uuid.uuid4().hex[:16].upper()
        fn, data, ref = _opt_source(domain, conn, paths, scope, file, source_doc_id, kind=kind)
        extra_kw = {"supplement_run": supplement_run, "dry_run": False, "run_id": run_id, "merge_mode": merge_mode}
        if domain.prepare_hook is not None:
            chunks, info = domain.prepare_hook(fn, data, parts_count, units_per_part, conn, scope, extra_kw)
        else:
            chunks, info = _split_units(_parse_units(fn, data), parts_count, units_per_part), {}
        if ref is None:
            suffix, sha = Path(fn).suffix.lower(), hashlib.sha256(data).hexdigest()
            rel = f"02_work/{scope.lot_id}/agent_work/{run_id}/source{suffix}"
            _dump(paths, scope.lot_id, ["agent_work", run_id, f"source{suffix}"], data)
            key = source_key(fn)
            ver, sup = next_source_version(conn, scope, key)
            doc_id = f"SRC-{run_id[2:]}"
            skind = info.get("source_kind") or ("addendum" if kind == "tender.addendum" else "procurement")
            conn.execute("INSERT INTO sources(project_id,lot_id,source_doc_id,source_key,version,version_label,source_kind,relative_path,origin_label,sha256,ingest_state,ext_json,supersedes_source_doc_id,operator,created_at,org_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (scope.project_id, scope.lot_id, doc_id, key, ver, f"v{ver}.0", skind, rel, fn, sha, "registered", json_dump({"origin": "agent_work", "work_run": run_id}), sup, actor.operator, iso(), "default"))
            ref = {"source_doc_id": doc_id, "version": ver, "sha256": sha, "relative_path": rel, "origin_label": fn}
        base_rev = _baseline(conn, scope)
        pkts = [_make_packet(domain, run_id, scope, f"P{i + 1}", base_rev, ref, c, info) for i, c in enumerate(chunks)]
        metas = [{"part": p["part"], "epoch": 1, "state": "issued", "input_digest": p["input_digest"], "unit_ids": [t["id"] for t in p["targets"]], "max_result_bytes": p["limits"]["max_result_bytes"]} for p in pkts]
        m = {"schema": "tw.work.run/1", "run": run_id, "kind": kind, "engine": engine, "owner": actor.operator, "scope": {"project": scope.project_id, "lot": scope.lot_id},
             "state": "issued", "version": 1, "publish_version": 0, "baseline_revision": base_rev, "snapshot_baseline_revision": base_rev, "source_ref": ref, "parts": metas,
             "extra": info.get("run_extra") or {}, "created_at": iso()}
        reused_recs = domain.reuse_parts(pkts, m) if domain.reuse_parts is not None else {}
        for rpart, rrec in reused_recs.items():
            _dump(paths, scope.lot_id, ["agent_work", run_id, "receipts", f"{rpart}-e1.json"], rrec)
            _save_row(conn, scope, m["owner"], _CMD_PART, f"{run_id}/{rpart}", rrec["candidate_digest"], rrec)
            for pm in m["parts"]:
                if pm["part"] == rpart:
                    pm.update({"state": "accepted", "reused": True, "result_digest": rrec["result_digest"]})
        if all(pm["state"] == "accepted" for pm in m["parts"]):
            m["state"] = "ready"
        _save_row(conn, scope, actor.operator, _CMD_RUN, run_id, digest({"run": run_id, "at": m["created_at"]}), m)
        for p in pkts:
            _dump(paths, scope.lot_id, ["agent_work", run_id, "packets", f"{p['part']}.json"], p)
        first = next((p for p in pkts if _part_entry(m, p["part"])["state"] != "accepted"), None)
        out = _packet_out(first, m, engine, False, _part_entry(m, first["part"])["state"] if first else "none", paths)
        for k, v in {**(info.get("plan_extra") or {}), **(info.get("prepare_extra") or {})}.items():
            if k in out and isinstance(out[k], dict) and isinstance(v, dict):
                out[k] = {**out[k], **v}
            else:
                out[k] = v
        if idempotency_key:
            _save_row(conn, scope, actor.operator, _CMD_PREPARE, idempotency_key, digest(prep_req), out)
        return out

def _check_items(domain: WorkDomain, meta: dict[str, Any], result: dict[str, Any], raw_bytes: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    if raw_bytes > int(meta["max_result_bytes"]):
        raise InvalidInputError("结果字节数超过该分片上限", details={"max_result_bytes": meta["max_result_bytes"]})
    items, skipped, unread = result.get("items"), result.get("skipped") or [], result.get("unread") or []
    if not isinstance(items, list) or not isinstance(skipped, list) or not isinstance(unread, list):
        raise InvalidInputError("result.items 必须为数组，skipped/unread 如提供也必须为数组")
    n_items = [domain.validate_item(x) for x in items]
    n_skipped: list[dict[str, Any]] = []
    for s in skipped:
        if not isinstance(s, dict) or set(s) != {"unit_id", "reason"} or not isinstance(s["unit_id"], str) or not isinstance(s["reason"], str) or len(s["reason"].strip()) < 2:
            raise InvalidInputError("skipped 元素须为 {unit_id, reason} 且 reason 非空（≥2 字符）")
        n_skipped.append({"unit_id": s["unit_id"], "reason": s["reason"].strip()[:300]})
    n_unread: list[str] = []
    for u in unread:
        uid = u if isinstance(u, str) else (u.get("unit_id") if isinstance(u, dict) else None)
        if not isinstance(uid, str):
            raise InvalidInputError("unread 元素须为 unit_id 字符串或含 unit_id 的对象")
        n_unread.append(uid)
    a_s, s_s, u_s = {i["unit_id"] for i in n_items}, {s["unit_id"] for s in n_skipped}, set(n_unread)
    exp, union, ov = set(meta["unit_ids"]), a_s | s_s | u_s, (a_s & s_s) | (a_s & u_s) | (s_s & u_s)
    if len(n_items) != len(a_s) or len(n_skipped) != len(s_s) or len(n_unread) != len(u_s) or ov or union != exp:
        raise InvalidInputError("提交集合不满足 items ∪ skipped ∪ unread 互斥且等于本片 targets", details={"missing_unit_ids": sorted(exp - union)[:20], "unknown_unit_ids": sorted(union - exp)[:20], "overlap_unit_ids": sorted(ov)[:20]})
    return n_items, n_skipped, n_unread

def _apply_out(r: dict[str, Any], m: dict[str, Any], engine: str, dry_run: bool, replay: bool) -> dict[str, Any]:
    acc = [p["part"] for p in m["parts"] if p["state"] == "accepted"]
    rem = [p["part"] for p in m["parts"] if p["state"] != "accepted"]
    nxt = [{"actor": "agent", "type": "work_finish", "reason": "全部片已提交，执行 finish 发布", "run": m["run"]}] if not rem else [{"actor": "agent", "type": "work_prepare", "reason": f"领取下一片 {rem[0]}", "part": rem[0]}]
    clean = {k: v for k, v in r.items() if k not in {"items", "skipped", "unread", "origin_declared", "ok"}}
    return {"ok": True, "dry_run": dry_run, "engine": engine, **clean, "idempotent_replay": replay, "work_state": "ready" if not rem else "needs_agent",
            "accepted_count": len(acc), "accepted_part_ids": acc, "remaining_part_ids": rem, "llm_invocations_added": 0, "next_actions": nxt}

def apply_work(projects_root: Path, scope: Scope, actor: ActorContext, *, result: dict[str, Any], raw_bytes: int, engine: str, idempotency_key: str | None,
               cli_run: str | None = None, cli_part: str | None = None, dry_run: bool = False) -> dict[str, Any]:
    if not isinstance(result, dict) or result.get("schema") not in (None, "tw.result/1"):
        raise InvalidInputError("结果须为 schema=tw.result/1 的 JSON 对象")
    for fn, cv in (("run", cli_run), ("part", cli_part)):
        if cv and result.get(fn) and str(result[fn]) != cv:
            raise InvalidInputError(f"结果 {fn} 与命令行参数不一致", field=fn)
    run_id, part_id = str(result.get("run") or cli_run or ""), str(result.get("part") or cli_part or "")
    if not run_id or not part_id:
        raise InvalidInputError("apply 需明确 run 与 part（在结果 JSON 或 --run/--part 中提供）")
    _ensure_domains()
    repo = WorkbenchRepository(projects_root)
    cm = _readonly_scope(projects_root, scope, actor) if dry_run else _rw_tx(repo, scope, actor)
    with cm as (paths, conn, _):
        m = _load_run(conn, scope, run_id)
        if result.get("kind") and result["kind"] != m["kind"]:
            raise InvalidInputError("结果 kind 与运行不一致", details={"reason": "kind_mismatch"})
        rs = result.get("scope")
        if isinstance(rs, dict):
            rp, rl = rs.get("project", rs.get("project_id")), rs.get("lot", rs.get("lot_id"))
            if (rp is not None and rp != scope.project_id) or (rl is not None and rl != scope.lot_id):
                raise InvalidInputError("结果 scope 与当前标包不一致（拒绝跨标包提交）", details={"reason": "lot_mismatch"})
        meta = _part_entry(m, part_id)
        ep = result.get("epoch", meta["epoch"])
        if isinstance(ep, bool) or not isinstance(ep, int) or ep != int(meta["epoch"]):
            raise StaleRevisionError("分片 epoch 已过期或与当前片不一致（旧片拒收）", details={"reason": "stale_epoch", "expected_epoch": meta["epoch"], "got_epoch": ep})
        if not result.get("input_digest") or result["input_digest"] != meta["input_digest"]:
            raise StaleRevisionError("input_digest 与派发分片不匹配（错片/错标包/旧片拒收）", details={"reason": "input_digest_mismatch", "part": part_id})
        dom = DOMAINS[m["kind"]]
        body = {k: result.get(k) for k in ("items", "skipped", "unread", "epoch", "input_digest", "requirements", "diff", "timeline", "candidates", "gaps", "matches", "rows", "table_mode", "force_row_by_row", "bidder_role", "out_name", "table_responses", "row_coverage", "nodes", "blocks", "rewrites", "proof", "findings", "checked_ids", "unverified_scope", "visual_coverage", "reviewer", "reviewer_session", "writer_session", "independence", "independent_review", "independent", "review_mode", "mode", "pending_independent_review", "dispositions", "decisions", "human_decisions", "round", "self_review", "subagent")}
        cdig = digest({"run": run_id, "part": part_id, "body": body})
        ikey = idempotency_key or f"auto:{run_id}:{part_id}:{cdig}"
        req_obj = {"action": "work.apply", "run": run_id, "part": part_id, "candidate_digest": cdig}
        if (replay := _check_idem(conn, scope, _CMD_APPLY, ikey, req_obj)) is not None:
            return {**replay, "ok": True, "dry_run": dry_run, "version": m["version"], "engine": engine}
        if m["state"] == "published":
            raise InvalidStateError("运行已发布，分片已封存，拒绝继续写入", details={"reason": "run_published"})
        _assert_snapshot(conn, scope, paths, m)
        existing = _get_row(conn, scope, _CMD_PART, f"{run_id}/{part_id}")
        if existing is not None:
            if existing["request_digest"] == cdig:
                return _apply_out(json_load(existing["receipt_json"], {}), m, engine, dry_run, True)
            raise InvalidInputError("该分片已提交不同候选，拒绝重复交片覆盖", code="IDEMPOTENCY_CONFLICT", details={"reason": "part_already_accepted"})
        extra: dict[str, Any] = {}
        if dom.check_part is not None:
            n_items, n_sk, n_un, extra = dom.check_part(conn, scope, paths, m, meta, result, raw_bytes)
        else:
            n_items, n_sk, n_un = _check_items(dom, meta, result, raw_bytes)
        if dry_run:
            return {"ok": True, "dry_run": True, "engine": engine, "action": "work.apply", "run": run_id, "part": part_id, "epoch": ep, "would_accept": True, "version": m["version"],
                    "idempotent_replay": False, "item_count": len(n_items), "skipped_count": len(n_sk), "unread_count": len(n_un), "work_state": "validated_preview",
                    "llm_invocations_added": 0, "side_effects": dict(_NO_SIDE), "message": "预验通过：未写入数据库、候选、收据文件或模型日志"}
        nver, rid = int(m["version"]) + 1, "WRC-" + uuid.uuid4().hex[:14].upper()
        full = {"schema": "tw.receipt/1", "receipt_id": rid, "action": "work.apply", "engine": engine, "run": run_id, "part": part_id, "epoch": ep, "kind": m["kind"], "scope": m["scope"],
                "input_digest": meta["input_digest"], "result_digest": "sha256:" + cdig, "idempotency_key": ikey, "actor": actor.operator, "owner": m["owner"], "version": nver,
                "accepted_at": iso(), "item_count": len(n_items), "skipped_count": len(n_sk), "unread_count": len(n_un), "validated": True,
                "items": n_items, "skipped": n_sk, "unread": n_un, "domain_result": extra, "origin_declared": result.get("origin") if isinstance(result.get("origin"), dict) else {}}
        pub = {k: v for k, v in full.items() if k not in {"items", "skipped", "unread", "origin_declared", "domain_result"}}
        _dump(paths, scope.lot_id, ["agent_work", run_id, "receipts", f"{part_id}-e{ep}.json"], full)
        _save_row(conn, scope, m["owner"], _CMD_PART, f"{run_id}/{part_id}", cdig, full)
        _save_row(conn, scope, m["owner"], _CMD_APPLY, ikey, digest(req_obj), pub)
        for p in m["parts"]:
            if p["part"] == part_id:
                p.update({"state": "accepted", "result_digest": full["result_digest"]})
        m["version"] = nver
        if all(p["state"] == "accepted" for p in m["parts"]):
            m["state"] = "ready"
        _save_row(conn, scope, m["owner"], _CMD_RUN, run_id, digest({"run": run_id, "v": nver}), m, upsert=True)
        return _apply_out(pub, m, engine, False, False)

def _collect(conn: Any, scope: Scope, paths: ProjectPaths, m: dict[str, Any], recs: dict[str, dict[str, Any]]) -> dict[str, Any]:
    _assert_snapshot(conn, scope, paths, m)
    missing = [p["part"] for p in m["parts"] if p["part"] not in recs]
    if missing:
        raise InvalidStateError(f"缺少 {len(missing)} 个未提交分片，拒绝发布", details={"reason": "missing_parts", "missing_part_ids": missing, "accepted_count": len(m["parts"]) - len(missing), "total_parts": len(m["parts"])})
    ordered, sk_all, un_all, seen, idx = [], [], [], set(), 0
    for p in m["parts"]:
        r = recs[p["part"]]
        if int(r["epoch"]) != int(p["epoch"]) or r["input_digest"] != p["input_digest"]:
            raise StaleRevisionError("已交片收据 epoch/输入摘要与当前清单不一致（过期片拒发）", details={"reason": "stale_part_receipt", "part": p["part"]})
        by_uid, sk_map = {i["unit_id"]: i for i in r["items"]}, {s["unit_id"]: s for s in r["skipped"]}
        for uid in p["unit_ids"]:
            if uid in seen:
                raise InvalidStateError("分片目标存在跨片重复单元，拒绝发布", details={"unit_id": uid})
            seen.add(uid)
            ordered.append((idx, by_uid[uid])) if uid in by_uid else (sk_all.append(sk_map[uid]) if uid in sk_map else un_all.append(uid))
            idx += 1
    if un_all and not DOMAINS[m["kind"]].allow_unread:
        raise InvalidStateError("存在未读单元（unread），不能冒充全集正式发布", details={"reason": "unread_units", "unread_unit_ids": un_all[:50]})
    return {"ordered": ordered, "skipped": sk_all, "unread": un_all}

def _publish(conn: Any, scope: Scope, m: dict[str, Any], chapters: list[dict[str, Any]]) -> None:
    ref = m["source_ref"]
    conn.execute("DELETE FROM tender_chapter_map WHERE project_id=? AND lot_id=? AND source_doc_id=? AND source_version=?", (scope.project_id, scope.lot_id, ref["source_doc_id"], ref["version"]))
    for ch in chapters:
        conn.execute("INSERT INTO tender_chapter_map(project_id,lot_id,source_doc_id,source_version,chapter_id,parent_id,path,ordinal_start,ordinal_end,classification,classification_source,source_ranges_json,template_anchors_json,revision) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
                     (scope.project_id, scope.lot_id, ref["source_doc_id"], ref["version"], ch["chapter_id"], ch["parent_id"], ch["path"], ch["ordinal_start"], ch["ordinal_end"], ch["classification"], ch["classification_source"], json_dump([[ch["ordinal_start"], ch["ordinal_end"]]]), "[]"))

def _fin_next(scope: Scope, root: Path) -> list[dict[str, Any]]:
    cmd = f"tw --root {root} --json tender view -p {scope.project_id} -l {scope.lot_id}"
    ccmd = f"tw --root {root} --json tender confirm-scope -p {scope.project_id} -l {scope.lot_id} --scope all --confirmed-by <具名自然人>"
    return [{"type": "read_back", "reason": "回读已发布条款、时间线与章节清单（tender view 或 work status）", "suggested_command": cmd, "command": cmd},
            {"type": "human_scope_confirm", "reason": "由具名自然人核对条款与未读缺口后确认招标范围（tender confirm-scope）", "suggested_command": ccmd, "command": ccmd}]

def finish_work(projects_root: Path, scope: Scope, actor: ActorContext, *, run_id: str, engine: str, idempotency_key: str | None = None, dry_run: bool = False) -> dict[str, Any]:
    _ensure_domains()
    repo = WorkbenchRepository(projects_root)
    cm = _readonly_scope(projects_root, scope, actor) if dry_run else _rw_tx(repo, scope, actor)
    with cm as (paths, conn, _):
        m = _load_run(conn, scope, run_id)
        if m["state"] == "published":
            saved = m.get("last_finish_receipt") or {}
            if idempotency_key and idempotency_key != saved.get("idempotency_key"):
                raise InvalidStateError("运行已完成发布，拒绝用新幂等键重复发布增版本", details={"reason": "already_published", "publish_version": m["publish_version"]})
            live = _read_published(conn, scope, m) or saved.get("chapters") or []
            extra_rep = (DOMAINS[m["kind"]].read_extra(conn, scope, m) or {}) if DOMAINS[m["kind"]].read_extra else {}
            return {**saved, **extra_rep, "ok": True, "dry_run": dry_run, "idempotent_replay": True, "work_state": "published", "chapter_count": len(live), "chapters": live, "chapter_map": live, "llm_invocations_added": 0, "next_actions": saved.get("next_actions") or _fin_next(scope, projects_root)}
        recs = _part_rows(conn, scope, run_id)
        dom = DOMAINS[m["kind"]]
        if dom.publish_domain is not None:
            missing = [p["part"] for p in m["parts"] if p["part"] not in recs]
            if missing:
                raise InvalidStateError(f"缺少 {len(missing)} 个未提交分片，拒绝发布", details={"reason": "missing_parts", "missing_part_ids": missing, "accepted_count": len(m["parts"]) - len(missing), "total_parts": len(m["parts"])})
            _assert_snapshot(conn, scope, paths, m)
            for p in m["parts"]:
                r = recs[p["part"]]
                if int(r["epoch"]) != int(p["epoch"]) or r["input_digest"] != p["input_digest"]:
                    raise StaleRevisionError("已交片收据 epoch/输入摘要与当前清单不一致", details={"reason": "stale_part_receipt", "part": p["part"]})
            pv, fkey = int(m["publish_version"]) + 1, idempotency_key or f"finish:{run_id}:{int(m['publish_version']) + 1}"
            pub_out = dom.publish_domain(paths, conn, scope, actor, m, recs, dry_run=dry_run, engine=engine, operation_key=fkey, projects_root=projects_root)
            if dry_run:
                return {"ok": True, "dry_run": True, "engine": engine, "action": "work.finish", "run": run_id, "kind": m["kind"], "work_state": "ready", "publish_version": m["publish_version"], "llm_invocations_added": 0, "side_effects": dict(_NO_SIDE), **pub_out}
            prev_base = int(m["baseline_revision"])
            new_base = int(pub_out["baseline_revision"])
            built = pub_out.get("chapters") or _read_published(conn, scope, m)
            rpath = str(paths.work_lot(scope.lot_id) / "agent_work" / run_id / "receipts" / "finish.json")
            nexts = pub_out.pop("next_actions", None) or _fin_next(scope, projects_root)
            res = {"ok": True, "dry_run": False, "engine": engine, "action": "work.finish", "schema": "tw.receipt/1", "receipt_id": "WRF-" + uuid.uuid4().hex[:14].upper(), "run": run_id,
                   "kind": m["kind"], "scope": m["scope"], "work_state": "published", "actor": actor.operator, "publish_version": pv, "previous_baseline_revision": prev_base, "baseline_revision": new_base,
                   "result_digest": "sha256:" + digest([recs[p["part"]]["result_digest"] for p in m["parts"]]), "chapter_count": len(built), "source_ref": m["source_ref"],
                   "skipped": [sk for p in m["parts"] for sk in (recs[p["part"]].get("skipped") or [])],
                   "invalidated_downstream": ["deviation", "draft"], "llm_invocations_added": 0, "receipt_path": rpath, "idempotency_key": fkey, "created_at": iso(),
                   "chapters": built, "chapter_map": built, "next_actions": nexts, **pub_out}
            _dump(paths, scope.lot_id, ["agent_work", run_id, "receipts", "finish.json"], res)
            if built:
                res["chapter_map_path"] = _dump(paths, scope.lot_id, ["agent_work", run_id, "chapter_map.json"], {"run": run_id, "publish_version": pv, "chapters": built})
            _save_row(conn, scope, m["owner"], _CMD_FINISH, fkey, digest({"run": run_id, "pv": pv}), res)
            m.update({"state": "published", "publish_version": pv, "baseline_revision": new_base, "last_finish_receipt": res})
            _save_row(conn, scope, m["owner"], _CMD_RUN, run_id, digest({"run": run_id, "pv": pv}), m, upsert=True)
            return {**res, "idempotent_replay": False}
        cov = _collect(conn, scope, paths, m, recs)
        built = DOMAINS[m["kind"]].build_chapters(cov["ordered"])
        if not built:
            raise InvalidStateError("没有可发布的章节映射结果")
        prev_base = int(m["baseline_revision"])
        if dry_run:
            return {"ok": True, "dry_run": True, "engine": engine, "action": "work.finish", "run": run_id, "kind": m["kind"], "work_state": "ready", "would_publish": True, "publish_version": m["publish_version"],
                    "previous_baseline_revision": prev_base, "chapter_count": len(built), "chapters_preview": built, "llm_invocations_added": 0, "side_effects": dict(_NO_SIDE),
                    "message": "预演完成：全集与快照核对通过，未写入章节表、未推进基线版本、未落盘收据"}
        new_base = WorkbenchRepository.bump(conn, scope, "baseline_revision", expected=prev_base)
        pv, fkey = int(m["publish_version"]) + 1, idempotency_key or f"finish:{run_id}:{int(m['publish_version']) + 1}"
        rpath = str(paths.work_lot(scope.lot_id) / "agent_work" / run_id / "receipts" / "finish.json")
        res = {"ok": True, "dry_run": False, "engine": engine, "action": "work.finish", "schema": "tw.receipt/1", "receipt_id": "WRF-" + uuid.uuid4().hex[:14].upper(), "run": run_id,
               "kind": m["kind"], "scope": m["scope"], "work_state": "published", "actor": actor.operator, "publish_version": pv, "previous_baseline_revision": prev_base, "baseline_revision": new_base,
               "result_digest": "sha256:" + digest([recs[p["part"]]["result_digest"] for p in m["parts"]]), "chapter_count": len(built), "source_ref": m["source_ref"], "skipped": cov["skipped"],
               "pending_confirmations": ["招标范围人工确认（后续切片）"], "invalidated_downstream": [], "llm_invocations_added": 0, "receipt_path": rpath, "idempotency_key": fkey, "created_at": iso(),
               "chapters": built, "chapter_map": built, "next_actions": _fin_next(scope, projects_root)}
        _publish(conn, scope, m, built)
        _dump(paths, scope.lot_id, ["agent_work", run_id, "receipts", "finish.json"], res)
        res["chapter_map_path"] = _dump(paths, scope.lot_id, ["agent_work", run_id, "chapter_map.json"], {"run": run_id, "publish_version": pv, "chapters": built})
        _save_row(conn, scope, m["owner"], _CMD_FINISH, fkey, digest({"run": run_id, "pv": pv}), res)
        m.update({"state": "published", "publish_version": pv, "baseline_revision": new_base, "last_finish_receipt": res})
        _save_row(conn, scope, m["owner"], _CMD_RUN, run_id, digest({"run": run_id, "pv": pv}), m, upsert=True)
        return {**res, "idempotent_replay": False}

def _ws(m: dict[str, Any]) -> str:
    return "published" if m["state"] == "published" else ("ready" if all(p["state"] == "accepted" for p in m["parts"]) else "needs_agent")

def status_work(projects_root: Path, scope: Scope, actor: ActorContext, *, run_id: str | None, engine: str) -> dict[str, Any]:
    _ensure_domains()
    with _readonly_scope(projects_root, scope, actor) as (paths, conn, _):
        if not run_id:
            rows = conn.execute("SELECT receipt_json FROM workbench_commands WHERE project_id=? AND lot_id=? AND command=? ORDER BY created_at DESC LIMIT 50", (scope.project_id, scope.lot_id, _CMD_RUN)).fetchall()
            runs = [{"run": m["run"], "kind": m["kind"], "work_state": _ws(m), "total_parts": len(m["parts"]), "accepted_count": sum(1 for p in m["parts"] if p["state"] == "accepted"), "publish_version": m["publish_version"], "version": m["version"]} for m in (json_load(r["receipt_json"], {}) for r in rows)]
            return {"ok": True, "engine": engine, "action": "work.status", "runs": runs, "run_count": len(runs)}
        m = _load_run(conn, scope, run_id)
        recs = _part_rows(conn, scope, run_id)
        acc, missing, stale, precs, unread = [], [], [], [], []
        for p in m["parts"]:
            r = recs.get(p["part"])
            if r is not None and p["state"] == "accepted" and int(r["epoch"]) == int(p["epoch"]) and r["input_digest"] == p["input_digest"]:
                acc.append(p["part"])
                unread.extend(r.get("unread") or [])
                precs.append({k: r.get(k) for k in ("receipt_id", "part", "epoch", "input_digest", "result_digest", "idempotency_key", "version", "item_count", "skipped_count", "accepted_at")})
            else:
                if r is not None:
                    stale.append(p["part"])
                missing.append(p["part"])
        live_b, ws, cur = _baseline(conn, scope), _ws(m), (missing[0] if missing else None)
        chs = _read_published(conn, scope, m) if ws == "published" else []
        dom = DOMAINS.get(m["kind"])
        dom_extra = (dom.read_extra(conn, scope, m) or {}) if (dom and dom.read_extra) else {}
        nxt = [{"actor": "agent", "type": "work_prepare", "reason": f"续取下一片 {cur}", "part": cur}] if cur else ([{"actor": "agent", "type": "work_finish", "reason": "全集已交，执行 finish 发布", "run": run_id}] if ws == "ready" else _fin_next(scope, projects_root))
        return {"ok": True, "engine": engine, "action": "work.status", "schema": "tw.work.status/1", "run": run_id, "kind": m["kind"], "work_state": ws, "state": m["state"], "scope": m["scope"],
                "version": m["version"], "publish_version": m["publish_version"], "baseline_revision": live_b, "snapshot_baseline_revision": m["snapshot_baseline_revision"],
                "snapshot_stale": ws != "published" and live_b != int(m["baseline_revision"]), "total_parts": len(m["parts"]), "accepted_count": len(acc), "accepted_part_ids": acc,
                "missing_part_ids": missing, "current_part": cur, "stale_part_ids": stale, "unread_unit_ids": unread, "failed_part_ids": [], "needs_human": ws == "published",
                "part_receipts": precs, "chapters": chs, "chapter_map": chs, "llm_invocations_added": 0, "next_actions": nxt,
                "receipts_dir": str(paths.work_lot(scope.lot_id) / "agent_work" / run_id / "receipts"), **dom_extra}
