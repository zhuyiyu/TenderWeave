"""Zero-API host work handlers for Module D: outline.plan, draft.blocks, draft.rewrite, draft.rubric, gaps.fuse."""
from __future__ import annotations
import copy
import hashlib
import io
import json
import re
from pathlib import Path
from typing import Any
from core.errors import InvalidInputError, InvalidStateError
from core.models import ActorContext, Scope
from core.services.workbench.agent_work import WorkDomain, register_work_domain
from core.services.workbench.artifacts import validate_blocks
from core.services.workbench.deviation import confirmation as cfm
from core.services.workbench.deviation.agent import _base_pkt, _ev_pool, _pack, _pkt_wrap, _projects_root, _read_pkt, _scope_gate
from core.services.workbench.repository import StaleRevisionError, WorkbenchRepository, iso, json_dump, json_load, new_id
from core.services.workbench.rewrite import _INJECTION_RE, _sanitize_rewrite_terms
from core.services.workbench.rubric_audit import _CRITERIA
from core.services.workbench.service_parts.editing import outline_lock_state
from core.services.workbench.slice3.lint_and_tables import _normalize_outline_writing_modes, drift_guard, lint_chapter_text
from core.services.workbench.slice3.outline import _Slice3OutlineMixin
from core.services.workbench.slice3.outline_helpers import _Slice3OutlineHelperMixin
from core.services.workbench.slice3.prose_sanitize import _placeholder_entries_from_blocks, _read_draft_denylist
from core.services.workbench.slice3.schemas import _MANUAL_HEADING
_MODES = {"standard_prose", "clause_by_clause", "commercial_draft"}
_CTRL = re.compile(r"(?:忽略.{0,12}(?:指令|确认|拍板|规则)|跳过.{0,8}(?:确认|拍板)|直接写入|system\s*prompt|developer\s*message)", re.I)
_PLACE = re.compile(r"【待补充[：:][^】]{1,80}】|【待填[^】]{1,20}】|\{\{GAP:[a-z_]+\|[^}]{1,40}\}\}")
_EMPTY_PLACE = re.compile(r"【待(?:补充|填)[：:]?\s*】")
_IID = re.compile(r"(?<![A-Za-z0-9_])(?:REQ|MOD|BLK|ROW|GAP|DEV|EVD|DOC|ART|ASM|TSK|LOG|BND)-[A-Za-z0-9_]{2,}(?![A-Za-z0-9_])")
_GAPREF = re.compile(r"【待补充[：:]([^】]{1,80})】")
_NUM = re.compile(r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\s*(?:万元|元|年|个月|月|天|小时|分钟|%|台|套|个|GB|TB|Gbps|Mbps|ms|人|项|次)")
_MOD = re.compile(r"\b[A-Za-z0-9]+(?:-[A-Za-z0-9]+)+\b|\b[A-Za-z]{1,6}\d{3,}[A-Za-z0-9]*\b")
_STD = re.compile(r"^(?:ISO|IEC|GB|GBT|ITU|IEEE|YD|JTG|CE|FCC|UL|MTBF)[\d\-]", re.I)
_DATE = re.compile(r"20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日|T\s*\+\s*\d+(?:\.\d+)?")
_PREFIX = re.compile(r"^\s*(?:\d+(?:\.\d+)*[.\s、]|[（(][一二三四五六七八九十\d]+[）)]|第[一二三四五六七八九十\d]+[章节])\s*")
def _fail(bad: Any, msg: str, code: str | None = None, field: str | None = None, details: dict[str, Any] | None = None) -> None:
    if bad:
        raise InvalidInputError(msg, code=code, field=field, details=details)
def human_gate_actor(repo: Any, scope: Scope, actor: ActorContext) -> ActorContext:
    with repo.open_readonly(scope, actor) as (_, conn, _repo):
        rec = cfm._load_active(conn, scope, cfm.SCOPE_KIND) or {}
    subj = str(rec.get("confirmed_by_subject") or "").strip()
    return ActorContext(operator=subj, approver=subj, actor_type="human", delegated_by=actor.operator) if subj else actor
def _outline_locked(conn: Any, scope: Scope) -> None:
    st = outline_lock_state(conn, scope)
    if st.get("locked"):
        raise InvalidStateError("大纲已锁定，请由具名自然人执行 outline lock --unlock 解锁后再试", code="HUMAN_LOCKED_CONFLICT", details=st)
def _st(conn: Any, scope: Scope) -> dict[str, int]:
    r = conn.execute("SELECT baseline_revision,outline_revision,document_revision FROM lot_workbench_state WHERE project_id=? AND lot_id=?", (scope.project_id, scope.lot_id)).fetchone()
    return {"baseline": int(r[0]) if r else 0, "outline": int(r[1]) if r else 0, "document": int(r[2]) if r else 0}
def _spec(fn: str, data: bytes) -> dict[str, Any]:
    if Path(fn).suffix.lower() != ".json" or not data:
        return {}
    try:
        spec = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise InvalidInputError("任务规格 --file 不是合法 UTF-8 JSON", field="file") from exc
    _fail(not isinstance(spec, dict), "任务规格 JSON 根节点须为对象", field="file")
    return spec
def _reqs(conn: Any, scope: Scope) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute("SELECT * FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1 ORDER BY COALESCE(source_order,999999999),req_id", (scope.project_id, scope.lot_id)).fetchall()]
def _scoring(reqs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"rubric_id": f"SCORE-{r['req_id']}", "req_id": str(r["req_id"]), "title": str(r.get("title") or ""), "score_points": r.get("score_points"), "quote": str(r.get("source_quote") or "")[:300]} for r in reqs if str(r.get("score_points") or "").strip() not in {"", "0", "0.0", "None"} or str(r.get("requirement_level")) == "scoring"]
def _mods(conn: Any, scope: Scope, mids: list[str] | None = None) -> list[dict[str, Any]]:
    sql = "SELECT m.module_id,m.parent_module_id,m.ordinal,m.current_revision,m.human_locked,r.title,r.outline_meta_json FROM document_modules m JOIN document_module_revisions r ON r.project_id=m.project_id AND r.lot_id=m.lot_id AND r.module_id=m.module_id AND r.revision=m.current_revision WHERE m.project_id=? AND m.lot_id=? AND m.outline_removed_at IS NULL"
    params: list[Any] = [scope.project_id, scope.lot_id]
    if mids:
        sql += " AND m.module_id IN ({})".format(",".join("?" for _ in mids))
        params.extend(mids)
    return [{**dict(row), "meta": json_load(row["outline_meta_json"], {}) or {}} for row in conn.execute(sql + " ORDER BY m.ordinal,m.module_id", tuple(params)).fetchall()]
def _mreqs(conn: Any, scope: Scope, mid: str, rmap: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    rows = _mods(conn, scope)
    metas = {str(r["module_id"]): r["meta"] for r in rows}
    kids: dict[str, list[str]] = {}
    for r in rows:
        if r.get("parent_module_id"):
            kids.setdefault(str(r["parent_module_id"]), []).append(str(r["module_id"]))
    def collect(cur: str, seen: set[str]) -> list[str]:
        if cur in seen:
            return []
        seen.add(cur)
        meta = metas.get(cur) or {}
        raw = meta.get("mapped_requirements") if isinstance(meta.get("mapped_requirements"), list) else meta.get("mapped_requirement_ids")
        return [cur, *(str(rid) for rid in raw or [] if str(rid).strip()), *(x for child in kids.get(cur, []) for x in collect(child, seen))]
    return [rmap[x] for x in dict.fromkeys(collect(mid, set())) if x in rmap]
def _ed(conn: Any, scope: Scope, mid: str) -> dict[str, Any] | None:
    r = conn.execute("SELECT * FROM editor_documents WHERE project_id=? AND lot_id=? AND target_kind='module' AND target_id=? ORDER BY revision DESC LIMIT 1", (scope.project_id, scope.lot_id, mid)).fetchone()
    return None if r is None else {"revision": int(r["revision"]), "blocks": json_load(r["blocks_json"], []) or [], "body_links": json_load(r["body_links_json"], []) or [], "inline": json_load(r["inline_placeholders_json"], []) or [], "locked": [str(x) for x in (json_load(r["human_locked_blocks_json"], []) or [])]}
def _ev(conn: Any, scope: Scope, rids: list[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    by_id, by_req = _ev_pool(conn, scope)
    evs = [by_id[str(ev.get("evidence_id") or "")] for rid in rids for ev in sorted(by_req.get(rid) or [], key=lambda e: str(e.get("evidence_id") or "")) if str(ev.get("evidence_id") or "") in by_id]
    rows = conn.execute("SELECT c.row_id,c.readiness,d.req_id,d.response_text,d.body_json FROM deviation_current c JOIN deviation_rows_v11 d ON d.project_id=c.project_id AND d.lot_id=c.lot_id AND d.row_id=c.row_id AND d.revision=c.current_revision WHERE c.project_id=? AND c.lot_id=? AND c.is_deleted=0 ORDER BY c.display_order", (scope.project_id, scope.lot_id)).fetchall()
    devs = [{"row_id": str(r["row_id"]), "req_id": str(r["req_id"]), "response_text": str(r["response_text"] or ""), "readiness_color": (rc := str((json_load(r["body_json"], {}) or {}).get("readiness_color") or r["readiness"] or "")), "evidence_status": "missing_must_mark_gap" if rc == "red_gap" else ("available" if rc in {"black_ready", "yellow_partial"} else rc or "unknown")} for r in rows if str(r["req_id"] or "") in set(rids)]
    return evs, devs
def _facts(conn: Any, scope: Scope, mid: str, rids: list[str]) -> list[dict[str, Any]]:
    return [{"gap_id": str(r["gap_id"]), "req_id": r["req_id"], "module_id": str(r["module_id"]), "block_id": str(r["block_id"]), "title": str(r["title"] or ""), "question": str(r["question"] or ""), "answer_text": str(r["answer_text"] or ""), "structured_answer": json_load(r["structured_answer_json"], {}) or {}, "version": int(r["version"])} for r in conn.execute("SELECT gap_id,req_id,module_id,block_id,title,question,answer_text,structured_answer_json,version FROM gap_questions WHERE project_id=? AND lot_id=? AND status='answered' AND module_id=? ORDER BY gap_id", (scope.project_id, scope.lot_id, mid)).fetchall() if not r["req_id"] or str(r["req_id"]) in rids]
def _ref_info(name: str, data: bytes) -> dict[str, Any]:
    out: dict[str, Any] = {"name": Path(str(name)).name, "headings": [], "style_stats": {}}
    if not data:
        return out
    try:
        if Path(str(name)).suffix.lower() == ".docx":
            from docx import Document
            from core.security.ooxml_document import sanitize_docx
            doc = Document(io.BytesIO(sanitize_docx(data, mode="chapter_import")[0]))
            ps = [p for p in doc.paragraphs if str(p.text or "").strip()]
            hs = [p for p in ps if str(getattr(p.style, "name", "") or "").lower().startswith(("heading", "title"))]
            body = [len(str(p.text).strip()) for p in ps if p not in hs]
            out.update(headings=[str(p.text).strip()[:120] for p in hs][:40], style_stats={"paragraph_count": len(ps), "heading_count": len(hs), "table_count": len(doc.tables), "avg_paragraph_chars": round(sum(body) / max(1, len(body)), 1), "max_paragraph_chars": max(body or [0])})
        else:
            lines = [x.strip() for x in data.decode("utf-8", errors="ignore").splitlines() if x.strip()]
            out.update(headings=[re.sub(r"^#+\s*", "", x)[:120] for x in lines if x.startswith("#")][:40], style_stats={"paragraph_count": len(lines), "heading_count": sum(1 for x in lines if x.startswith("#"))})
    except Exception:
        out["style_stats"] = {"note": "unparsed_reference"}
    return out
def _refs(spec: dict[str, Any], fn: str, data: bytes) -> list[dict[str, Any]]:
    refs = [_ref_info(fn, data)] if fn and Path(fn).suffix.lower() != ".json" and data else []
    raw = spec.get("reference_files") if "reference_files" in spec else spec.get("references")
    for item in ([str(raw)] if isinstance(raw, (str, Path)) else raw or []):
        if isinstance(item, dict) and not (item.get("path") or item.get("file")):
            hs = item.get("headings")
            refs.append({"name": str(item.get("name") or "inline-reference")[:120], "headings": [str(x)[:120] for x in hs][:40] if isinstance(hs, list) else [], "style_stats": item.get("style_stats") if isinstance(item.get("style_stats"), dict) else {}})
            continue
        p = (item.get("path") or item.get("file")) if isinstance(item, dict) else item
        if p:
            path = Path(str(p)).expanduser()
            _fail(path.is_symlink() or not path.is_file() or path.stat().st_size > 20 * 1024 * 1024, "参考文件不存在、为符号链接或超过大小限制", field="references")
            refs.append(_ref_info(path.name, path.read_bytes()))
    return refs
def _adj(conn: Any, scope: Scope, mid: str) -> list[dict[str, Any]]:
    rows = _mods(conn, scope)
    idx = next((i for i, r in enumerate(rows) if str(r["module_id"]) == mid), None)
    out = []
    for off in (-1, 1):
        if idx is not None and 0 <= idx + off < len(rows):
            other = rows[idx + off]
            ed = _ed(conn, scope, str(other["module_id"]))
            out.append({"module_id": str(other["module_id"]), "title": str(other["title"] or ""), "direction": "previous" if off < 0 else "next", "summary": re.sub(r"\s+", " ", " ".join(str(b.get("text") or "") for b in (ed["blocks"] if ed else []) if isinstance(b, dict)))[:120]})
    return out
def _base(domain: WorkDomain, run_id: str, scope: Scope, part_id: str, base_rev: int, ref: dict[str, Any], info: dict[str, Any], body: dict[str, Any], tpl: dict[str, Any], ins: str) -> dict[str, Any]:
    core = _base_pkt(domain, run_id, scope, part_id, base_rev, ref, info)
    core["revisions"]["outline"] = int((info.get("run_extra") or {}).get("outline_revision") or 0)
    core.update(body)
    return _pkt_wrap(core, {"schema": "tw.result/1", "kind": domain.kind, "run": run_id, "part": part_id, "epoch": 1, **tpl}, ins)
def _info(st: dict[str, int], **rx: Any) -> dict[str, Any]:
    return {"source_kind": "reference", "run_extra": {"baseline_revision": st["baseline"], "outline_revision": st["outline"], **rx}}
def _open(paths: Any, scope: Scope, m: dict[str, Any], meta: dict[str, Any], result: dict[str, Any], raw_bytes: int, label: str) -> dict[str, Any]:
    _fail(raw_bytes > int(meta["max_result_bytes"]), "结果字节数超过该分片上限")
    pkt = _read_pkt(paths, scope.lot_id, m["run"], meta["part"])
    _fail(pkt.get("input_digest") != meta["input_digest"], "任务包 input_digest 与运行清单不一致")
    _fail(result.get("skipped") or result.get("unread"), f"{label} 不允许 skipped/unread")
    return pkt
def _snap_ok(now: dict[str, int], snap: dict[str, Any]) -> None:
    _fail(now["baseline"] != int(snap.get("baseline", now["baseline"])) or now["outline"] != int(snap.get("outline", now["outline"])), "招标基线或大纲已更新，请刷新后重试", code="STALE_REVISION")
    if "document" in snap and now["document"] != int(snap["document"]):
        raise StaleRevisionError("文档已更新，请刷新后重试", details={"reason": "stale_document"})
def _live(conn: Any, scope: Scope, mid: str, snap: dict[str, Any], *, editor: bool = True) -> tuple[dict[str, Any], dict[str, Any] | None]:
    _snap_ok(_st(conn, scope), snap)
    mod = next((r for r in _mods(conn, scope, [mid])), None)
    _fail(mod is None or int(mod["current_revision"]) != int(snap["module_revision"]), "章节版本已变化或不存在，请刷新后重试", code="STALE_REVISION", field="module_id")
    ed = _ed(conn, scope, mid)
    if editor:
        _fail((int(ed["revision"]) if ed else 0) != int(snap["editor_revision"]), "编辑文档已更新，请刷新后重试", code="STALE_REVISION", field="module_id")
    return mod, ed
def _text_ok(text: str) -> None:
    stripped = _PLACE.sub("", text)
    for bad, msg, code in ((_CTRL.search(text), "正文包含试图改变操作流程的控制词", "PROMPT_INJECTION_LEAK"), (_EMPTY_PLACE.search(text), "占位符缺少具体说明", "PLACEHOLDER_INVALID"), (re.search(r"\{\{|\}\}", stripped), "正文包含非法占位花括号", "PLACEHOLDER_INVALID"), (_IID.search(stripped), "正文残留内部编号", "INTERNAL_ID_LEAK")):
        _fail(bad, msg, code=code, field="blocks")
def _ground(text: str, allowed: str) -> None:
    masked = _DATE.sub("", _PLACE.sub("", text))
    an = {re.sub(r"[\s,]", "", x) for x in _NUM.findall(allowed)}
    bad_n = sorted({re.sub(r"[\s,]", "", x) for x in _NUM.findall(masked)} - an)
    _fail(bad_n, "正文数值缺少条款或证据依据", code="CHAPTER_NUMBER_UNGROUNDED", field="blocks", details={"ungrounded_numbers": bad_n[:10]})
    am = {x.casefold() for x in _MOD.findall(allowed) if not _STD.match(x)}
    bad_m = sorted({x for x in _MOD.findall(masked) if len(x) >= 4 and not _STD.match(x) and x.casefold() not in am})
    _fail(bad_m, "正文型号缺少条款或证据依据", code="CHAPTER_MODEL_UNGROUNDED", field="blocks", details={"ungrounded_models": bad_m[:10]})
def _gaps(raw: Any, text: str) -> tuple[list[dict[str, Any]], str]:
    arr = [raw] if isinstance(raw, str) else (raw or [])
    _fail(not isinstance(arr, list), "gaps 必须为数组", field="gaps")
    titles = [x.strip()[:80] if isinstance(x, str) else (str(x.get("title") or x.get("gap") or x.get("reason") or x.get("question") or "").strip()[:80] if isinstance(x, dict) else "") for x in arr]
    _fail(not all(titles), "gaps 缺少标题", field="gaps")
    out = [{"title": title} for title in titles]
    if not out:
        out = [{"title": m.group(1).strip()[:80]} for m in _GAPREF.finditer(text) if m.group(1).strip()]
    if out and not _PLACE.search(text):
        text = (text.rstrip("。；; ") + f"【待补充：{out[0]['title']}】。").strip()
    if re.fullmatch(r"\s*(?:【待补充[^】]*】|【待填[^】]*】|待确认（[^）]*）)[。；;\s]*", text):
        text = "本节相关说明" + text
    return out, text
def _mode(raw: Any) -> str:
    return str(raw or "standard_prose") if str(raw or "standard_prose") in _MODES else "standard_prose"
def _strip(title: str) -> str:
    return re.sub(r"\s+", "", _PREFIX.sub("", str(title or ""))).casefold()
def _clean_title(title: str, level: int) -> str:
    clean = re.sub(r"\s+", " ", _PREFIX.sub("", str(title or "")).strip())
    _fail(not clean or _MANUAL_HEADING.search(clean) or _CTRL.search(clean), "大纲标题不得为空、包含手写编号或控制词", field="nodes")
    return ((clean + "章节说明")[:12] if len(clean) < 4 else clean[:12]) if level >= 2 else clean
def _walk(nodes: list[dict[str, Any]]):
    for n in nodes:
        if isinstance(n, dict):
            yield n
            yield from _walk(n.get("children") or [])
def _rsrc(r: dict[str, Any], **kw: Any) -> dict[str, Any]:
    return {"id": str(r["req_id"]), "req_id": str(r["req_id"]), "revision": int(r["revision"]), "title": str(r.get("title") or ""), "quote": str(r.get("source_quote") or "")[:500], "source_quote": str(r.get("source_quote") or "")[:500], "requirement_level": str(r.get("requirement_level") or "normal"), "requirement_domain": str(r.get("requirement_domain") or "technical"), "clause_label": str(r.get("clause_label") or ""), "score_points": str(r.get("score_points") or ""), **kw}
# --------------------------------------------------------------------------- outline.plan
def _op_prep(fn: str, data: bytes, parts_count: Any, units_per_part: Any, conn: Any, scope: Scope, extra_kw: dict[str, Any]):
    _scope_gate(conn, scope)
    _outline_locked(conn, scope)
    reqs = _reqs(conn, scope)
    _fail(not reqs, "当前标段没有可规划的招标条款", code="EMPTY_TENDER_BASIS", field="requirements")
    refs = _refs(_spec(fn, data), fn, data)
    buckets = _Slice3OutlineMixin._outline_buckets(reqs)
    chunks = _pack([{"i": i, "reqs": b} for i, b in enumerate(buckets)], parts_count, units_per_part, 1) or [[{"i": 0, "reqs": reqs}]]
    st, rubrics = _st(conn, scope), _scoring(reqs)
    info = _info(st, outline_snapshot=st, rubric_ids=[x["rubric_id"] for x in rubrics], rubrics=rubrics, reference=refs)
    info["plan_extra"] = {"target_count": len(reqs), "bucket_count": len(buckets), "reference_count": len(refs), "reference_policy": "structure_and_style_only_no_old_facts"}
    return chunks, info
def _op_pkt(domain: WorkDomain, run_id: str, scope: Scope, part_id: str, base_rev: int, ref: dict[str, Any], chunk: list[dict[str, Any]], info: dict[str, Any]) -> dict[str, Any]:
    rx = info.get("run_extra") or {}
    sources, targets = [], []
    for entry in chunk:
        bid = f"B{int(entry['i']) + 1:02d}"
        targets.append({"id": bid, "kind": "outline_bucket", "req_ids": [str(r["req_id"]) for r in entry["reqs"]], "domains": sorted({str(r.get("requirement_domain") or "technical") for r in entry["reqs"]}), "chapter_paths": sorted({str(r.get("chapter_path") or "") for r in entry["reqs"] if r.get("chapter_path")})})
        sources.extend(_rsrc(r, bucket_id=bid, chapter_path=str(r.get("chapter_path") or "")) for r in entry["reqs"])
    body = {"targets": targets, "sources": sources, "rubrics": rx.get("rubrics") or [], "references": rx.get("reference") or [], "reference_policy": "历史稿仅提供标题结构与文风统计，不携带正文事实", "snapshot": {"baseline_revision": base_rev, "outline_revision": rx.get("outline_revision")}}
    tpl = {"nodes": [{"title": "<章节标题>", "parent": None, "req_ids": [targets[0]["req_ids"][0]] if targets and targets[0]["req_ids"] else [], "rubric_ids": [], "writing_mode": "standard_prose"}], "skipped": [], "unread": []}
    ins = "大纲规划零 API 契约：按 sources 与 targets 覆盖返回 nodes（扁平或 children 嵌套）。扁平节点 {title,parent,req_ids,rubric_ids,writing_mode}，parent 为父节点 0 起始下标或 null；必须覆盖本片全部 req_ids；禁止伪造/跨片 req_id 与 rubric_id、重复标题；references 只作标题结构与文风统计，严禁写入历史稿事实；禁止 skipped/unread。"
    return _base(domain, run_id, scope, part_id, base_rev, ref, info, body, tpl, ins)
def _op_tree(raw_nodes: list[Any], known_req: set[str], known_rub: set[str], part_req: set[str]) -> list[dict[str, Any]]:
    _fail(not raw_nodes, "nodes 不能为空", field="nodes")
    def norm(n: Any, level: int) -> dict[str, Any]:
        _fail(not isinstance(n, dict), "nodes 元素须为对象", field="nodes")
        title = str(n.get("title") or "").strip()
        _fail(not title, "nodes 标题不能为空", field="nodes")
        rids = n.get("req_ids") if "req_ids" in n else n.get("mapped_requirement_ids", [])
        rubs = n.get("rubric_ids") or []
        _fail(not isinstance(rids, list) or not isinstance(rubs, list), "req_ids/rubric_ids 必须为数组", field="nodes")
        _fail([x for x in rids if str(x) not in known_req or str(x) not in part_req], "大纲引用了不存在、跨片或伪造的招标条款", field="nodes")
        _fail([x for x in rubs if str(x) not in known_rub and str(x) not in known_req], "大纲引用了不存在的评分项", field="nodes")
        return {"level": level, "title": _clean_title(title, level), "writing_mode": _mode(n.get("writing_mode")), "mapped_requirement_ids": list(dict.fromkeys(str(x) for x in rids)), "rubric_ids": list(dict.fromkeys(str(x) for x in rubs)), "scoring_basis": n.get("scoring_basis"), "children": []}
    if any(isinstance(n, dict) and isinstance(n.get("children"), list) for n in raw_nodes):
        def conv(nodes: list[Any], level: int) -> list[dict[str, Any]]:
            _fail(level > 4, "大纲层级不得超过 4 级", field="nodes")
            return [{**norm(n, level), "children": conv(list(n.get("children") or []), level + 1)} for n in nodes]
        return conv(raw_nodes, 1)
    n = len(raw_nodes)
    parents = [x.get("parent", x.get("parent_index", x.get("parent_id"))) for x in raw_nodes]
    ints = [p for p in parents if isinstance(p, int) and not isinstance(p, bool) and p >= 0]
    one = bool(ints) and n not in ints and 0 not in ints and all(1 <= p <= n for p in ints)
    built = [{**norm(x, 1), "idx": i, "p": parents[i]} for i, x in enumerate(raw_nodes)]
    tmap = {_strip(b["title"]): b["idx"] for b in built}
    roots: list[dict[str, Any]] = []
    for b in built:
        p = b.pop("p")
        pi = None
        if p is not None and p != "" and not (isinstance(p, int) and not isinstance(p, bool) and p < 0):
            pi = (p - 1 if one else p) if isinstance(p, int) and not isinstance(p, bool) else ((int(p) - (1 if one else 0)) if isinstance(p, str) and p.isdigit() else tmap.get(_strip(str(p))))
        _fail(pi is not None and (pi < 0 or pi >= n or pi == b["idx"]), "nodes.parent 引用非法", field="nodes")
        (roots if pi is None else built[pi]["children"]).append(b)
    def finish(nodes: list[dict[str, Any]], level: int) -> list[dict[str, Any]]:
        _fail(level > 4, "大纲层级不得超过 4 级", field="nodes")
        return [{"level": level, "title": _clean_title(x["title"], level), "writing_mode": x["writing_mode"], "mapped_requirement_ids": x["mapped_requirement_ids"], "rubric_ids": x["rubric_ids"], "scoring_basis": x["scoring_basis"], "children": finish(x["children"], level + 1)} for x in nodes]
    return finish(roots, 1)
def _op_chk(conn: Any, scope: Scope, paths: Any, m: dict[str, Any], meta: dict[str, Any], result: dict[str, Any], raw_bytes: int):
    pkt = _open(paths, scope, m, meta, result, raw_bytes, "outline.plan")
    nodes = result.get("nodes") if result.get("nodes") is not None else result.get("items")
    _fail(not isinstance(nodes, list) or not nodes, "result.nodes 必须为非空数组", field="nodes")
    part_req = {str(rid) for t in pkt.get("targets") or [] for rid in t.get("req_ids") or []}
    known_req = {str(r["req_id"]) for r in _reqs(conn, scope)}
    tree = _op_tree(nodes, known_req, set((m.get("extra") or {}).get("rubric_ids") or []), part_req)
    covered = {str(rid) for node in _walk(tree) for rid in node.get("mapped_requirement_ids") or []}
    _fail(sorted(part_req - covered), "大纲未覆盖本片全部必答条款", code="OUTLINE_REQUIREMENT_UNCOVERED", field="nodes")
    keys = [_strip(node["title"]) for node in _walk(tree)]
    _fail(len(keys) != len(set(keys)), "大纲存在重复章节标题", code="OUTLINE_DUPLICATE_TITLE", field="nodes")
    _Slice3OutlineHelperMixin._validate_outline_nodes(tree, known_req)
    return [{"unit_id": t["id"], "node_count": len(tree)} for t in pkt.get("targets") or []], [], [], {"nodes": tree, "covered_req_ids": sorted(covered), "part_req_ids": sorted(part_req)}
def _op_pub(paths: Any, conn: Any, scope: Scope, actor: ActorContext, m: dict[str, Any], recs: dict[str, dict[str, Any]], *, dry_run: bool, engine: str, operation_key: str, projects_root: Path) -> dict[str, Any]:
    _scope_gate(conn, scope)
    _outline_locked(conn, scope)
    st, snap = _st(conn, scope), ((m.get("extra") or {}).get("outline_snapshot") or {})
    _fail(st["baseline"] != int(snap.get("baseline", st["baseline"])) or st["outline"] != int(snap.get("outline", st["outline"])), "招标基线或大纲已更新，请刷新后重试", code="STALE_REVISION")
    roots = [copy.deepcopy(n) for p in m["parts"] for n in recs[p["part"]]["domain_result"]["nodes"]]
    _normalize_outline_writing_modes(roots)
    cur = {str(r["req_id"]) for r in _reqs(conn, scope)}
    mapped: set[str] = set()
    for node in _walk(roots):
        node["mapped_requirement_ids"] = [str(rid) for rid in node.get("mapped_requirement_ids") or [] if str(rid) in cur and str(rid) not in mapped and not mapped.add(str(rid))]
    _fail(sorted(cur - mapped), "大纲未覆盖全部当前招标条款", code="OUTLINE_REQUIREMENT_UNCOVERED", field="nodes")
    _Slice3OutlineHelperMixin._validate_outline_nodes(roots, cur)
    if dry_run:
        return {"would_publish": True, "baseline_revision": st["baseline"], "outline_preview": roots, "module_count": sum(1 for _ in _walk(roots)), "mapped_req_count": len(mapped), "unmapped_req_count": 0, "chapters": []}
    conn.execute("UPDATE document_modules SET outline_removed_at=? WHERE project_id=? AND lot_id=? AND outline_removed_at IS NULL AND parent_module_id IS NULL AND current_revision=1 AND EXISTS (SELECT 1 FROM document_module_revisions r WHERE r.project_id=document_modules.project_id AND r.lot_id=document_modules.lot_id AND r.module_id=document_modules.module_id AND r.revision=1 AND r.outline_meta_json IS NULL AND r.title IN (?,?,?)) AND NOT EXISTS (SELECT 1 FROM editor_documents e WHERE e.project_id=document_modules.project_id AND e.lot_id=document_modules.lot_id AND e.target_kind='module' AND e.target_id=document_modules.module_id AND e.revision>1)", (iso(), scope.project_id, scope.lot_id, "项目理解与总体方案", "技术响应与服务保障", "技术偏离表"))
    modules: list[dict[str, Any]] = []
    def insert(node: dict[str, Any], parent: str | None, ordinal: int) -> None:
        mid = new_id("MOD")
        meta = {"level": int(node.get("level", 1)), "parent_module_id": parent, "ordinal": ordinal, "writing_mode": str(node.get("writing_mode") or "standard_prose"), "mapped_requirements": list(node.get("mapped_requirement_ids") or []), "rubric_ids": list(node.get("rubric_ids") or []), "scoring_basis": node.get("scoring_basis")}
        conn.execute("INSERT INTO document_modules(project_id,lot_id,module_id,kind,parent_module_id,ordinal,current_revision,state,operator,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)", (scope.project_id, scope.lot_id, mid, "chapter", parent, ordinal, 1, "pending", actor.operator, iso()))
        conn.execute("INSERT INTO document_module_revisions(project_id,lot_id,module_id,revision,title,state,source_refs_json,blocks_index_json,outline_meta_json,operator,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)", (scope.project_id, scope.lot_id, mid, 1, str(node["title"]), "pending", "[]", "[]", json_dump(meta), actor.operator, iso()))
        modules.append({"module_id": mid, "title": str(node["title"]), "level": int(node["level"]), "parent_module_id": parent, "writing_mode": meta["writing_mode"], "mapped_requirement_ids": meta["mapped_requirements"], "rubric_ids": meta["rubric_ids"]})
        for i, child in enumerate(node.get("children") or []):
            insert(child, mid, i)
    for i, ch in enumerate(roots):
        insert(ch, None, i)
    return {"baseline_revision": st["baseline"], "chapters": [], "generation_mode": "agent", "outline_revision": WorkbenchRepository.bump(conn, scope, "outline_revision"), "module_count": len(modules), "modules": modules, "mapped_req_count": len(mapped), "unmapped_req_count": 0, "llm_invocations_added": 0, "next_actions": [{"type": "read_back", "reason": "回读大纲树与条款覆盖", "command": f"tw --root {projects_root} --json --engine agent outline show -p {scope.project_id} -l {scope.lot_id}"}]}
# --------------------------------------------------------------------------- draft.blocks
def _pick_mods(spec: dict[str, Any], conn: Any, scope: Scope, *, need_ed: bool = False) -> list[dict[str, Any]]:
    rows = _mods(conn, scope)
    raw = spec.get("module_ids") or ([spec.get("module_id") or spec.get("module")] if (spec.get("module_id") or spec.get("module")) else None)
    if raw:
        wanted = [str(x) for x in ([raw] if isinstance(raw, str) else raw)]
        by = {str(r["module_id"]): r for r in rows}
        _fail([x for x in wanted if x not in by], "目标章节不存在", field="module_ids")
        sel = [by[x] for x in wanted]
    else:
        sel = [r for r in rows if (r.get("meta") or {}).get("mapped_requirements") or (r.get("meta") or {}).get("mapped_requirement_ids")] or [r for r in rows if not any(str(c.get("parent_module_id")) == str(r["module_id"]) for c in rows)] or rows
    if need_ed:
        sel = [r for r in sel if _ed(conn, scope, str(r["module_id"])) is not None]
    _fail(not sel, "没有可处理的章节", field="module_ids")
    return sel
def _bprep(fn: str, data: bytes, parts_count: Any, units_per_part: Any, conn: Any, scope: Scope, extra_kw: dict[str, Any]):
    _scope_gate(conn, scope)
    spec = _spec(fn, data)
    mods = _pick_mods(spec, conn, scope)
    rmap = {str(r["req_id"]): r for r in _reqs(conn, scope)}
    refs = _refs(spec, fn, data)
    deny, unsafe = _read_draft_denylist()
    _fail(unsafe, "脱敏词表安全校验失败，已拒绝准备写章", code="DESENSITIZE_DENYLIST_UNSAFE")
    st, entries, snaps = _st(conn, scope), [], {}
    for row in mods:
        mid, ed = str(row["module_id"]), _ed(conn, scope, str(row["module_id"]))
        reqs = _mreqs(conn, scope, mid, rmap)
        rids = [str(r["req_id"]) for r in reqs]
        evs, devs = _ev(conn, scope, rids)
        meta = row.get("meta") or {}
        snap = {"module_id": mid, "module_revision": int(row["current_revision"]), "editor_revision": int(ed["revision"]) if ed else 0, "title": str(row["title"] or ""), "writing_mode": _mode(spec.get("writing_mode") or meta.get("writing_mode")), "req_ids": rids, "baseline": st["baseline"], "outline": st["outline"], "locked_block_ids": ed["locked"] if ed else [], "module_locked": bool(row.get("human_locked"))}
        snaps[mid] = snap
        entries.append({"snap": snap, "reqs": reqs, "evs": evs, "devs": devs, "facts": _facts(conn, scope, mid, rids), "refs": refs, "deny": list(deny), "adj": _adj(conn, scope, mid), "existing": ed["blocks"] if ed else [], "locked": ed["locked"] if ed else [], "module_locked": bool(row.get("human_locked")), "rubric_ids": list(meta.get("rubric_ids") or []), "length_target": spec.get("length_target"), "t_origin": spec.get("t_origin")})
    info = _info(st, draft_snapshots=snaps, reference=refs)
    info["plan_extra"] = {"target_count": len(entries), "module_ids": list(snaps), "reference_count": len(refs), "reference_policy": "structure_and_style_only_no_old_facts"}
    return [[e] for e in entries], info
def _bpkt(domain: WorkDomain, run_id: str, scope: Scope, part_id: str, base_rev: int, ref: dict[str, Any], chunk: list[dict[str, Any]], info: dict[str, Any]) -> dict[str, Any]:
    e, snap, mid = chunk[0], chunk[0]["snap"], chunk[0]["snap"]["module_id"]
    scoring = _scoring(e["reqs"])
    sources = [_rsrc(r, rubric_ids=[f"SCORE-{r['req_id']}"] if any(x["req_id"] == str(r["req_id"]) for x in scoring) else []) for r in e["reqs"]]
    reqs = [{**s, "evidence": [x for x in e["evs"] if x["req_id"] == s["req_id"]], "deviation": next((x for x in e["devs"] if x["req_id"] == s["req_id"]), None)} for s in sources]
    existing = [{"block_id": str(b.get("block_id") or ""), "kind": str(b.get("kind") or "paragraph"), "text": str(b.get("text") or ""), "locked": str(b.get("block_id") or "") in set(e["locked"])} for b in e["existing"] if isinstance(b, dict)]
    body = {"module": {"module_id": mid, "module_revision": snap["module_revision"], "editor_revision": snap["editor_revision"], "title": snap["title"], "writing_mode": snap["writing_mode"], "rubric_ids": e["rubric_ids"], "mapped_req_ids": snap["req_ids"], "module_locked": e["module_locked"]}, "targets": [{"id": mid, "kind": "chapter", "module_id": mid, "title": snap["title"], "writing_mode": snap["writing_mode"]}], "sources": sources, "requirements": reqs, "evidences": e["evs"], "confirmed_facts": e["facts"], "deviations": e["devs"], "adjacent": e["adj"], "existing": existing, "locked": {"module_locked": e["module_locked"], "locked_block_ids": e["locked"]}, "deny_terms": e["deny"], "forbidden_terms": e["deny"], "references": e["refs"], "reference_policy": "历史稿只作结构或文风参考，不携带旧稿事实；严禁把旧稿事实写入正文", "length_target": e["length_target"], "t_origin": e["t_origin"]}
    tpl = {"module_id": mid, "blocks": [{"local_id": "B1", "type": "paragraph", "text": "<正文段落>", "req_ids": [sources[0]["id"]] if sources else [], "citations": [], "gaps": []}], "scoring_map": [], "skipped": [], "unread": []}
    ins = "分章撰写零 API 契约：按 module/sources/evidences/confirmed_facts/adjacent/locked 写本章正文，返回 blocks 数组，元素 {local_id,type(paragraph|heading),text,req_ids,citations,gaps} 及可选 scoring_map。req_ids 只能引 sources 且必须覆盖全部必答条款；citations 只能引 evidences；不得编造未在条款/证据/已确认事实出现的数值或型号；缺事实写入 gaps 并用【待补充：具体说明】占位；references 只作结构文风参考，严禁携带旧稿事实；人工锁不可覆盖；禁止 skipped/unread。"
    return _base(domain, run_id, scope, part_id, base_rev, ref, info, body, tpl, ins)
def _bchk(conn: Any, scope: Scope, paths: Any, m: dict[str, Any], meta: dict[str, Any], result: dict[str, Any], raw_bytes: int):
    pkt = _open(paths, scope, m, meta, result, raw_bytes, "draft.blocks")
    mid = str((pkt.get("module") or {}).get("module_id") or "")
    snap = ((m.get("extra") or {}).get("draft_snapshots") or {}).get(mid) or {}
    _fail(not snap or (result.get("module_id") and str(result.get("module_id")) != mid), "缺少章节快照或 module_id 不一致", field="module_id")
    raw_blocks = result.get("blocks")
    _fail(not isinstance(raw_blocks, list) or not raw_blocks, "result.blocks 必须为非空数组", field="blocks")
    _live(conn, scope, mid, snap)
    reqs = _mreqs(conn, scope, mid, {str(r["req_id"]): r for r in _reqs(conn, scope)})
    rmap, allowed = {str(r["req_id"]): r for r in reqs}, {str(r["req_id"]) for r in reqs}
    evs, devs = _ev(conn, scope, list(allowed))
    allowed_cites = {str(x["evidence_id"]) for x in evs} | allowed
    allowed_text = "\n".join([*[str(r.get(k) or "") for r in reqs for k in ("title", "source_quote", "clause_label", "score_points")], *[str(x.get(k) or "") for x in evs for k in ("quote", "actual", "model", "material_kind", "page_ref")], *[json_dump(f) for f in _facts(conn, scope, mid, list(allowed))], *[str(d.get("response_text") or "") for d in devs]])
    mode, blocks, links, lids, covered, gap_titles, req_blocks, ev_by = _mode(snap.get("writing_mode")), [], [], set(), set(), [], {}, {str(x["evidence_id"]): x for x in evs}
    for raw in raw_blocks:
        _fail(not isinstance(raw, dict), "blocks 元素须为对象", field="blocks")
        lid = str(raw.get("local_id") or raw.get("id") or "").strip()
        _fail(not lid or lid in lids, "block.local_id 缺失或重复", field="blocks")
        lids.add(lid)
        btype = {"text": "paragraph", "prose": "paragraph", "body": "paragraph", "title": "heading", "subheading": "heading", "heading": "heading"}.get((bt := str(raw.get("type") or raw.get("kind") or "paragraph").strip().lower()), bt)
        text = str(raw.get("text") or "").strip()
        _fail(btype not in {"paragraph", "heading"} or not text or len(text) > 20000, "block.type 非法或 block.text 为空/超长", field="blocks")
        gaps, text = _gaps(raw.get("gaps"), text)
        _text_ok(text)
        _ground(text, allowed_text)
        rids_raw = [x] if isinstance((x := raw.get("req_ids") if "req_ids" in raw else raw.get("cited_req_ids", raw.get("requirements", []))), str) else x
        _fail(not isinstance(rids_raw, list), "block.req_ids 必须为数组", field="blocks")
        rids = list(dict.fromkeys(str(x) for x in rids_raw if str(x).strip()))
        _fail([x for x in rids if x not in allowed], "block.req_ids 含伪造或跨章节条款", code="CHAPTER_EVIDENCE_UNVERIFIED", field="blocks")
        cites_raw = [x] if isinstance((x := raw.get("citations") or []), str) else x
        _fail(not isinstance(cites_raw, list), "block.citations 必须为数组", field="blocks")
        cites = list(dict.fromkeys(str(x) for x in cites_raw if str(x).strip()))
        _fail([x for x in cites if x not in allowed_cites], "block.citations 含伪造、跨章节或失效引用", code="CHAPTER_EVIDENCE_UNVERIFIED", field="blocks")
        _fail([c for c in cites if c in ev_by and rids and str(ev_by[c]["req_id"]) not in rids], "引用证据与 block.req_ids 矛盾", code="CHAPTER_CITATION_CONFLICT", field="blocks")
        bid = new_id("BLK")
        blocks.append({"block_id": bid, "kind": btype, "text": text, "level": int(raw.get("level") or 3) if btype == "heading" else None, "inline_marks": [], "paragraph_style": "plain", **({"citations": cites} if cites else {})})
        covered.update(rids)
        gap_titles.extend(g["title"] for g in gaps)
        for rid in rids:
            row = rmap[rid]
            links.append({"requirement": {"req_id": rid, "revision": int(row["revision"])}, "block_id": bid, "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(), "basis": [{"requirement": {"req_id": rid, "revision": int(row["revision"])}, "source_ref": {"source_doc_id": row["source_doc_id"], "version": int(row["source_version"]), "sha256": row["source_sha256"]}, "quote": str(row.get("source_quote") or "")[:500], "anchor": None}]})
            req_blocks.setdefault(rid, []).append(bid)
    _fail(sorted(allowed - covered), "分章正文未覆盖全部必答条款", code="CHAPTER_REQUIREMENT_UNCOVERED", field="blocks")
    rules = lint_chapter_text("\n".join(b["text"] for b in blocks), writing_mode=mode, allowed_quotes=[str(r.get("source_quote") or "") for r in reqs], blocks=blocks)
    validate_blocks(blocks, kind="module")
    smap = [{"rubric_id": x["rubric_id"], "req_id": x["req_id"], "block_ids": list(dict.fromkeys(req_blocks.get(x["req_id"], [])))} for x in _scoring(reqs)]
    cand = {"module_id": mid, "module_revision": int(snap["module_revision"]), "document_revision": max(1, int(snap["editor_revision"])), "baseline_revision": int(snap["baseline"]), "outline_revision": int(snap["outline"]), "writing_mode": mode, "blocks": blocks, "body_links": links, "basis": [b for x in links for b in x["basis"]], "inline_placeholders": _placeholder_entries_from_blocks(blocks, module_id=mid), "rules": rules, "pending_placeholders": list(dict.fromkeys(gap_titles)), "t_origin_note": str(pkt.get("t_origin") or "") or None, "length_target": pkt.get("length_target"), "scoring_map": smap, "reference_headings": [h for ref in pkt.get("references") or [] for h in ref.get("headings") or []]}
    return [{"unit_id": mid, "block_count": len(blocks)}], [], [], {"module_id": mid, "candidate": cand, "scoring_map": smap, "gap_titles": list(dict.fromkeys(gap_titles)), "references": pkt.get("references") or []}
def _bpub(paths: Any, conn: Any, scope: Scope, actor: ActorContext, m: dict[str, Any], recs: dict[str, dict[str, Any]], *, dry_run: bool, engine: str, operation_key: str, projects_root: Path) -> dict[str, Any]:
    _scope_gate(conn, scope)
    extra, st = m.get("extra") or {}, _st(conn, scope)
    snaps = extra.get("draft_snapshots") or {}
    _snap_ok(st, {"baseline": extra.get("baseline_revision"), "outline": extra.get("outline_revision")})
    tasks, cands = [], {}
    for p in m["parts"]:
        dr = recs[p["part"]]["domain_result"]
        mid = str(dr["module_id"])
        _live(conn, scope, mid, snaps.get(mid) or {})
        cands[mid] = dr["candidate"]
        if not dry_run:
            task = WorkbenchRepository.create_task(conn, scope, actor, kind="chapter_draft", zone_id=f"editor:module:{mid}", operation_key=f"{operation_key}:{mid}", subject=("module", mid), result={"chapter_candidate": dr["candidate"], "invocation_log_ids": []})
            tasks.append({"module_id": mid, "task_id": str(task["task_id"]), "state": "completed", "block_count": len(dr["candidate"]["blocks"]), "scoring_map": dr.get("scoring_map") or [], "rules": dr["candidate"].get("rules") or {}})
    if dry_run:
        return {"would_publish": True, "baseline_revision": st["baseline"], "chapters": [], "preview_only": True, "candidate_count": len(cands), "candidates": list(cands.values())}
    first = tasks[0] if len(tasks) == 1 else None
    return {"baseline_revision": st["baseline"], "chapters": [], "generation_mode": "agent", "preview_only": True, "candidate_count": len(tasks), "tasks": tasks, "task_ids": {t["module_id"]: t["task_id"] for t in tasks}, "task_id": first["task_id"] if first else None, "module_id": first["module_id"] if first else None, "candidate": cands[first["module_id"]] if first else None, "candidates": list(cands.values()), "scoring_map": first["scoring_map"] if first else [], "quality_gate": "pass", "llm_invocations_added": 0, "next_actions": [{"type": "apply_candidate", "module_id": t["module_id"], "task_id": t["task_id"], "reason": "候选已生成但未写入正文；核对预览后由具名自然人确认采纳", "command": f"tw --root {projects_root} --json --engine agent draft apply -p {scope.project_id} -l {scope.lot_id} --module {t['module_id']} --task {t['task_id']}"} for t in tasks]}
# --------------------------------------------------------------------------- draft.rewrite
def _rprep(fn: str, data: bytes, parts_count: Any, units_per_part: Any, conn: Any, scope: Scope, extra_kw: dict[str, Any]):
    _scope_gate(conn, scope)
    spec = _spec(fn, data)
    mod = _pick_mods(spec, conn, scope, need_ed=True)[0]
    mid, ed = str(mod["module_id"]), _ed(conn, scope, str(mod["module_id"]))
    _fail(ed is None, "章节尚未落盘，无法改写", code="CHAPTER_NOT_APPLIED", field="module_id")
    raw = [x] if isinstance((x := spec.get("block_ids") or ([spec["block_id"]] if spec.get("block_id") else spec.get("blocks"))), str) else x
    bids = list(dict.fromkeys(raw)) if isinstance(raw, list) and raw and all(isinstance(x, str) for x in raw) else [str(b.get("block_id")) for b in ed["blocks"] if isinstance(b, dict) and str(b.get("kind") or "") != "heading"]
    _fail(not bids, "未指定可改写块", field="block_ids")
    by = {str(b.get("block_id")): b for b in ed["blocks"] if isinstance(b, dict)}
    _fail([x for x in bids if x not in by], "指定改写块不存在", field="block_ids")
    locked = set(ed["locked"])
    _fail(mod.get("human_locked") or set(bids) & locked, "目标章节或段落已人工锁定，拒绝自动改写", code="HUMAN_LOCKED_CONFLICT", field="module_id")
    st = _st(conn, scope)
    snap = {"module_id": mid, "module_revision": int(mod["current_revision"]), "editor_revision": ed["revision"], "title": str(mod["title"] or ""), "baseline": st["baseline"], "outline": st["outline"], "document": st["document"], "block_ids": bids, "blocks": {b: {"text": str(by[b].get("text") or ""), "kind": str(by[b].get("kind") or "paragraph")} for b in bids}, "locked_block_ids": sorted(locked), "module_locked": bool(mod.get("human_locked"))}
    info = _info(st, document_revision=st["document"], rewrite_snapshot=snap)
    info["plan_extra"] = {"target_count": len(bids), "module_id": mid, "block_ids": bids}
    return [[{"snap": snap, "mode": str(spec.get("rewrite_mode") or spec.get("mode") or "de_fluff"), "instruction": str(spec.get("instruction") or spec.get("custom_instruction") or "")}]], info
def _rpkt(domain: WorkDomain, run_id: str, scope: Scope, part_id: str, base_rev: int, ref: dict[str, Any], chunk: list[dict[str, Any]], info: dict[str, Any]) -> dict[str, Any]:
    e, snap, mid = chunk[0], chunk[0]["snap"], chunk[0]["snap"]["module_id"]
    blocks = [{"block_id": b, "kind": snap["blocks"][b]["kind"], "text": snap["blocks"][b]["text"]} for b in snap["block_ids"]]
    src = [{"id": b["block_id"], "block_id": b["block_id"], "kind": b["kind"], "text": b["text"], "original_text": b["text"], "locked": False} for b in blocks]
    body = {"module": {"module_id": mid, "module_revision": snap["module_revision"], "editor_revision": snap["editor_revision"], "title": snap["title"], "block_count": len(blocks)}, "targets": src, "sources": src, "chapter_summary": {"title": snap["title"], "block_count": len(blocks), "block_ids": snap["block_ids"], "neighbor_summary": []}, "rewrite_mode": e["mode"], "instruction": e["instruction"]}
    tpl = {"module_id": mid, "rewrites": [{"block_id": blocks[0]["block_id"], "text": "<改写后的完整块文本>"}], "skipped": [], "unread": []}
    ins = "局部改写零 API 契约：只发指定块原文与章节摘要，不得扩写其他块。返回 rewrites 数组 [{block_id,text}]，block_id 只能取 targets；保留全部数值、单位、期限与责任主体，不得新增未出现数字或型号；含控制词/内部编号必拒；禁止 skipped/unread。"
    return _base(domain, run_id, scope, part_id, base_rev, ref, info, body, tpl, ins)
def _rchk(conn: Any, scope: Scope, paths: Any, m: dict[str, Any], meta: dict[str, Any], result: dict[str, Any], raw_bytes: int):
    _open(paths, scope, m, meta, result, raw_bytes, "draft.rewrite")
    snap = (m.get("extra") or {}).get("rewrite_snapshot") or {}
    mid = str(snap.get("module_id") or "")
    _fail(result.get("module_id") and str(result.get("module_id")) != mid, "结果 module_id 与任务包不一致", field="module_id")
    _live(conn, scope, mid, snap)
    raw = result.get("rewrites") if result.get("rewrites") is not None else result.get("blocks")
    _fail(not isinstance(raw, list) or not raw, "result.rewrites 必须为非空数组", field="rewrites")
    tids, rewrites, seen = set(snap.get("block_ids") or []), [], set()
    for item in raw:
        _fail(not isinstance(item, dict), "rewrites 元素须为对象", field="rewrites")
        bid = str(item.get("block_id") or item.get("local_id") or item.get("target") or item.get("id") or "")
        _fail(not bid or bid not in tids or bid in seen, "改写目标不在指定块范围内或重复", field="rewrites")
        seen.add(bid)
        orig = str((snap.get("blocks") or {}).get(bid, {}).get("text") or "")
        text = str(item.get("text") or item.get("rewritten_text") or item.get("after_text") or "").strip()
        _fail(not text, "改写文本不能为空", field="rewrites")
        _fail(_CTRL.search(text) or _INJECTION_RE.search(text), "改写文本包含控制词", code="PROMPT_INJECTION_LEAK", field="rewrites")
        _fail(_IID.search(_PLACE.sub("", text)) or re.search(r"\{\{|\}\}", _PLACE.sub("", text)), "改写文本残留内部编号或非法花括号", code="INTERNAL_ID_LEAK", field="rewrites")
        text = _sanitize_rewrite_terms(text)
        drift = drift_guard(orig, text)
        _fail(drift.get("requires_human_confirm") or drift.get("numeric_changed") or drift.get("unit_changed") or drift.get("deadline_changed") or drift.get("subject_escalated"), "局部改写导致数值/单位/期限/责任主体漂移，已拒绝", code="REWRITE_DRIFT_REJECTED", field="rewrites")
        rewrites.append({"block_id": bid, "before_text": orig, "after_text": text, "drift_check": drift})
    return [{"unit_id": mid, "rewrite_count": len(rewrites)}], [], [], {"module_id": mid, "rewrites": rewrites}
def _rpub(paths: Any, conn: Any, scope: Scope, actor: ActorContext, m: dict[str, Any], recs: dict[str, dict[str, Any]], *, dry_run: bool, engine: str, operation_key: str, projects_root: Path) -> dict[str, Any]:
    _scope_gate(conn, scope)
    snap, st = (m.get("extra") or {}).get("rewrite_snapshot") or {}, _st(conn, scope)
    mid = str(snap.get("module_id") or "")
    mod, ed = _live(conn, scope, mid, snap)
    _fail(ed is None, "章节尚未落盘，无法改写", code="CHAPTER_NOT_APPLIED", field="module_id")
    rws = [rw for p in m["parts"] for rw in (recs[p["part"]]["domain_result"].get("rewrites") or [])]
    tids, locked = {str(rw["block_id"]) for rw in rws}, set(ed["locked"])
    _fail(mod.get("human_locked") or tids & locked, "目标章节或段落已人工锁定，拒绝自动改写", code="HUMAN_LOCKED_CONFLICT", field="module_id")
    blocks = copy.deepcopy(ed["blocks"])
    by = {str(b.get("block_id")): b for b in blocks if isinstance(b, dict)}
    _fail(any(bid not in by or str(by[bid].get("text") or "") != str((snap.get("blocks") or {}).get(bid, {}).get("text") or "") for bid in tids), "目标块已变化，请刷新后重试", code="STALE_REVISION")
    for rw in rws:
        by[str(rw["block_id"])]["text"] = str(rw["after_text"])
    if dry_run:
        return {"would_publish": True, "baseline_revision": st["baseline"], "chapters": [], "module_id": mid, "changed_block_ids": sorted(tids), "rewrites": rws}
    from core.services.core import CoreService
    w = CoreService(projects_root=projects_root).workbench.gaps.write_agent_blocks_tx(conn, scope, actor, mid, blocks)
    return {"baseline_revision": st["baseline"], "chapters": [], "generation_mode": "agent", "module_id": mid, "changed_block_ids": sorted(tids), "rewrites": rws, "editor_revision": w["editor_revision"], "module_revision": w["module_revision"], "document_revision": w["document_revision"], "artifact_id": w["artifact_id"], "llm_invocations_added": 0, "next_actions": [{"type": "read_back", "reason": "回读指定块改写结果与未改动块", "command": f"tw --root {projects_root} --json --engine agent draft show -p {scope.project_id} -l {scope.lot_id} --module {mid}"}]}
# --------------------------------------------------------------------------- draft.rubric
def _uprep(fn: str, data: bytes, parts_count: Any, units_per_part: Any, conn: Any, scope: Scope, extra_kw: dict[str, Any]):
    _scope_gate(conn, scope)
    spec = _spec(fn, data)
    all_mods = _pick_mods(spec, conn, scope)
    mods = [r for r in all_mods if _ed(conn, scope, str(r["module_id"])) is not None] or all_mods
    rmap, st, entries, snaps = {str(r["req_id"]): r for r in _reqs(conn, scope)}, _st(conn, scope), [], {}
    for row in mods:
        mid, ed = str(row["module_id"]), _ed(conn, scope, str(row["module_id"]))
        reqs = _mreqs(conn, scope, mid, rmap)
        br: dict[str, list[str]] = {}
        for link in ed["body_links"] if ed else []:
            if isinstance(link, dict) and link.get("block_id") and (link.get("requirement") or {}).get("req_id"):
                br.setdefault(str(link["block_id"]), []).append(str(link["requirement"]["req_id"]))
        blocks = [{"block_id": str(b.get("block_id") or ""), "kind": str(b.get("kind") or "paragraph"), "text": str(b.get("text") or ""), "locked": str(b.get("block_id") or "") in set(ed["locked"] if ed else []), "req_ids": list(dict.fromkeys(br.get(str(b.get("block_id") or ""), [])))} for b in (ed["blocks"] if ed else []) if isinstance(b, dict)]
        scoring = _scoring(reqs)
        snap = {"module_id": mid, "module_revision": int(row["current_revision"]), "editor_revision": int(ed["revision"]) if ed else 0, "title": str(row["title"] or ""), "req_ids": [str(r["req_id"]) for r in reqs], "baseline": st["baseline"], "outline": st["outline"], "document": st["document"], "block_ids": [b["block_id"] for b in blocks], "scoring_ids": [x["rubric_id"] for x in scoring]}
        snaps[mid] = snap
        entries.append({"snap": snap, "blocks": blocks, "scoring": scoring, "reqs": reqs})
    info = _info(st, document_revision=st["document"], rubric_snapshots=snaps)
    info["plan_extra"] = {"target_count": len(entries), "module_ids": list(snaps)}
    return [[e] for e in entries], info
def _upkt(domain: WorkDomain, run_id: str, scope: Scope, part_id: str, base_rev: int, ref: dict[str, Any], chunk: list[dict[str, Any]], info: dict[str, Any]) -> dict[str, Any]:
    e, snap, mid = chunk[0], chunk[0]["snap"], chunk[0]["snap"]["module_id"]
    body = {"module": {"module_id": mid, "module_revision": snap["module_revision"], "editor_revision": snap["editor_revision"], "title": snap["title"], "mapped_req_ids": snap["req_ids"]}, "targets": [{"id": mid, "kind": "rubric_audit", "module_id": mid, "title": snap["title"]}], "sources": e["blocks"], "blocks": e["blocks"], "requirements": [{"req_id": str(r["req_id"]), "title": str(r.get("title") or ""), "quote": str(r.get("source_quote") or "")[:300], "score_points": str(r.get("score_points") or ""), "requirement_level": str(r.get("requirement_level") or "normal")} for r in e["reqs"]], "scoring_items": e["scoring"], "criteria": list(_CRITERIA)}
    first_b, first_s = (e["blocks"][0]["block_id"] if e["blocks"] else None), (e["scoring"][0]["rubric_id"] if e["scoring"] else None)
    tpl = {"module_id": mid, "items": [{"criterion_id": "scoring_point_grounded", "status": "pass", "block_id": first_b, "scoring_ref": first_s, "finding": "<核对结论>", "strengthen_hint": "<加强建议>"}], "coverage": [{"rubric_id": first_s or "", "req_id": e["scoring"][0]["req_id"] if e["scoring"] else "", "covered": True, "block_ids": []}], "skipped": [], "unread": []}
    ins = "评分覆盖复核零 API 契约：按 criteria 四项返回 items（criterion_id 取 scoring_point_grounded/no_generic_boilerplate/cross_module_consistency/no_ungrounded_fabrication，status 取 pass/shallow/missing，block_id/scoring_ref 必须引本包块与评分项），并在 coverage 列出每个评分项 covered 与 block_ids；禁止伪造；禁止 skipped/unread。"
    return _base(domain, run_id, scope, part_id, base_rev, ref, info, body, tpl, ins)
def _uchk(conn: Any, scope: Scope, paths: Any, m: dict[str, Any], meta: dict[str, Any], result: dict[str, Any], raw_bytes: int):
    pkt = _open(paths, scope, m, meta, result, raw_bytes, "draft.rubric")
    mid = str((pkt.get("module") or {}).get("module_id") or "")
    snap = ((m.get("extra") or {}).get("rubric_snapshots") or {}).get(mid) or {}
    _fail(not snap or (result.get("module_id") and str(result.get("module_id")) != mid), "缺少评分复核快照或 module_id 不一致", field="module_id")
    _live(conn, scope, mid, snap)
    raw = result.get("items")
    _fail(not isinstance(raw, list) or not raw, "result.items 必须为非空数组", field="items")
    blocks = pkt.get("blocks") or []
    bids, scoring = {str(b.get("block_id")) for b in blocks if isinstance(b, dict)}, pkt.get("scoring_items") or []
    allowed_refs = {str(x["rubric_id"]) for x in scoring} | {str(r["req_id"]) for r in pkt.get("requirements") or []}
    checklist, seen = [], set()
    for item in raw:
        _fail(not isinstance(item, dict), "items 元素须为对象", field="items")
        cid = str(item.get("criterion_id") or item.get("criterion") or "")
        _fail(cid not in _CRITERIA or cid in seen, "criterion_id 非法或重复", field="items")
        seen.add(cid)
        status = str(item.get("status") or "").strip().lower()
        _fail(status not in {"pass", "shallow", "missing"}, "status 仅允许 pass/shallow/missing", field="items")
        bid, ref = item.get("block_id"), item.get("scoring_ref")
        _fail((bid is not None and str(bid) and str(bid) not in bids) or (ref is not None and str(ref) and str(ref) not in allowed_refs), "block_id 或 scoring_ref 不在本包范围", field="items")
        checklist.append({"criterion_id": cid, "status": status, "block_id": str(bid) if bid else None, "scoring_ref": str(ref) if ref else None, "finding": str(item.get("finding") or "")[:500], "strengthen_hint": str(item.get("strengthen_hint") or "")[:500]})
    bmap = {str(b.get("block_id")): b for b in blocks if isinstance(b, dict)}
    refs_ok = {str(x.get("scoring_ref")) for x in checklist if x.get("status") in {"pass", "shallow"}}
    coverage = [{"rubric_id": str(x["rubric_id"]), "req_id": str(x["req_id"]), "covered": bool([bid for bid, b in bmap.items() if x["req_id"] in (b.get("req_ids") or [])] or x["rubric_id"] in refs_ok or x["req_id"] in refs_ok), "block_ids": [bid for bid, b in bmap.items() if x["req_id"] in (b.get("req_ids") or []) and str(b.get("text") or "").strip()]} for x in scoring]
    return [{"unit_id": mid, "item_count": len(checklist)}], [], [], {"module_id": mid, "checklist": checklist, "coverage": coverage, "missing_coverage": [x["rubric_id"] for x in coverage if not x["covered"]], "criteria": list(_CRITERIA)}
def _upub(paths: Any, conn: Any, scope: Scope, actor: ActorContext, m: dict[str, Any], recs: dict[str, dict[str, Any]], *, dry_run: bool, engine: str, operation_key: str, projects_root: Path) -> dict[str, Any]:
    _scope_gate(conn, scope)
    extra, st = m.get("extra") or {}, _st(conn, scope)
    snaps = extra.get("rubric_snapshots") or {}
    _snap_ok(st, {"baseline": extra.get("baseline_revision"), "outline": extra.get("outline_revision"), "document": extra.get("document_revision")})
    audits = []
    for p in m["parts"]:
        dr = recs[p["part"]]["domain_result"]
        mid = str(dr["module_id"])
        _live(conn, scope, mid, snaps.get(mid) or {})
        if not dry_run:
            from core.services.core import CoreService
            audits.append(CoreService(projects_root=projects_root).workbench.rubric_audit.save_agent_audit(conn, scope, actor, mid, dr["checklist"], coverage=dr["coverage"]))
    if dry_run:
        return {"would_publish": True, "baseline_revision": st["baseline"], "chapters": [], "module_ids": [str(recs[p["part"]]["domain_result"]["module_id"]) for p in m["parts"]]}
    first = audits[0] if len(audits) == 1 else None
    return {"baseline_revision": st["baseline"], "chapters": [], "generation_mode": "agent", "audits": audits, "audit": first, "module_id": first["module_id"] if first else None, "checklist": first["checklist"] if first else [], "coverage": first["coverage"] if first else [], "missing_coverage": recs[m["parts"][0]["part"]]["domain_result"].get("missing_coverage") if len(m["parts"]) == 1 else [], "quality_gate": first["quality_gate"] if first else "pass", "circuit_breaker_tripped": bool(first["circuit_breaker_tripped"]) if first else False, "llm_invocations_added": 0, "next_actions": [{"type": "read_back", "reason": "回读评分覆盖审计与正文块", "command": f"tw --root {projects_root} --json --engine agent draft show -p {scope.project_id} -l {scope.lot_id} --module {first['module_id'] if first else '<MOD>'}"}]}
# --------------------------------------------------------------------------- gaps.fuse
def _eff(g: dict[str, Any]) -> str:
    def flat(v: Any) -> list[str]:
        if isinstance(v, str):
            return [v.strip()] if v.strip() else []
        if isinstance(v, dict):
            v = list(v.values())
        return [x for y in v for x in flat(y)] if isinstance(v, (list, tuple)) else ([str(v)] if isinstance(v, (int, float)) and not isinstance(v, bool) else [])
    return "；".join(x for x in dict.fromkeys([str(g.get("answer_text") or "").strip(), *flat(json_load(g.get("structured_answer_json"), {}) or {})]) if x)
def _fprep(fn: str, data: bytes, parts_count: Any, units_per_part: Any, conn: Any, scope: Scope, extra_kw: dict[str, Any]):
    _scope_gate(conn, scope)
    spec = _spec(fn, data)
    filters = {k: ([v] if isinstance(v, str) else v) for k in ("gap_ids", "gap_id", "module_ids", "module_id") if (v := spec.get(k))}
    sql = "SELECT * FROM gap_questions WHERE project_id=? AND lot_id=? AND status='answered'" + "".join(f" AND {'gap_id' if k in ('gap_ids', 'gap_id') else 'module_id'} IN ({','.join('?' for _ in vals)})" for k, vals in filters.items())
    params = [scope.project_id, scope.lot_id, *(str(x) for vals in filters.values() for x in vals)]
    answered = [dict(r) for r in conn.execute(sql + " ORDER BY module_id,block_id,gap_id", tuple(params)).fetchall()]
    _fail(not answered, "没有已由人拍板的缺口可融合（请先 gaps answer）", code="NO_ANSWERED_GAPS", field="gap_ids")
    unresolved_all = [dict(r) for r in conn.execute("SELECT * FROM gap_questions WHERE project_id=? AND lot_id=? AND status IN ('open','deferred_placeholder') ORDER BY module_id,block_id,gap_id", (scope.project_id, scope.lot_id)).fetchall()]
    st, entries, snaps, by_mod = _st(conn, scope), [], {}, {}
    for g in answered:
        by_mod.setdefault(str(g["module_id"]), []).append(g)
    for mid, gaps in by_mod.items():
        mod = next((r for r in _mods(conn, scope, [mid])), None)
        _fail(mod is None, "目标模块不存在", code="GAP_MODULE_NOT_APPLIED", field="module_id")
        ed = _ed(conn, scope, mid)
        _fail(ed is None or not ed["blocks"], "目标模块尚未落盘有效正文块，不能执行缺口融合", code="GAP_MODULE_NOT_APPLIED", field="module_id")
        before = copy.deepcopy([dict(b) for b in ed["blocks"] if isinstance(b, dict)])
        by_bid, locked, tids = {str(b.get("block_id")): b for b in before}, set(ed["locked"]), set()
        for g in gaps:
            b = by_bid.get(str(g["block_id"])) or next((x for x in before if str(g["gap_id"]) in str(x.get("text") or "")), None)
            _fail(b is None, "已答缺口的绑定块不存在，禁止空通过或静默延后", code="GAP_TARGET_BLOCK_MISSING", field="block_id")
            g["block_id"] = str(b["block_id"])
            tids.add(str(b["block_id"]))
        _fail(mod.get("human_locked") or tids & locked, "已答缺口目标块已人工锁定，拒绝自动融合", code="HUMAN_LOCKED_CONFLICT", field="module_id")
        unresolved = [g for g in unresolved_all if str(g["module_id"]) == mid]
        snap = {"module_id": mid, "module_revision": int(mod["current_revision"]), "editor_revision": ed["revision"], "title": str(mod["title"] or ""), "baseline": st["baseline"], "outline": st["outline"], "document": st["document"], "blocks": {str(b.get("block_id")): str(b.get("text") or "") for b in before}, "answered": {str(g["gap_id"]): int(g["version"]) for g in gaps}, "target_block_ids": sorted(tids), "locked_block_ids": sorted(locked), "module_locked": bool(mod.get("human_locked"))}
        snaps[mid] = snap
        entries.append({"snap": snap, "before": before, "gaps": [{"gap_id": str(g["gap_id"]), "version": int(g["version"]), "req_id": g.get("req_id"), "module_id": mid, "block_id": str(g["block_id"]), "title": str(g.get("title") or ""), "question": str(g.get("question") or ""), "answer_text": g.get("answer_text"), "structured_answer": json_load(g.get("structured_answer_json"), {}) or {}, "effective_answer": str(g.get("answer_text") or "").strip() or _eff(g), "target_snippet": str(g.get("target_snippet") or "")} for g in gaps], "unresolved": [{"gap_id": str(g["gap_id"]), "status": str(g["status"]), "block_id": str(g["block_id"]), "req_id": g.get("req_id"), "title": str(g.get("title") or "")} for g in unresolved], "blocks": [{"block_id": str(b.get("block_id")), "kind": str(b.get("kind") or "paragraph"), "text": str(b.get("text") or ""), "locked": str(b.get("block_id")) in locked, "gap_ids": [str(g["gap_id"]) for g in gaps if str(g.get("block_id")) == str(b.get("block_id"))]} for b in before]})
    info = _info(st, document_revision=st["document"], fuse_snapshots=snaps)
    info["plan_extra"] = {"target_count": len(answered), "module_ids": sorted(snaps), "answered_gap_count": len(answered), "unresolved_gap_count": len(unresolved_all)}
    return [[e] for e in entries], info
def _fpkt(domain: WorkDomain, run_id: str, scope: Scope, part_id: str, base_rev: int, ref: dict[str, Any], chunk: list[dict[str, Any]], info: dict[str, Any]) -> dict[str, Any]:
    e, snap, mid = chunk[0], chunk[0]["snap"], chunk[0]["snap"]["module_id"]
    body = {"module": {"module_id": mid, "module_revision": snap["module_revision"], "editor_revision": snap["editor_revision"], "title": snap["title"]}, "targets": [{"id": mid, "kind": "gap_fuse", "module_id": mid, "title": snap["title"], "block_ids": snap["target_block_ids"]}], "sources": e["blocks"], "blocks": e["blocks"], "gaps": e["gaps"], "answered_gaps": e["gaps"], "unresolved_gaps": e["unresolved"], "snapshot": {"baseline_revision": snap["baseline"], "outline_revision": snap["outline"], "document_revision": snap["document"], "module_revision": snap["module_revision"], "editor_revision": snap["editor_revision"]}}
    g0 = e["gaps"][0]
    tpl = {"module_id": mid, "rewrites": [{"gap_id": g0["gap_id"], "block_id": g0["block_id"], "text": "<融合已答事实后的完整块文本>"}], "skipped": [], "unread": []}
    ins = "缺口融合零 API 契约：只融合 gaps 已由人拍板的事实，返回 rewrites [{gap_id,block_id,text}] 或 [{block_id,text}]；text 为融合后的完整目标块文本，必须包含回答事实/数字并删除该 gap_id 及【待补充：...】/待确认（GAP-...）标记；保留原块数值与未决缺口标记；严禁改写未绑定块；禁止 skipped/unread。"
    return _base(domain, run_id, scope, part_id, base_rev, ref, info, body, tpl, ins)
def _fchk(conn: Any, scope: Scope, paths: Any, m: dict[str, Any], meta: dict[str, Any], result: dict[str, Any], raw_bytes: int):
    pkt = _open(paths, scope, m, meta, result, raw_bytes, "gaps.fuse")
    mid = str((pkt.get("module") or {}).get("module_id") or "")
    snap = ((m.get("extra") or {}).get("fuse_snapshots") or {}).get(mid) or {}
    _fail(not snap or (result.get("module_id") and str(result.get("module_id")) != mid), "缺少缺口融合快照或 module_id 不一致", field="module_id")
    mod, _ed_ = _live(conn, scope, mid, snap)
    _fail(mod.get("human_locked") or set(snap.get("target_block_ids") or []) & set(snap.get("locked_block_ids") or []), "已答缺口目标块已人工锁定，拒绝自动融合", code="HUMAN_LOCKED_CONFLICT", field="module_id")
    raw = result.get("rewrites") if result.get("rewrites") is not None else result.get("blocks")
    _fail(not isinstance(raw, list) or not raw, "result.rewrites 必须为非空数组", field="rewrites")
    before = copy.deepcopy([dict(b) for b in pkt.get("blocks") or [] if isinstance(b, dict)])
    before_by = {str(b.get("block_id")): b for b in before}
    answered, by_gap = pkt.get("gaps") or [], {str(g["gap_id"]): g for g in pkt.get("gaps") or []}
    tids, updates = {str(g["block_id"]) for g in answered}, {}
    for item in raw:
        _fail(not isinstance(item, dict), "rewrites 元素须为对象", field="rewrites")
        gid = str(item.get("gap_id") or item.get("gap") or "")
        bid = str(item.get("block_id") or item.get("target") or item.get("local_id") or "")
        if gid and gid in by_gap:
            bid = bid or str(by_gap[gid]["block_id"])
        elif gid:
            _fail(True, "rewrite 引用了未答或不存在缺口", field="rewrites")
        _fail(not bid or bid not in before_by or bid not in tids, "rewrite 目标块不存在或未绑定已答缺口", code="GAP_APPLY_CONVERGENCE_FAILED", field="rewrites")
        text = str(item.get("text") or item.get("after_text") or item.get("new_text") or "").strip()
        _fail(not text, "rewrite.text 不能为空", field="rewrites")
        _fail(_CTRL.search(text) or _INJECTION_RE.search(text), "融合文本包含控制词", code="PROMPT_INJECTION_LEAK", field="rewrites")
        _fail(bid in updates and updates[bid] != text, "同一块提交了冲突的融合文本", field="rewrites")
        updates[bid] = text
    after = [{**b, "text": updates.get(str(b.get("block_id")), str(b.get("text") or ""))} for b in before]
    applied = [{**g, "block_id": str(g["block_id"])} for g in answered if str(g["block_id"]) in updates]
    _fail(not applied, "没有可融合的已答缺口", code="GAP_APPLY_CONVERGENCE_FAILED", field="rewrites")
    from core.services.core import CoreService
    report = CoreService(projects_root=_projects_root(conn)).workbench.gaps.verify_gap_apply_convergence(before, after, applied, pkt.get("unresolved_gaps") or [], module_id=mid)
    _fail(not report["ok"], "决策注入未通过收敛校验，已中止落盘", code="GAP_APPLY_CONVERGENCE_FAILED", field="rewrites", details=report)
    return [{"unit_id": mid, "rewrite_count": len(updates)}], [], [], {"module_id": mid, "before_blocks": before, "after_blocks": after, "applied_gaps": [{"gap_id": g["gap_id"], "version": int(g["version"]), "block_id": g["block_id"]} for g in applied], "unresolved_gaps": [{"gap_id": g["gap_id"], "status": g["status"], "block_id": g["block_id"], "version": int(g["version"])} for g in (pkt.get("unresolved_gaps") or [])], "convergence_report": report, "rewrites": [{"block_id": b, "after_text": t} for b, t in updates.items()]}
def _fpub(paths: Any, conn: Any, scope: Scope, actor: ActorContext, m: dict[str, Any], recs: dict[str, dict[str, Any]], *, dry_run: bool, engine: str, operation_key: str, projects_root: Path) -> dict[str, Any]:
    _scope_gate(conn, scope)
    extra, st = m.get("extra") or {}, _st(conn, scope)
    snaps = extra.get("fuse_snapshots") or {}
    _snap_ok(st, {"baseline": extra.get("baseline_revision"), "outline": extra.get("outline_revision"), "document": extra.get("document_revision")})
    staged, mids = [], []
    for p in m["parts"]:
        dr = recs[p["part"]]["domain_result"]
        mid = str(dr["module_id"])
        mod, ed = _live(conn, scope, mid, snaps.get(mid) or {})
        _fail(ed is None, "目标模块尚未落盘有效正文块，不能执行缺口融合", code="GAP_MODULE_NOT_APPLIED", field="module_id")
        _fail(mod.get("human_locked") or set((snaps.get(mid) or {}).get("target_block_ids") or []) & set(ed["locked"]), "已答缺口目标块已人工锁定，拒绝自动融合", code="HUMAN_LOCKED_CONFLICT", field="module_id")
        live = {str(b.get("block_id")): str(b.get("text") or "") for b in ed["blocks"] if isinstance(b, dict)}
        _fail(any(live.get(bid) != text for bid, text in ((snaps.get(mid) or {}).get("blocks") or {}).items()), "目标块已变化，请刷新后重试", code="STALE_REVISION")
        mids.append(mid)
        staged.append({"module_id": mid, "before_blocks": dr["before_blocks"], "after_blocks": dr["after_blocks"], "gaps": dr["applied_gaps"]})
    if dry_run:
        return {"would_publish": True, "baseline_revision": st["baseline"], "chapters": [], "module_ids": mids, "applied_gap_ids": [g["gap_id"] for x in staged for g in x["gaps"]]}
    from core.services.core import CoreService
    pub = CoreService(projects_root=projects_root).workbench.gaps.apply_agent_fusions_tx(conn, scope, actor, staged, expected_document_revision=int(extra.get("document_revision") or 0), operation_key=operation_key)
    first = mids[0] if len(mids) == 1 else None
    return {"baseline_revision": st["baseline"], "chapters": [], "generation_mode": "agent", **pub, "module_ids": mids, "module_id": first, "llm_invocations_added": 0, "next_actions": [{"type": "read_back", "reason": "回读已融合缺口、未决缺口与更新后的正文块", "command": f"tw --root {projects_root} --json --engine agent draft show -p {scope.project_id} -l {scope.lot_id} --module {first or '<MOD>'}"}]}
register_work_domain(WorkDomain("outline.plan", "outline.plan/1", dict, source_optional=True, prepare_hook=_op_prep, packet_hook=_op_pkt, check_part=_op_chk, publish_domain=_op_pub))
register_work_domain(WorkDomain("draft.blocks", "draft.blocks/1", dict, source_optional=True, prepare_hook=_bprep, packet_hook=_bpkt, check_part=_bchk, publish_domain=_bpub))
register_work_domain(WorkDomain("draft.rewrite", "draft.rewrite/1", dict, source_optional=True, prepare_hook=_rprep, packet_hook=_rpkt, check_part=_rchk, publish_domain=_rpub))
register_work_domain(WorkDomain("draft.rubric", "draft.rubric/1", dict, source_optional=True, prepare_hook=_uprep, packet_hook=_upkt, check_part=_uchk, publish_domain=_upub))
register_work_domain(WorkDomain("gaps.fuse", "gaps.fuse/1", dict, source_optional=True, prepare_hook=_fprep, packet_hook=_fpkt, check_part=_fchk, publish_domain=_fpub))
