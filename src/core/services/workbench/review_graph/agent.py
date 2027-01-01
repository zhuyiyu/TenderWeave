"""Zero-API host work handlers for Module E: review.blind and review.recheck."""
from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from pathlib import Path
from typing import Any

from core.errors import InvalidInputError
from core.services.workbench.agent_work import WorkDomain, _dump, register_work_domain
from core.services.workbench.deviation.agent import _base_pkt, _pkt_wrap, _read_pkt
from core.services.workbench.repository import StaleRevisionError, digest, json_dump
from core.services.workbench.review_graph.reconcile import SIX_STATES, _dispositions
from core.services.workbench.review_ops import _compact, _local_findings, _parse_docx, _scope_blocks, _split_list

_SEV = {"critical": "critical", "fatal": "critical", "blocking": "critical", "严重": "critical", "致命": "critical", "high": "high", "major": "high", "重要": "high", "高": "high", "medium": "medium", "moderate": "medium", "warning": "medium", "warn": "medium", "中": "medium", "low": "low", "minor": "low", "低": "low", "info": "info", "提示": "info"}
_STATE = {"fixed": "fixed", "已修": "fixed", "已修复": "fixed", "resolved": "fixed", "pending": "pending", "待补": "pending", "待补充": "pending", "open": "pending", "handed_to_commercial": "handed_to_commercial", "转商务": "handed_to_commercial", "转交商务": "handed_to_commercial", "accepted_risk": "accepted_risk", "决定保留": "accepted_risk", "接受风险": "accepted_risk", "accept_risk": "accepted_risk", "accepted": "accepted_risk", "保留": "accepted_risk", "new": "new", "新增": "new", "unreviewed_scope": "unreviewed_scope", "未审范围": "unreviewed_scope"}
_SELF = {"self_review", "self", "same_session", "writer_self_review", "self-check", "自查"}
_INDEP = {"independent_subagent", "independent", "fresh_session", "fresh_subagent", "independent_human", "clean_session", "isolated_subagent"}
_BID_KEYS = ("bid_docx", "bid_file", "bid_path", "target_docx", "target_file", "final_docx", "new_docx", "new_bid_docx", "revised_docx", "bid")
_PREV_KEYS = ("prev_findings", "prev_findings_file", "previous_findings", "prev_report", "prior_findings")
_SESSION_PLACEHOLDERS = {"n/a", "na", "none", "null", "nil", "undefined", "tbd", "todo", "default", "anonymous", "anon", "self", "self_review", "self-review", "writer", "reviewer", "session", "session_id", "id", "?", "??", "-", "agent", "subagent", "independent", "independent_subagent", "fresh_session", "clean_session", "占位", "未知", "同人", "同一会话", "相同会话"}


def _session_id(raw: Any) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    low = text.casefold()
    compact = re.sub(r"\s+", " ", low)
    if compact.startswith(("<", "{", "[")) and compact.endswith((">", "}", "]")):
        return None
    if any(token in compact for token in ("placeholder", "unknown", "占位", "未知", "example", "sample")):
        return None
    if compact.startswith("same") or compact in _SESSION_PLACEHOLDERS:
        return None
    return text


def _substantive(value: Any) -> bool:
    text = str(value or "").strip()
    if not text or not re.search(r"[^\W_]", text, re.UNICODE):
        return False
    return text.casefold() not in {"placeholder", "unknown", "n/a", "na", "none", "null", "nil", "undefined", "tbd", "todo"}


def _clean_tender(reqs: list[dict[str, Any]], docs: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    out_reqs: list[dict[str, Any]] = []
    for r in reqs:
        q = next((str(r.get(k) or "").strip() for k in ("quote", "source_quote") if _substantive(r.get(k))), "")
        if not q:
            continue
        out_reqs.append({**r, "quote": q, "source_quote": q, "title": str(r.get("title") or "").strip()})
    out_docs: list[dict[str, Any]] = []
    for d in docs:
        txt = str(d.get("text") or "").strip()
        if not _substantive(txt):
            continue
        out_docs.append({**d, "text": txt})
    return out_reqs, out_docs


def _need(bad: Any, msg: str, *, code: str | None = None, field: str | None = None, details: dict[str, Any] | None = None) -> None:
    if bad:
        raise InvalidInputError(msg, code=code, field=field, details=details)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _path(raw: Any, field: str, suffix: str, *, limit: int = 50 * 1024 * 1024) -> Path:
    text = str(raw or "").strip()
    _need(not text or "\x00" in text or ".." in re.split(r"[\\/]+", text), f"{field} 路径非法", field=field)
    p = Path(text).expanduser()
    _need(p.is_symlink() or not p.is_file() or p.suffix.lower() != suffix, f"{field} 不存在、为符号链接或格式非 {suffix}: {p}", field=field)
    _need(p.stat().st_size > limit, f"{field} 文件超过大小限制", field=field)
    return p.resolve(strict=True)


def _docx_bytes(data: bytes) -> dict[str, Any]:
    from docx import Document
    doc = Document(io.BytesIO(data))
    blocks, chapters, cur = [], [], "未分章"
    for p in doc.paragraphs:
        text = str(p.text or "").strip()
        style = str(getattr(p.style, "name", "") or "")
        if text and (re.match(r"^(?:heading|标题)\s*1$", style, re.I) or re.match(r"^第[一二三四五六七八九十百\d]+章\s*\S", text)):
            cur = text
            if text not in chapters:
                chapters.append(text)
        if text:
            blocks.append({"chapter": cur, "headings": cur, "location": f"段落{len(blocks) + 1}", "text": text, "comment_ids": [], "comment_count": 0, "rev_count": 0, "hrefs": []})
    for ti, table in enumerate(doc.tables):
        for ri, row in enumerate(table.rows):
            line = " | ".join(str(c.text or "").strip() for c in row.cells if str(c.text or "").strip())
            if line:
                blocks.append({"chapter": cur, "headings": cur, "location": f"表格{ti + 1}行{ri + 1}", "text": line, "comment_ids": [], "comment_count": 0, "rev_count": 0, "hrefs": []})
    try:
        imgs = sum(1 for n in zipfile.ZipFile(io.BytesIO(data)).namelist() if n.startswith("word/media/"))
    except Exception:
        imgs = 0
    return {"path": "<inline>", "blocks": blocks, "tables": [], "all_chapters": chapters, "image_count": imgs, "comment_count": 0, "comment_refs": 0, "unreferenced_comment_ids": [], "revision_count": 0, "external_links": [], "submission_forensics": {}}


def _inline_bid(spec: dict[str, Any]) -> dict[str, Any] | None:
    raw = spec.get("bid_blocks") if isinstance(spec.get("bid_blocks"), list) else None
    if raw is not None:
        blocks = [{"chapter": str(x.get("chapter") or "未分章"), "headings": str(x.get("chapter") or ""), "location": str(x.get("location") or f"段落{i + 1}"), "text": str(x.get("text") or ""), "comment_ids": [], "rev_count": 0, "hrefs": []} for i, x in enumerate(raw) if isinstance(x, dict) and str(x.get("text") or "").strip()]
        chapters = list(dict.fromkeys(b["chapter"] for b in blocks))
        return {"path": "<inline>", "blocks": blocks, "tables": [], "all_chapters": chapters, "image_count": int(spec.get("image_count") or 0), "comment_count": 0, "comment_refs": 0, "unreferenced_comment_ids": [], "revision_count": 0, "external_links": [], "submission_forensics": {}}
    if isinstance(spec.get("bid_text"), str) and spec["bid_text"].strip():
        lines = [x.strip() for x in spec["bid_text"].splitlines() if x.strip()]
        blocks = [{"chapter": "未分章", "headings": "", "location": f"段落{i + 1}", "text": x, "comment_ids": [], "rev_count": 0, "hrefs": []} for i, x in enumerate(lines)]
        return {"path": "<inline>", "blocks": blocks, "tables": [], "all_chapters": [], "image_count": int(spec.get("image_count") or 0), "comment_count": 0, "comment_refs": 0, "unreferenced_comment_ids": [], "revision_count": 0, "external_links": [], "submission_forensics": {}}
    return None


def _spec(fn: str, data: bytes) -> dict[str, Any]:
    if Path(fn).suffix.lower() != ".json":
        return {}
    try:
        obj = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise InvalidInputError("任务规格 --file 不是合法 UTF-8 JSON", field="file") from exc
    _need(not isinstance(obj, dict), "任务规格 JSON 根节点须为对象", field="file")
    return obj


def _strings(value: Any) -> list[str]:
    out: list[str] = []
    def walk(v: Any) -> None:
        if isinstance(v, str):
            s = v.strip()
            if s:
                out.append(s)
        elif isinstance(v, dict):
            known = [k for k in ("bid", "tender", "quote", "evidence", "text", "source_quote", "bid_quote", "tender_quote") if k in v]
            for k in (known or list(v)):
                walk(v[k])
        elif isinstance(v, (list, tuple)):
            for item in v:
                walk(item)
    walk(value)
    return list(dict.fromkeys(out))


def _ref_parts(ref: Any) -> tuple[str, str, str]:
    if isinstance(ref, dict):
        ch = str(ref.get("chapter") or "").strip()
        loc = str(ref.get("location") or ref.get("block_id") or ref.get("paragraph") or ref.get("ref") or ref.get("label") or "").strip()
        q = str(ref.get("quote") or ref.get("evidence") or ref.get("text") or "").strip()
        return ch, loc, q
    text = str(ref or "").strip()
    return "", text, ""


def _ref_text(ref: Any) -> str:
    ch, loc, _q = _ref_parts(ref)
    if ch and loc:
        return f"{ch} {loc}"
    return loc or ch


def _finding_quotes(raw: dict[str, Any]) -> list[str]:
    vals: list[str] = []
    for key in ("quotes", "quote", "evidence", "source_quote", "bid_quote", "tender_quote"):
        if key in raw:
            vals.extend(_strings(raw[key]))
    for key in ("bid_ref", "tender_ref"):
        ref = raw.get(key)
        if isinstance(ref, dict) and ref.get("quote"):
            vals.extend(_strings(ref.get("quote")))
    return list(dict.fromkeys(vals))


def _norm_prev_item(item: dict[str, Any]) -> dict[str, Any]:
    d = dict(item)
    q = str(d.get("quote") or d.get("evidence") or d.get("source_quote") or "").strip() or (_finding_quotes(d)[0] if _finding_quotes(d) else "")
    if q:
        d.setdefault("quote", q)
        d.setdefault("evidence", q)
    ch, loc, rq = _ref_parts(d.get("bid_ref"))
    ch = ch or str(d.get("chapter") or "").strip()
    loc = loc or str(d.get("location") or "").strip()
    if ch:
        d.setdefault("chapter", ch)
    if loc:
        d.setdefault("location", loc)
        d.setdefault("source", str(d.get("source") or loc))
    if not d.get("finding_id") and not d.get("id"):
        d["finding_id"] = "F-" + digest([str(d.get("rule") or ""), ch, loc, q])[:12].upper()
    d.setdefault("id", d.get("finding_id"))
    d.setdefault("finding_id", d.get("id"))
    if rq and not d.get("quote"):
        d["quote"] = rq
    return d


def _load_prev(raw: Any, field: str = "prev_findings") -> tuple[list[dict[str, Any]], str | None, str | None]:
    if raw is None:
        return [], None, None
    path = None
    sha = None
    if isinstance(raw, (str, Path)):
        p = _path(raw, field, ".json", limit=20 * 1024 * 1024)
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise InvalidInputError(f"{field} 不是合法 UTF-8 JSON", field=field) from exc
        path, sha = str(p), _sha(p.read_bytes())
    else:
        obj = raw
    from core.services.workbench.review_graph.reconcile import _prev_list
    items = [_norm_prev_item(x) for x in _prev_list(obj)]
    return items, path, sha


def _scope_spec(spec: dict[str, Any]) -> tuple[list[str], list[str], bool, int, str]:
    scope = spec.get("scope") if isinstance(spec.get("scope"), dict) else {}
    def pick(*keys: Any) -> Any:
        for k in keys:
            if k in spec and spec[k] is not None:
                return spec[k]
            if k in scope and scope[k] is not None:
                return scope[k]
        return None
    def sl(raw: Any) -> list[str]:
        if raw is None:
            return []
        return _split_list([raw] if isinstance(raw, str) else list(raw))
    includes = sl(pick("include_chapters", "included_chapters", "chapters"))
    vendors = sl(pick("exclude_vendors", "excluded_vendors"))
    only_disq = bool(pick("only_disqualifiers", "only_disqualifier") or False)
    mr = pick("max_rounds")
    max_rounds = 2 if mr is None else int(mr)
    _need(max_rounds not in {1, 2}, "max_rounds 仅允许 1 或 2", field="max_rounds")
    declared = pick("declared_scope") or pick("scope_label") or ""
    return includes, vendors, only_disq, max_rounds, str(declared)


def _tender_basis(spec: dict[str, Any], conn: Any, scope: Any) -> tuple[bool, list[dict[str, Any]], list[dict[str, Any]], str | None, str | None]:
    flag = spec.get("has_tender_basis", spec.get("tender_basis_available"))
    if flag is False:
        return False, [], [], None, None
    reqs: list[dict[str, Any]] = []
    docs: list[dict[str, Any]] = []
    tpath, tsha = None, None
    def add_req(x: Any, idx: int) -> None:
        if isinstance(x, str):
            reqs.append({"req_id": f"TREQ-{idx:03d}", "title": "", "quote": x, "source_quote": x})
        elif isinstance(x, dict):
            q = str(x.get("quote") or x.get("source_quote") or x.get("title") or "")
            reqs.append({**x, "req_id": str(x.get("req_id") or f"TREQ-{idx:03d}"), "title": str(x.get("title") or ""), "quote": q, "source_quote": str(x.get("source_quote") or q), "requirement_level": str(x.get("requirement_level") or x.get("level") or "normal"), "requirement_domain": str(x.get("requirement_domain") or x.get("domain") or "technical"), "clause_label": str(x.get("clause_label") or "")})
    raw_req = spec.get("tender_requirements")
    if isinstance(raw_req, list):
        for i, x in enumerate(raw_req, 1):
            add_req(x, i)
    tb = spec.get("tender_basis")
    if isinstance(tb, str) and tb.strip():
        if Path(tb).suffix.lower() == ".docx":
            p = _path(tb, "tender_basis", ".docx")
            docs.extend(_parse_docx(p, "tender_docx")["blocks"])
            tpath, tsha = str(p), _sha(p.read_bytes())
        else:
            docs.append({"id": "T1", "chapter": "招标依据", "location": "tender_basis", "text": tb.strip()})
    elif isinstance(tb, list):
        for i, x in enumerate(tb, 1):
            if isinstance(x, str):
                docs.append({"id": f"T{i}", "chapter": "招标依据", "location": f"依据{i}", "text": x})
            elif isinstance(x, dict):
                if x.get("quote") or x.get("source_quote"):
                    add_req(x, len(reqs) + 1)
                else:
                    docs.append({"id": f"T{i}", "chapter": str(x.get("chapter") or "招标依据"), "location": str(x.get("location") or f"依据{i}"), "text": str(x.get("text") or "")})
    elif isinstance(tb, dict):
        if isinstance(tb.get("requirements"), list):
            for i, x in enumerate(tb["requirements"], 1):
                add_req(x, i)
        if isinstance(tb.get("text"), str) and tb["text"].strip():
            docs.append({"id": "T1", "chapter": str(tb.get("chapter") or "招标依据"), "location": str(tb.get("location") or "tender_basis"), "text": tb["text"].strip()})
    for key in ("tender_docx", "tender_file", "tender_path"):
        raw = spec.get(key)
        if isinstance(raw, str) and raw.strip():
            p = _path(raw, key, ".docx")
            docs.extend(_parse_docx(p, "tender_docx")["blocks"])
            tpath, tsha = str(p), _sha(p.read_bytes())
            break
    explicit_basis = "tender_basis" in spec or "tender_requirements" in spec
    if not reqs and not docs and flag is not False and not explicit_basis:
        rows = conn.execute("SELECT req_id,title,source_quote,requirement_level,requirement_domain,clause_label FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1 ORDER BY COALESCE(source_order,999999999),req_id", (scope.project_id, scope.lot_id)).fetchall()
        reqs = [{"req_id": str(r["req_id"]), "title": str(r["title"] or ""), "quote": str(r["source_quote"] or ""), "source_quote": str(r["source_quote"] or ""), "requirement_level": str(r["requirement_level"] or "normal"), "requirement_domain": str(r["requirement_domain"] or "technical"), "clause_label": str(r["clause_label"] or "")} for r in rows]
    reqs, docs = _clean_tender(reqs, docs)
    return bool(reqs or docs), reqs, docs, tpath, tsha


def _visual(raw: Any, image_count: int, declared: dict[str, Any] | None = None) -> dict[str, Any]:
    base = declared if isinstance(declared, dict) else {}
    explicit_unverified = False

    def parse_verified(v: Any) -> bool | None:
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            low = v.strip().casefold()
            if low in {"1", "true", "yes", "y", "verified", "ok", "pass", "complete", "done"}:
                return True
            if low in {"0", "false", "no", "n", "unverified", "unchecked", "pending", "incomplete", "not_checked", "not_verified", "未验", "未核验", "未看图", "未完成"}:
                return False
        return None

    def is_unverified_status(v: Any) -> bool:
        s = str(v or "").strip().casefold()
        if not s or s in {"no_images", "none", "not_applicable", "n/a", "na"}:
            return False
        return any(tok in s for tok in ("unverified", "unchecked", "pending", "incomplete", "partial", "not_checked", "not_verified", "missing", "未验", "未核", "未看", "未完成", "待核验"))

    def positive_unchecked(v: Any) -> bool:
        if isinstance(v, bool):
            return v
        if isinstance(v, (list, tuple, set, dict)):
            return len(v) > 0
        try:
            return float(v) > 0
        except (TypeError, ValueError):
            return str(v or "").strip().casefold() in {"true", "yes", "y", "unverified", "unchecked"}

    unchecked_keys = ("unchecked_images", "images_unchecked", "unviewed_images", "unverified_images", "pending_images", "missing_images", "unchecked_count", "unverified_count", "unchecked", "unviewed")
    if isinstance(raw, dict):
        total = raw.get("images_total", raw.get("total", base.get("images_total", image_count)))
        checked = raw.get("images_checked", raw.get("checked", base.get("images_checked", 0)))
        if "visual_verified" in raw:
            verified = raw.get("visual_verified")
        elif "verified" in raw:
            verified = raw.get("verified")
        elif "visual_verified" in base:
            verified = base.get("visual_verified")
        else:
            verified = base.get("verified")
        if isinstance(checked, bool):
            checked = 0
            if verified is None:
                verified = False
        if isinstance(total, bool):
            total = 0
        parsed_verified = parse_verified(verified)
        if parsed_verified is not None:
            verified = parsed_verified
            if parsed_verified is False:
                explicit_unverified = True
        if is_unverified_status(raw.get("status", raw.get("visual_status", raw.get("image_status", base.get("status"))))):
            explicit_unverified = True
        if any(positive_unchecked(raw.get(key, base.get(key))) for key in unchecked_keys):
            explicit_unverified = True
    elif isinstance(raw, list):
        total, checked, verified = image_count, len(raw), len(raw) >= image_count
    elif isinstance(raw, bool):
        total, checked, verified = image_count, 0, raw
        if not raw:
            explicit_unverified = True
    elif raw is None:
        total, checked = base.get("images_total", image_count), base.get("images_checked", 0)
        if "visual_verified" in base:
            verified = base.get("visual_verified")
        elif "verified" in base:
            verified = base.get("verified")
        else:
            verified = image_count == 0
        if isinstance(checked, bool):
            checked = 0
            if verified is None:
                verified = False
        if "visual_verified" in base or "verified" in base:
            parsed_verified = parse_verified(verified)
            if parsed_verified is not None:
                verified = parsed_verified
                if parsed_verified is False:
                    explicit_unverified = True
        if is_unverified_status(base.get("status", base.get("visual_status", base.get("image_status")))):
            explicit_unverified = True
        if any(positive_unchecked(base.get(key)) for key in unchecked_keys):
            explicit_unverified = True
    else:
        raise InvalidInputError("visual_coverage 格式非法", field="visual_coverage")
    try:
        total_i, checked_i = max(0, int(total)), max(0, int(checked))
    except (TypeError, ValueError) as exc:
        raise InvalidInputError("visual_coverage 计数必须为整数", field="visual_coverage") from exc
    effective_total = max(image_count, total_i)
    total_ok = total_i >= image_count
    counts_ok = effective_total == 0 or (total_ok and checked_i >= effective_total)
    verified_b = bool(verified) if verified is not None else counts_ok
    if effective_total == 0:
        ok = not explicit_unverified
        status = "no_images" if ok else "unverified"
        visual_verified = ok
    else:
        ok = bool(verified_b and counts_ok and not explicit_unverified)
        status = "verified" if ok else "unverified"
        visual_verified = ok
    return {"images_total": effective_total, "effective_images_total": effective_total, "images_checked": checked_i, "visual_verified": visual_verified, "declared_images_total": total_i, "actual_image_count": image_count, "visual_ok": ok, "status": status, "explicit_unverified": explicit_unverified}


def _independence(result: dict[str, Any], writer: str | None) -> dict[str, Any]:
    origin = result.get("origin") if isinstance(result.get("origin"), dict) else {}
    ind = result.get("independence") if isinstance(result.get("independence"), dict) else {}
    rev = result.get("reviewer") if isinstance(result.get("reviewer"), dict) else {}
    reviewer_raw = result.get("reviewer_session") or result.get("reviewer_session_ref") or result.get("session_ref") or rev.get("session_id") or rev.get("session_ref") or ind.get("reviewer_session") or origin.get("session_ref") or ""
    reviewer = _session_id(reviewer_raw)
    result_writer_raw = result.get("writer_session") or result.get("writer_session_ref") or ind.get("writer_session") or origin.get("writer_session_ref") or origin.get("writer_session") or ""
    result_writer = _session_id(result_writer_raw)
    snapshot_writer = _session_id(writer)
    writer_out = snapshot_writer or result_writer
    writer_evidence_ok = bool(snapshot_writer) and not (str(result_writer_raw or "").strip() and not result_writer) and (not result_writer or result_writer.casefold() == snapshot_writer.casefold())
    mode = str(result.get("review_mode") or result.get("mode") or ind.get("mode") or origin.get("mode") or origin.get("executor") or "").strip().lower()
    claimed: bool | None = None
    for key in ("independent_review", "independent"):
        if isinstance(result.get(key), bool):
            claimed = result[key]
    if claimed is None and isinstance(ind.get("verified"), bool):
        claimed = ind["verified"]
    if claimed is None and isinstance(ind.get("independent"), bool):
        claimed = ind["independent"]
    if claimed is None and isinstance(rev.get("independent"), bool):
        claimed = rev["independent"]
    if claimed is None and isinstance(result.get("subagent"), bool):
        claimed = result["subagent"]
    if claimed is None and mode in _INDEP:
        claimed = True
    if claimed is None and mode in _SELF:
        claimed = False
    self_decl = bool(result.get("self_review") is True or mode in _SELF or claimed is False)
    pending_explicit = result.get("pending_independent_review") is True
    mode_ok = mode in _INDEP
    distinct = bool(writer_out and reviewer and writer_out.casefold() != reviewer.casefold())
    verified = bool(claimed is True and mode_ok and reviewer and writer_evidence_ok and distinct and not self_decl and not pending_explicit)
    if verified:
        status, note = "independent_review", "已记录独立子代理或干净会话标识，且与撰写会话不同"
    elif self_decl or (writer_out and reviewer and writer_out.casefold() == reviewer.casefold()):
        status, note = "self_review", "检测到自审或同一会话，不得冒充独立盲审，已降级为待独立复核"
    elif not reviewer:
        status, note = "pending_independent_review", "未提供有效独立审查者会话标识（空值或占位符无效），无法验证独立性，已标待独立复核"
    elif not snapshot_writer:
        status, note = "pending_independent_review", "缺少有效撰写者/源会话记录（空值或占位符无效），无法验证独立性，已标待独立复核"
    elif not writer_evidence_ok:
        status, note = "pending_independent_review", "提交的撰写者会话与任务快照不一致或无效，无法验证独立性，已标待独立复核"
    elif not mode_ok:
        status, note = "pending_independent_review", "缺少有效独立子代理或干净会话模式证明，已标待独立复核"
    else:
        status, note = "pending_independent_review", "独立性证据不足或无法与撰写会话比对，已标待独立复核"
    return {"independent_review": verified, "independence_verified": verified, "pending_independent_review": not verified, "review_mode": status, "reviewer_session": reviewer or None, "writer_session": writer_out or None, "sessions_distinct": distinct, "self_review_only": status == "self_review", "independence_note": note}


def _normalize_finding(raw: Any, bid_text: str, tender_text: str, has_tender: bool, idx: int) -> dict[str, Any]:
    _need(not isinstance(raw, dict), f"findings[{idx}] 须为对象", field="findings")
    rule = str(raw.get("rule") or raw.get("code") or "").strip()
    _need(not rule, f"findings[{idx}] 缺少 rule", field="findings")
    sev_raw = str(raw.get("severity") or raw.get("level") or "").strip()
    severity = _SEV.get(sev_raw.casefold()) or _SEV.get(sev_raw)
    _need(severity is None, f"findings[{idx}] severity 非法: {sev_raw}", field="findings")
    bid_ref_raw = raw.get("bid_ref") if raw.get("bid_ref") is not None else (raw.get("location") if raw.get("location") is not None else raw.get("bid_location"))
    _need(bid_ref_raw is None or (isinstance(bid_ref_raw, str) and not bid_ref_raw.strip()) or (isinstance(bid_ref_raw, dict) and not _ref_text(bid_ref_raw)), f"findings[{idx}] 缺少 bid_ref 原文定位", field="findings")
    quotes = _finding_quotes(raw)
    _need(not quotes, f"findings[{idx}] 缺少 quotes 原文引文", code="REVIEW_QUOTE_REQUIRED", field="findings")
    norm_bid, norm_tender = _compact(bid_text), _compact(tender_text)
    matched_bid = False
    missing: list[str] = []
    for q in quotes:
        nq = _compact(q)
        if len(nq) < 2:
            missing.append(q[:30])
            continue
        in_bid, in_tender = nq in norm_bid, bool(norm_tender and nq in norm_tender)
        if in_bid:
            matched_bid = True
        elif not in_tender:
            missing.append(q[:60])
    _need(bool(missing), f"findings[{idx}] 引文无法在待审终稿或招标依据中定位（禁止伪造定位）", code="REVIEW_QUOTE_UNVERIFIED", field="findings", details={"missing_quotes": missing[:5]})
    _need(not matched_bid, f"findings[{idx}] 未提供待审终稿中的原文引文定位", code="REVIEW_BID_QUOTE_REQUIRED", field="findings")
    ch, loc, rq = _ref_parts(bid_ref_raw)
    chapter = str(raw.get("chapter") or ch or "全文").strip() or "全文"
    location = str(raw.get("location") or loc or (str(bid_ref_raw).strip() if isinstance(bid_ref_raw, str) else "") or f"发现{idx + 1}").strip()
    bid_ref = _ref_text(bid_ref_raw) or location
    issue = str(raw.get("issue") or raw.get("title") or raw.get("description") or "").strip()
    _need(not issue, f"findings[{idx}] 缺少 issue 问题说明", field="findings")
    fix = str(raw.get("fix") or raw.get("fix_instruction") or raw.get("suggestion") or raw.get("remediation") or "").strip() or "请人工核对原文并修订后复核"
    tender_ref_raw = raw.get("tender_ref") if raw.get("tender_ref") is not None else raw.get("tender_location")
    tender_ref = _ref_text(tender_ref_raw) if isinstance(tender_ref_raw, dict) else str(tender_ref_raw or "").strip()
    conf_raw = raw.get("confidence")
    if conf_raw is None:
        conf = 0.5
    else:
        try:
            conf = float(conf_raw)
        except (TypeError, ValueError) as exc:
            raise InvalidInputError(f"findings[{idx}] confidence 必须为数字", field="findings") from exc
        if 1.0 < conf <= 100.0:
            conf = conf / 100.0
    _need(conf < 0.0 or conf > 1.0, f"findings[{idx}] confidence 须在 0..1", field="findings")
    fid = str(raw.get("finding_id") or raw.get("id") or "").strip() or ("F-" + digest([rule, chapter, location, quotes[0]])[:12].upper())
    quote = next((q for q in quotes if _compact(q) in norm_bid), quotes[0])
    is_disq = bool(raw.get("is_disqualifier")) or severity == "critical" or "DISQUAL" in rule.upper() or "否决" in issue or "废标" in issue
    return {"finding_id": fid, "id": fid, "rule": rule, "severity": severity, "tender_ref": tender_ref, "bid_ref": bid_ref, "quotes": quotes, "issue": issue, "fix": fix, "confidence": round(conf, 4), "chapter": chapter, "location": location, "source": location, "quote": quote, "evidence": quote, "is_disqualifier": is_disq, "evidence_fact_unchanged": True}


def _prep(kind: str, fn: str, data: bytes, parts_count: Any, units_per_part: Any, conn: Any, scope: Any, extra_kw: dict[str, Any]):
    spec = _spec(fn, data)
    bid_path = bid_sha = None
    source_label = fn
    parsed = None
    if spec:
        raw_bid = next((spec[k] for k in _BID_KEYS if isinstance(spec.get(k), str) and spec[k].strip()), None)
        if raw_bid:
            p = _path(raw_bid, "bid_docx", ".docx")
            raw_bytes = p.read_bytes()
            bid_path, bid_sha, source_label = str(p), _sha(raw_bytes), p.name
            parsed = _parse_docx(p, "bid_docx")
        else:
            parsed = _inline_bid(spec)
            _need(parsed is None, f"{kind} 规格需指定待审终稿 bid_docx 路径（或 bid_text/bid_blocks）", field="bid_docx")
            bid_sha = _sha(json_dump({"blocks": parsed["blocks"], "image_count": parsed["image_count"]}).encode("utf-8"))
    else:
        _need(not data, f"{kind} 需要 --file spec.json 或待审终稿 .docx", field="file")
        bid_sha = _sha(data)
        parsed = _docx_bytes(data)
    raw_prev = next((spec[k] for k in _PREV_KEYS if spec.get(k) is not None), None)
    if kind == "review.recheck":
        _need(raw_prev is None, "review.recheck 需要上轮缺陷清单 prev_findings", field="prev_findings")
    prev_items, prev_path, prev_sha = _load_prev(raw_prev) if raw_prev is not None else ([], None, None)
    if kind == "review.recheck":
        _need(not prev_items, "上轮缺陷清单为空，无法复审", field="prev_findings")
    includes, vendors, only_disq, max_rounds, declared = _scope_spec(spec)
    has_tender, reqs, docs, tender_path, tender_sha = _tender_basis(spec, conn, scope)
    kept, _skipped = _scope_blocks(parsed, includes, vendors)
    _need(not kept, "声明范围内没有可审正文块", code="EMPTY_REVIEW_SCOPE", field="scope")
    image_count = int(parsed.get("image_count") or 0)
    visual_decl = dict(spec.get("visual_coverage") or {}) if isinstance(spec.get("visual_coverage"), dict) else {}
    for key in ("visual_verified", "images_checked", "images_total", "visual_status", "image_status", "unchecked_images", "images_unchecked", "unviewed_images", "unverified_images", "pending_images", "missing_images"):
        if key in spec and key not in visual_decl:
            visual_decl[key] = spec[key]
    visual = _visual(visual_decl or None, image_count, {})
    sources, targets = [], []
    for i, b in enumerate(kept, 1):
        bid = f"B{i:04d}"
        row = {"id": bid, "chapter": str(b.get("chapter") or "全文"), "location": str(b.get("location") or f"段落{i}"), "text": str(b.get("text") or "")}
        sources.append(row)
        targets.append({"id": bid, "kind": "block", "chapter": row["chapter"], "location": row["location"]})
    included_ch = list(dict.fromkeys(str(b["chapter"]) for b in kept))
    all_ch = list(parsed.get("all_chapters") or [])
    excluded_ch = [ch for ch in all_ch if ch not in included_ch] if (includes or vendors) else []
    unrev: list[str] = []
    if vendors:
        unrev.extend(vendors)
    unrev.extend(excluded_ch)
    if only_disq:
        unrev.append("仅查废标红线项（未查评分/一致性等范围）")
    if not has_tender:
        unrev.append("缺少招标依据（无招标依据）：仅审稿件内部一致性，不得宣称符合招标要求")
    if not visual["visual_ok"]:
        unrev.append(f"内嵌图片未完成视觉核验（未看图，已核 {visual['images_checked']}/{visual['images_total']}）")
    unrev = list(dict.fromkeys(unrev))
    scope_boundary = {"included_chapters": included_ch, "requested_chapters": includes, "excluded_chapters": excluded_ch, "excluded_vendors": vendors, "only_disqualifiers": only_disq, "declared_scope": declared, "max_rounds": max_rounds, "has_tender_basis": has_tender, "tender_basis_available": has_tender, "unreviewed_scope": unrev, "whole_book_pass_allowed": False, "compliance_claim_allowed": False, "statement": "本次为声明范围内的只读独立盲审；部分审查、未看图、缺依据或未独立复核时不得宣称整本合格或符合招标要求。"}
    writer = str(spec.get("writer_session") or spec.get("writer_session_ref") or spec.get("writer_session_id") or spec.get("writing_session") or spec.get("source_session") or spec.get("source_session_ref") or "").strip() or None
    entry = {"sources": sources, "targets": targets, "scope_boundary": scope_boundary, "tender_basis": reqs, "tender_sources": docs, "has_tender_basis": has_tender, "prev_findings": prev_items, "visual_coverage": visual, "bid_meta": {"source_label": source_label, "sha256": bid_sha, "block_count": len(kept), "chapter_count": len(included_ch), "image_count": image_count, "all_chapters": all_ch, "bid_path": bid_path}, "writer_session": writer, "max_rounds": max_rounds, "declared_scope": declared, "review_kind": kind}
    snapshot = {"review_kind": kind, "bid_path": bid_path, "bid_sha256": bid_sha, "prev_path": prev_path, "prev_sha256": prev_sha, "tender_path": tender_path, "tender_sha256": tender_sha, "writer_session_ref": writer, "has_tender_basis": has_tender, "image_count": image_count, "target_ids": [t["id"] for t in targets], "scope_boundary": scope_boundary, "max_rounds": max_rounds}
    info = {"source_kind": "reference", "run_extra": {"review_kind": kind, "review_snapshot": snapshot}, "plan_extra": {"review_kind": kind, "target_count": len(targets), "block_count": len(targets), "chapter_count": len(included_ch), "finding_count": len(prev_items), "has_tender_basis": has_tender, "image_count": image_count}, "prepare_extra": {"review_kind": kind, "has_tender_basis": has_tender, "unreviewed_scope": unrev, "whole_book_pass_allowed": False, "compliance_claim_allowed": False}}
    return [[entry]], info


def _pkt(domain: WorkDomain, run_id: str, scope: Any, part_id: str, base_rev: int, ref: dict[str, Any], chunk: list[dict[str, Any]], info: dict[str, Any]) -> dict[str, Any]:
    e, kind = chunk[0], domain.kind
    core = _base_pkt(domain, run_id, scope, part_id, base_rev, ref, info)
    core.update({"read_only": True, "review_kind": kind, "targets": e["targets"], "sources": e["sources"], "scope_boundary": e["scope_boundary"], "tender_basis": e["tender_basis"], "has_tender_basis": e["has_tender_basis"], "tender_basis_available": e["has_tender_basis"], "tender_sources": e["tender_sources"], "visual_coverage": e["visual_coverage"], "max_rounds": e["max_rounds"], "declared_scope": e["declared_scope"], "bid_meta": e["bid_meta"], "image_audit": {"embedded_image_count": int(e["bid_meta"]["image_count"]), "images_total": int(e["visual_coverage"]["images_total"]), "effective_images_total": int(e["visual_coverage"]["images_total"]), "declared_images_total": int(e["visual_coverage"].get("declared_images_total", 0)), "images_checked": int(e["visual_coverage"]["images_checked"]), "status": e["visual_coverage"]["status"]}, "isolation": {"read_only": True, "no_writer_history": True, "allowed_inputs": ["declared_scope", "tender_basis", "target_bid", "prev_findings_optional"], "forbidden": ["writer_history", "draft_history", "project_db", "global_memory", "prior_conclusions", "writer_notes"]}, "session_policy": {"require_independent_reviewer": True, "record_reviewer_and_writer_sessions": True, "self_review_must_be_labeled": True}})
    if kind == "review.recheck" or e["prev_findings"]:
        core["prev_findings"] = e["prev_findings"]
    first = e["targets"][0] if e["targets"] else {"id": "B0001", "chapter": "全文", "location": "段落1"}
    tpl = {"findings": [{"rule": "<规则编号>", "severity": "high", "tender_ref": "<招标依据定位或留空>", "bid_ref": f"{first['id']} / {first['location']}", "quotes": ["<待审终稿原文片段>"], "issue": "<问题说明>", "fix": "<修订建议>", "confidence": 0.9}], "checked_ids": [t["id"] for t in e["targets"][:2]], "unverified_scope": [], "visual_coverage": {"images_total": e["visual_coverage"]["images_total"], "images_checked": e["visual_coverage"]["images_checked"], "visual_verified": e["visual_coverage"]["visual_verified"]}, "reviewer_session": "<独立子代理或干净会话标识>", "writer_session": "<撰写会话标识，如已知>", "review_mode": "independent_subagent", "independent_review": True, "skipped": [], "unread": []}
    if kind == "review.recheck":
        prev_id = str((e["prev_findings"][0] if e["prev_findings"] else {}).get("finding_id") or "<上轮 finding_id>")
        tpl["dispositions"] = [{"finding_id": prev_id, "disposition": "accepted_risk", "reason": "<人工决定理由>"}]
    ins = "独立盲审零 API 契约：仅阅读本只读包（声明范围、招标依据、待审终稿与可选上轮清单），严禁引入撰写历史、项目库、全局记忆或旧结论；不得改写原文或自动改稿。逐条返回 findings[{rule,severity,tender_ref,bid_ref,quotes,issue,fix,confidence}]，quotes 必须逐字来自待审终稿或招标依据，bid_ref 必须给出原文定位；checked_ids 列出实际检查过的目标（只能用包内 targets 的 id/章节/位置，不得伪造），未查部分写入 unverified_scope。必须如实记录 reviewer_session/writer_session/review_mode/independent_review：只有独立子代理或全新干净会话且会话标识可区分才算独立盲审；无独立子代理或自审时标 self_review/pending_independent_review 并诚实降级为待独立复核，不得冒充独立盲审。无招标依据时不得宣称符合招标要求；有内嵌图片但未看图必须 visual_coverage 如实标未验且不得放行；局部审查、缺依据、未看图或关键缺陷未闭环均不得宣称整本合格。复审 review.recheck 须对照 prev_findings 输出六态处置 fixed/pending/handed_to_commercial/accepted_risk/new/unreviewed_scope；人工接受风险或转商务只记录决定与理由，不改写证据事实；禁止 skipped/unread。"
    return _pkt_wrap(core, {"schema": "tw.result/1", "kind": kind, "run": run_id, "part": part_id, "epoch": 1, **tpl}, ins)


def _parse_decisions(raw: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    def add(fid: str, state_raw: Any, reason: Any) -> None:
        st_raw = str(state_raw or "").strip()
        st = _STATE.get(st_raw.casefold()) or _STATE.get(st_raw)
        _need(st is None, f"人工处置状态非法: {st_raw}", field="dispositions")
        out.append({"finding_id": str(fid or "").strip(), "disposition": st, "reason": str(reason or "")[:500]})
    if raw is None:
        return out
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                fid = str(item.get("finding_id") or item.get("prev_id") or item.get("id") or item.get("decision_id") or "")
                add(fid, item.get("disposition") or item.get("state") or item.get("status") or item.get("decision") or item.get("human_disposition"), item.get("reason") or item.get("note") or item.get("decision_reason"))
    elif isinstance(raw, dict):
        if any(k in raw for k in ("counts", "fixed", "pending", "items", "decision_ledger")) and "disposition" not in raw:
            return out
        for k, v in raw.items():
            if isinstance(v, str):
                add(k, v, "")
            elif isinstance(v, dict):
                add(k, v.get("disposition") or v.get("state") or v.get("status") or v.get("decision"), v.get("reason") or v.get("note"))
    else:
        raise InvalidInputError("dispositions/human_decisions 必须为数组或对象", field="dispositions")
    return out


def _augment_unreviewed(disp: dict[str, Any], items: list[str]) -> None:
    existing = {str(x.get("reason") or "") for x in disp.get("unreviewed_scope") or [] if isinstance(x, dict)}
    for i, text in enumerate(dict.fromkeys(x for x in items if str(x).strip())):
        if text in existing:
            continue
        entry = {"finding_id": f"UNREVIEWED-{i + 1:03d}", "prev_id": None, "decision_id": "", "disposition": "unreviewed_scope", "state": "unreviewed_scope", "reason": text, "rule": "", "chapter": "", "quote": "", "source": "", "evidence": "", "source_verified": False, "current": None, "prev": None, "evidence_fact_unchanged": True}
        disp.setdefault("unreviewed_scope", []).append(entry)
        disp.setdefault("items", []).append(entry)
        disp.setdefault("details", []).append(entry)
    disp["counts"] = {s: len(disp.get(s) or []) for s in SIX_STATES}
    disp["summary"] = disp["counts"]
    disp["total"] = len(disp.get("items") or [])


def _chk(conn: Any, scope: Any, paths: Any, m: dict[str, Any], meta: dict[str, Any], result: dict[str, Any], raw_bytes: int):
    kind = str(m.get("kind") or "")
    _need(raw_bytes > int(meta["max_result_bytes"]), "结果字节数超过该分片上限", details={"max_result_bytes": meta["max_result_bytes"]})
    pkt = _read_pkt(paths, scope.lot_id, m["run"], meta["part"])
    _need(pkt.get("input_digest") != meta["input_digest"], "任务包 input_digest 与运行清单不一致")
    _need(bool(result.get("skipped") or result.get("unread")), f"{kind} 不允许 skipped/unread（未审范围请写入 unverified_scope）")
    raw_findings = result.get("findings")
    _need(not isinstance(raw_findings, list), "result.findings 必须为数组", field="findings")
    bid_text = "\n".join(str(s.get("text") or "") for s in pkt.get("sources") or [])
    pkt_reqs = [r for r in pkt.get("tender_basis") or [] if isinstance(r, dict) and any(_substantive(r.get(k)) for k in ("quote", "source_quote"))]
    pkt_docs = [d for d in pkt.get("tender_sources") or [] if isinstance(d, dict) and _substantive(d.get("text"))]
    has_tender = bool(pkt.get("has_tender_basis")) and bool(pkt_reqs or pkt_docs)
    tender_text = "\n".join([*[str(r.get("quote") or r.get("source_quote") or "") for r in pkt_reqs], *[str(d.get("text") or "") for d in pkt_docs]])
    findings, seen = [], set()
    for i, raw in enumerate(raw_findings):
        f = _normalize_finding(raw, bid_text, tender_text, has_tender, i)
        _need(f["finding_id"] in seen, f"findings[{i}] finding_id 重复", field="findings")
        seen.add(f["finding_id"])
        findings.append(f)
    targets = pkt.get("targets") or []
    checked_raw = result.get("checked_ids")
    _need(not isinstance(checked_raw, list), "result.checked_ids 必须为字符串数组", field="checked_ids")
    checked_ids = [str(x).strip() for x in checked_raw if isinstance(x, str) and str(x).strip()]
    _need(len(checked_ids) != len(checked_raw), "checked_ids 必须为字符串数组", field="checked_ids")
    alias = set()
    for t in targets:
        ch, loc = str(t.get("chapter") or ""), str(t.get("location") or "")
        alias.update([str(t.get("id") or ""), ch, loc, f"{ch}|{loc}"])
    alias.discard("")
    unknown = [c for c in checked_ids if c not in alias and c != "all"]
    _need(bool(unknown), "checked_ids 含越界或未知目标", code="REVIEW_CHECKED_ID_UNKNOWN", field="checked_ids", details={"unknown_ids": unknown[:20]})
    checked_set = set(checked_ids)
    unchecked = []
    for t in targets:
        ch, loc = str(t.get("chapter") or ""), str(t.get("location") or "")
        if "all" not in checked_set and not ({str(t.get("id") or ""), ch, loc, f"{ch}|{loc}"} & checked_set):
            unchecked.append(t)
    raw_unv = result.get("unverified_scope")
    if raw_unv is None:
        unv_host: list[str] = []
    elif isinstance(raw_unv, str):
        unv_host = [raw_unv]
    elif isinstance(raw_unv, list):
        unv_host = [str(x.get("label") or x.get("reason") or x.get("title") or json_dump(x)) if isinstance(x, dict) else str(x) for x in raw_unv if str(x).strip()]
    else:
        raise InvalidInputError("unverified_scope 必须为数组", field="unverified_scope")
    image_count = int((pkt.get("bid_meta") or {}).get("image_count") or 0)
    visual_keys = ("visual_verified", "verified", "images_checked", "checked", "images_total", "total", "status", "visual_status", "image_status", "unchecked_images", "images_unchecked", "unviewed_images", "unverified_images", "pending_images", "missing_images", "unchecked_count", "unverified_count", "unchecked", "unviewed")
    raw_visual = result.get("visual_coverage")
    if isinstance(raw_visual, dict):
        vraw: Any = dict(raw_visual)
        for key in visual_keys:
            if key in result and key not in vraw:
                vraw[key] = result[key]
    elif raw_visual is None:
        top_visual = {k: result[k] for k in visual_keys if k in result}
        vraw = top_visual or None
    else:
        vraw = raw_visual
    pkt_visual = pkt.get("visual_coverage") if isinstance(pkt.get("visual_coverage"), dict) else {}
    try:
        pkt_total = max(0, int(pkt_visual.get("images_total") or pkt_visual.get("declared_images_total") or 0))
    except (TypeError, ValueError):
        pkt_total = 0
    try:
        pkt_checked = max(0, int(pkt_visual.get("images_checked") or 0))
    except (TypeError, ValueError):
        pkt_checked = 0
    pkt_declared_unviewed = image_count == 0 and pkt_total > 0 and pkt_checked < pkt_total
    pkt_unverified = bool(pkt_visual.get("explicit_unverified") is True or pkt_declared_unviewed)
    if isinstance(vraw, dict):
        try:
            cur_total = max(0, int(vraw.get("images_total", vraw.get("total", 0)) or 0))
        except (TypeError, ValueError):
            cur_total = 0
        if pkt_total > cur_total:
            vraw["images_total"] = pkt_total
        if pkt_unverified:
            vraw["status"] = "unverified"
            vraw["visual_verified"] = False
    elif vraw is None and (pkt_total > 0 or pkt_unverified):
        vraw = {"images_total": pkt_total, "images_checked": 0}
        if pkt_unverified:
            vraw["status"] = "unverified"
            vraw["visual_verified"] = False
    elif isinstance(vraw, bool) and (pkt_total > 0 or pkt_unverified):
        vraw = {"images_total": pkt_total, "images_checked": 0, "visual_verified": vraw}
        if pkt_unverified:
            vraw["status"] = "unverified"
            vraw["visual_verified"] = False
    visual = _visual(vraw, image_count, {})
    visual_ok = bool(visual["visual_ok"])
    effective_total = int(visual["images_total"])
    image_audit = {"embedded_image_count": image_count, "images_total": effective_total, "effective_images_total": effective_total, "declared_images_total": int(visual.get("declared_images_total", 0)), "images_checked": visual["images_checked"], "status": visual["status"], "note": ("本地文档解析实际检测内嵌图片计数；存在声明图片未看齐或显式未验视觉，强制标未验" if not visual_ok else ("本地文档解析实际检测内嵌图片已看齐" if image_count > 0 else "本地文档解析未检测到内嵌图片"))}
    extra_meta = m.get("extra") if isinstance(m.get("extra"), dict) else {}
    snapshot = extra_meta.get("review_snapshot") if isinstance(extra_meta.get("review_snapshot"), dict) else {}
    snapshot_writer = snapshot.get("writer_session_ref") or snapshot.get("writer_session") or snapshot.get("writer_session_id") or snapshot.get("source_session_ref") or snapshot.get("source_session") or extra_meta.get("writer_session_ref")
    indep = _independence(result, snapshot_writer)
    sb = dict(pkt.get("scope_boundary") or {})
    sb["has_tender_basis"] = sb["tender_basis_available"] = has_tender
    if not has_tender and not any("缺少招标依据" in str(x) for x in sb.get("unreviewed_scope") or []):
        sb["unreviewed_scope"] = [*(sb.get("unreviewed_scope") or []), "缺少招标依据（无招标依据）：仅审稿件内部一致性，不得宣称符合招标要求"]
    unv: list[str] = []
    for x in [*(sb.get("unreviewed_scope") or []), *unv_host]:
        s = str(x).strip()
        if s and s not in unv:
            unv.append(s)
    if unchecked:
        ids = [str(t.get("id") or "") for t in unchecked]
        msg = f"未审范围：{len(ids)} 个声明范围内正文块未检查（{', '.join(ids[:20])}{'…' if len(ids) > 20 else ''}）"
        if msg not in unv:
            unv.append(msg)
    for ch in sb.get("excluded_chapters") or []:
        msg = f"未审范围：未包含章节 {ch}"
        if msg not in unv:
            unv.append(msg)
    for v in sb.get("excluded_vendors") or []:
        msg = f"未审范围：排除厂商 {v}"
        if msg not in unv:
            unv.append(msg)
    if not visual_ok and not any("视觉核验" in x for x in unv):
        unv.append(f"内嵌图片未完成视觉核验（未看图，已核 {visual['images_checked']}/{effective_total}）")
    if not has_tender and not any("缺少招标依据" in x for x in unv):
        unv.append("缺少招标依据（无招标依据）：仅审稿件内部一致性，不得宣称符合招标要求")
    if not indep["independence_verified"] and not any("待独立复核" in x for x in unv):
        unv.append("待独立复核：未验证独立子代理或干净会话，不得冒充独立盲审")
    scope_complete = not unchecked and not sb.get("excluded_vendors") and not sb.get("excluded_chapters") and not sb.get("only_disqualifiers")
    reasons: list[str] = []
    if not has_tender:
        reasons.append("缺少招标依据（无招标依据），不得宣称符合招标要求")
    if not indep["independence_verified"]:
        reasons.append("待独立复核，不得冒充独立盲审或宣称整本合格")
    if not visual_ok:
        reasons.append("未完成内嵌图片视觉核验，未看图不放行")
    if not scope_complete:
        reasons.append("仅完成部分范围审查，不得宣称整本合格")
    if unv:
        reasons.append("存在未审或待核范围，不得宣称整本合格")
    anomalies: list[dict[str, Any]] = []
    def add_anom(code: str, msg: str) -> None:
        anomalies.append({"code": code, "severity": "warning", "target_id": "review", "evidence": msg, "auto_fixable": False})
    if not indep["independence_verified"]:
        add_anom("PENDING_INDEPENDENT_REVIEW", str(indep["independence_note"]))
    if not visual_ok:
        add_anom("MISSING_VISUAL_CHECK", f"图片未核验 {visual['images_checked']}/{effective_total}")
    if not has_tender:
        add_anom("NO_TENDER_BASIS", "无招标依据，仅审内部一致性")
    if not scope_complete:
        add_anom("PARTIAL_REVIEW_SCOPE", "仅局部审查，不得宣称整本合格")
    extra: dict[str, Any] = {"findings": findings, "finding_count": len(findings), "checked_ids": checked_ids, "unchecked_ids": [str(t.get("id") or "") for t in unchecked], "unverified_scope": unv, "visual_coverage": visual, "visual_verified": visual_ok, "image_audit": image_audit, "independence": indep, "reviewer_session": indep["reviewer_session"], "writer_session": indep["writer_session"], "sessions_distinct": indep["sessions_distinct"], "review_mode": indep["review_mode"], "independent_review": indep["independent_review"], "independence_verified": indep["independence_verified"], "pending_independent_review": indep["pending_independent_review"], "has_tender_basis": has_tender, "tender_basis_available": has_tender, "scope_boundary": sb, "scope_complete": scope_complete, "partial_review": not scope_complete, "evidence_fact_unchanged": True}
    if kind == "review.recheck":
        prev = [dict(x) for x in pkt.get("prev_findings") or []]
        decisions = _parse_decisions(result.get("human_decisions") if result.get("human_decisions") is not None else (result.get("dispositions") if result.get("dispositions") is not None else result.get("decisions")))
        human_decisions = []
        for dec in decisions:
            fid = dec["finding_id"]
            idx = next((i for i, p in enumerate(prev) if fid and fid in {str(p.get("finding_id") or ""), str(p.get("id") or ""), str(p.get("decision_id") or ""), str(p.get("prev_id") or "")}), None)
            _need(idx is None, "人工处置引用了不存在的上轮缺陷", field="dispositions", details={"finding_id": fid})
            assert idx is not None
            item = prev[idx]
            item["disposition"] = item["state"] = item["human_disposition"] = dec["disposition"]
            item["decision_reason"] = dec["reason"]
            item["decision_id"] = str(item.get("decision_id") or item.get("finding_id") or item.get("id") or fid)
            human_decisions.append({"finding_id": str(item.get("finding_id") or item.get("id") or fid), "disposition": dec["disposition"], "reason": dec["reason"], "quote": str(item.get("quote") or item.get("evidence") or ""), "evidence": str(item.get("evidence") or item.get("quote") or ""), "source": str(item.get("source") or item.get("location") or ""), "evidence_fact_unchanged": True})
        currents = list(findings)
        local_blocks = [{"chapter": str(s.get("chapter") or "全文"), "headings": "", "location": str(s.get("location") or ""), "text": str(s.get("text") or ""), "comment_ids": [], "rev_count": 0, "hrefs": []} for s in pkt.get("sources") or []]
        for lf in _local_findings(local_blocks):
            try:
                nf = _normalize_finding({"rule": lf.get("rule"), "severity": lf.get("severity"), "bid_ref": lf.get("location"), "quotes": [lf.get("quote") or lf.get("evidence")], "issue": lf.get("title"), "fix": lf.get("fix"), "confidence": 1.0, "chapter": lf.get("chapter"), "finding_id": lf.get("finding_id"), "is_disqualifier": lf.get("is_disqualifier")}, bid_text, tender_text, has_tender, len(currents))
            except InvalidInputError:
                continue
            if not any(c["rule"] == nf["rule"] and _compact(c.get("quote")) == _compact(nf.get("quote")) for c in currents):
                if any(c["finding_id"] == nf["finding_id"] for c in currents):
                    nf["finding_id"] = nf["id"] = "F-" + digest([nf["finding_id"], str(len(currents))])[:12].upper()
                currents.append(nf)
        disp = _dispositions(currents, prev, sb.get("excluded_vendors") or [], sb.get("requested_chapters") or [], bool(sb.get("only_disqualifiers")), ["technical"])
        unrev_extra = [f"未审范围：排除厂商 {v}" for v in (sb.get("excluded_vendors") or [])] + [f"未审范围：未包含章节 {ch}" for ch in (sb.get("excluded_chapters") or [])] + [f"未审范围：{t.get('id')} {t.get('chapter')} {t.get('location')}" for t in unchecked[:50]]
        _augment_unreviewed(disp, unrev_extra)
        counts = {s: int(disp.get("counts", {}).get(s, 0)) for s in SIX_STATES}
        unresolved_total = sum(counts[s] for s in ("pending", "new", "unreviewed_scope", "accepted_risk", "handed_to_commercial"))
        if unresolved_total:
            reasons.append(f"复审仍有 {unresolved_total} 项未闭环（pending/new/unreviewed_scope/accepted_risk/handed_to_commercial），不得宣称整本合格")
            add_anom("RECHECK_OPEN_ITEMS", f"仍有 {unresolved_total} 项未闭环")
        extra.update({"dispositions": disp, "disposition_counts": counts, "disposition_summary": counts, "human_decisions": human_decisions, "human_decision_count": len(human_decisions), "current_finding_count": len(currents), "prev_finding_count": len(prev), "round": int(result.get("round") or 2), "max_rounds": int(pkt.get("max_rounds") or 2), "evidence_fact_unchanged": True})
    elif findings:
        reasons.append("存在未闭环缺陷发现，不得宣称整本合格")
        add_anom("REVIEW_FINDINGS_OPEN", f"检出 {len(findings)} 条缺陷待闭环")
    whole_ok = not reasons
    extra.update({"whole_book_pass_allowed": whole_ok, "compliance_claim_allowed": whole_ok, "claim_reasons": reasons, "quality_gate": "pass" if whole_ok else "warn", "anomalies": anomalies})
    return [{"unit_id": "review", "checked_count": len(checked_ids), "finding_count": len(findings)}], [], [], extra


def _publish(kind: str, paths: Any, conn: Any, scope: Any, actor: Any, m: dict[str, Any], recs: dict[str, dict[str, Any]], *, dry_run: bool, engine: str, operation_key: str, projects_root: Path) -> dict[str, Any]:
    dr = dict(recs[m["parts"][0]["part"]]["domain_result"])
    snap = (m.get("extra") or {}).get("review_snapshot") or {}
    for path_key, sha_key, msg in (("bid_path", "bid_sha256", "待审终稿已变化，请重新准备盲审任务包"), ("prev_path", "prev_sha256", "上轮缺陷清单已变化，请重新准备复审包"), ("tender_path", "tender_sha256", "招标依据已变化，请重新准备盲审任务包")):
        raw_path = snap.get(path_key)
        if raw_path:
            try:
                cur = _sha(Path(str(raw_path)).read_bytes())
            except OSError as exc:
                raise StaleRevisionError(f"{msg}（文件不可读）", details={"reason": "stale_review_input", "path_key": path_key}) from exc
            if cur != snap.get(sha_key):
                raise StaleRevisionError(msg, details={"reason": "stale_review_input", "path_key": path_key})
    row = conn.execute("SELECT baseline_revision FROM lot_workbench_state WHERE project_id=? AND lot_id=?", (scope.project_id, scope.lot_id)).fetchone()
    base = int(row[0]) if row is not None else 0
    if dry_run:
        return {"would_publish": True, "baseline_revision": base, "chapters": [], "review_kind": kind, "finding_count": dr.get("finding_count"), "whole_book_pass_allowed": dr.get("whole_book_pass_allowed"), "compliance_claim_allowed": dr.get("compliance_claim_allowed"), "disposition_counts": dr.get("disposition_counts")}
    report = {"review_kind": kind, "engine": engine, "generation_mode": "agent", "baseline_revision": base, "chapters": [], "llm_invocations_added": 0, **dr, "next_actions": [{"type": "read_back", "reason": "回读复审收据、未审范围与六态处置", "command": f"tw --root {projects_root} --json --engine agent work status -p {scope.project_id} -l {scope.lot_id} --run {m['run']}"}]}
    report["report_path"] = _dump(paths, scope.lot_id, ["agent_work", m["run"], "review_report.json"], report)
    return report


def _extra(conn: Any, scope: Any, m: dict[str, Any]) -> dict[str, Any]:
    saved = m.get("last_finish_receipt") or {}
    keys = ("review_kind", "findings", "finding_count", "checked_ids", "unchecked_ids", "unverified_scope", "visual_coverage", "visual_verified", "image_audit", "independence", "reviewer_session", "writer_session", "review_mode", "independent_review", "independence_verified", "pending_independent_review", "has_tender_basis", "tender_basis_available", "scope_boundary", "whole_book_pass_allowed", "compliance_claim_allowed", "claim_reasons", "dispositions", "disposition_counts", "disposition_summary", "human_decisions", "human_decision_count", "evidence_fact_unchanged", "report_path")
    return {k: saved[k] for k in keys if k in saved}


register_work_domain(WorkDomain("review.blind", "review.blind/1", dict, source_optional=True, prepare_hook=lambda *a: _prep("review.blind", *a), packet_hook=_pkt, check_part=_chk, publish_domain=lambda *a, **kw: _publish("review.blind", *a, **kw), read_extra=_extra))
register_work_domain(WorkDomain("review.recheck", "review.recheck/1", dict, source_optional=True, prepare_hook=lambda *a: _prep("review.recheck", *a), packet_hook=_pkt, check_part=_chk, publish_domain=lambda *a, **kw: _publish("review.recheck", *a, **kw), read_extra=_extra))
