"""Agent-engine domain handlers for `tender.extract` and `tender.addendum` (zero-API host extraction)."""
from __future__ import annotations

import io
import json
import re
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from xml.etree import ElementTree as ET

from core.errors import InvalidInputError, InvalidStateError
from core.grounding.anchor_verifier import compact
from core.services.context_assembly import load_registered_source_bytes
from core.services.parser import SourceParser
from core.services.workbench.agent_work import _CMD_RUN, _fin_next, _get_row, WorkDomain, register_work_domain
from core.services.workbench.common import LEVELS
from core.services.workbench.repository import WorkbenchRepository, digest, iso, json_dump, json_load, new_id
from core.storage.worldirs import read_work_nested_bytes

from .batching import _merge_and_reconstruct_requirements, _split_body_unit
from .chapter_map import _build_chapter_map, _hidden_commercial
from .cleaning import _clean_units, _filter_toc_and_composition_clusters
from .normalize import _normalize_ai_requirements, _rule_timeline, _timeline_payload
from .physical_units import _physical_line_units
from .schemas import MATERIAL_KIND_ENUM, OWNER_ALLOWED, _AIEnvelope, _AIRequirement, _AITimeline, _NUMBERING_RE, _TIMELINE_FIELDS, _canonical_owner, _is_strict_must_extract, _marker_level, _original_marker
from .service import TenderService
from .view_and_patch import _TenderViewPatchMixin
from .warnings_and_resume import _rollover_open_warnings

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_ADD_KIND = {"add": "add", "added": "add", "新增": "add", "增加": "add", "modify": "modify", "modified": "modify", "修改": "modify", "revoke": "revoke", "withdrawn": "revoke", "删除": "revoke", "撤销": "revoke", "clarify": "clarify", "clarified": "clarify", "澄清": "clarify", "conflict": "conflict", "冲突": "conflict"}
_CUR_SQL = "SELECT * FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1"

def _need(bad, msg: str, field: str | None = None, details: dict | None = None) -> None:
    if bad:
        raise InvalidInputError(msg, field=field, details=details)

def _svc(root: Path) -> TenderService:
    from core.services.core import CoreService
    return TenderService(CoreService(projects_root=root))

def _docx_pages(data: bytes, parser: SourceParser) -> dict[int, int]:
    out: dict[int, int] = {}
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            body = ET.fromstring(zf.read("word/document.xml")).find(f"{_W}body")
        blocks = list(parser._iter_docx_body_blocks(body)) if body is not None else []
    except Exception:
        return out
    page = 1
    for pos, (_kind, el, _sd) in enumerate(blocks, start=1):
        page += 1 if el.find(f"{_W}pPr/{_W}pageBreakBefore") is not None else 0
        out[pos] = page
        page += sum(1 for b in el.iter(f"{_W}br") if b.get(f"{_W}type") == "page") + sum(1 for _ in el.iter(f"{_W}lastRenderedPageBreak"))
    return out

def _is_scan(u) -> bool:
    meta = getattr(u, "meta", None) or {}
    raw = str(getattr(u, "raw_text", "") or "")
    txt = "\n".join(ln for ln in raw.splitlines() if not ln.strip().startswith("[EMBEDDED_IMAGE ")).strip()
    only_img = bool(meta.get("embedded_images")) and meta.get("block_type") != "table" and not txt
    return bool(meta.get("needs_ocr") or meta.get("block_type") == "scanned_page" or only_img or "[[SCANNED_PAGE]]" in raw)

def _parse_doc(fn: str, data: bytes, *, procurement: bool) -> dict:
    parser = SourceParser()
    _need(len(data) > parser.max_bytes, "输入文件超过解析大小上限", field="file")
    parsed = parser.parse(fn, data, isolate=False)
    nb = [i for i in parsed.issues if getattr(i, "blocking", False)]
    if nb:
        raise InvalidInputError(f"文档结构解析失败：{getattr(nb[0], 'detail', '')}", details={"parse_code": getattr(nb[0], "code", "")})
    pm = _docx_pages(data, parser) if Path(fn).suffix.lower() in {".docx", ".docm"} else {}
    scans, texts = [], []
    trace: list[dict[str, Any]] = []
    source_blocks: list[dict[str, Any]] = []
    for index, u in enumerate(parsed.units, start=1):
        ordinal = int(getattr(u, "ordinal", 0) or index)
        block_id = f"SB-{ordinal:04d}"
        raw = str(getattr(u, "raw_text", "") or "")
        u.meta["logical_page"] = pm.get(int((u.meta or {}).get("document_block_index") or 0))
        source_blocks.append({
            "source_block_id": block_id,
            "ordinal": ordinal,
            "kind": "scan" if _is_scan(u) else "text",
            "page_or_section": str(getattr(u, "page_or_section", "") or ""),
            "text_preview": raw[:240],
            "non_empty": bool(raw.strip()),
        })
        (scans if _is_scan(u) else texts).append(u)
    f1 = _filter_toc_and_composition_clusters(list(texts), trace=trace, stage="prefilter") if texts else []
    cleaned, stats = _clean_units(f1, trace=trace, preserve_obligations=True) if f1 else ([], {})
    cleaned = _filter_toc_and_composition_clusters(cleaned, trace=trace, stage="post_clean") if cleaned else []
    chs = _build_chapter_map(cleaned, procurement_word=procurement and Path(fn).suffix.lower() in {".docx", ".docm"}) if cleaned else []
    return {"parsed": parsed, "scans": scans, "cleaned": cleaned, "chapters": chs, "lp": {str(u.page_or_section): u.meta.get("logical_page") for u in parsed.units}, "source_blocks": source_blocks, "folding_trace": trace, "cleaning_stats": stats}

def _ch_rows(chs: list) -> list:
    return [{"chapter_id": c["chapter_id"], "parent_id": c.get("parent_id"), "path": c["path"], "ordinal_start": int(c["ordinal_start"]), "ordinal_end": max(int(c["ordinal_start"]), int(c["ordinal_end"])), "classification": c["classification"] if c["classification"] in {"technical_core", "commercial_core", "template_skip"} else "technical_core", "classification_source": c.get("classification_source") or "rule", "source_ranges_json": c.get("source_ranges_json") or [[c["ordinal_start"], c["ordinal_end"] + 1]], "template_anchors_json": c.get("template_anchors_json") or []} for c in chs]

def _source_ordinal_map(ex: dict) -> dict[int, str]:
    return {
        int(sb.get("ordinal") or 0): str(sb.get("source_block_id") or "")
        for sb in (ex.get("source_blocks") or [])
        if sb.get("source_block_id")
    }


def _slices(ex: dict) -> list:
    # 宿主派发路径保留全部非空源块（含模板章），不再按章名整章丢弃。
    units = list(ex["cleaned"])
    ord_to_bid = _source_ordinal_map(ex)
    out = []
    for u in _physical_line_units(units, max_chunk_chars=None):
        for s in _split_body_unit(u):
            p, pg = s.parent_unit or s, ex["lp"].get(str(s.page_or_section))
            spans = [dict(sp) for sp in (s.evidence_spans or []) if isinstance(sp, dict)]
            coords = {**(s.source_cell_coords or {}), "logical_page": pg}
            po = int((spans[0].get("parsed_ordinal") if spans else None) or getattr(p, "ordinal", 0) or 0)
            ords = {int(sp.get("parsed_ordinal") or 0) for sp in spans if sp.get("parsed_ordinal")}
            for seg in list(getattr(s, "source_segments", ()) or ()) + list(getattr(p, "source_segments", ()) or ()):
                if isinstance(seg, dict) and seg.get("parsed_ordinal"):
                    ords.add(int(seg["parsed_ordinal"]))
            if not ords:
                ords.add(int(getattr(p, "ordinal", 0) or po or 0))
            bids = sorted({ord_to_bid[o] for o in ords if o in ord_to_bid}) or [f"SB-{po:04d}"]
            key = [po, int(coords.get("row_index") or 0), int(coords.get("col") or 0), int(s.slice_start)]
            out.append({"id": "", "text": s.raw_text, "parent_text": str(p.raw_text or s.raw_text), "locator": str(s.page_or_section or ""), "page": pg, "chapter_id": s.chapter_id, "chapter_path": str(s.chapter_path or ""), "domain": s.requirement_domain, "phys": int(s.physical_index), "s0": int(s.slice_start), "s1": int(s.slice_end), "si": int(s.slice_index), "st": int(s.slice_total), "word": bool(s.is_word_structured), "rcell": bool(s.word_req_cell_mode), "must": bool(s.must_extract or _is_strict_must_extract(s.raw_text)), "coords": coords, "spans": spans, "source_block_ids": bids, "source_block_id": bids[0] if len(bids) == 1 else None, "key": key})
    return out


def _source_manifest(ex: dict, slices: list[dict], scan_entries: list[dict] | None = None) -> tuple[list[dict], list[dict]]:
    source_blocks = list(ex.get("source_blocks") or [])
    trace = list(ex.get("folding_trace") or [])
    dispatched: set[str] = set()
    for item in list(slices or []) + list(scan_entries or []):
        for bid in item.get("source_block_ids") or []:
            dispatched.add(str(bid))
    ord_to_bid = {int(sb.get("ordinal") or 0): str(sb.get("source_block_id") or "") for sb in source_blocks if sb.get("source_block_id")}
    trace_by_bid: dict[str, list[dict[str, Any]]] = {}
    for row in trace:
        bid = str(row.get("source_block_id") or "")
        if not bid:
            bid = ord_to_bid.get(int(row.get("ordinal") or 0), "")
        if bid:
            trace_by_bid.setdefault(bid, []).append(row)
    folded: list[dict[str, Any]] = []
    for sb in source_blocks:
        bid = str(sb.get("source_block_id") or "")
        if bid in dispatched:
            continue
        rows = trace_by_bid.get(bid, [])
        reason = str(rows[-1].get("reason") or "") if rows else ""
        code = str(rows[-1].get("code") or "") if rows else ""
        if not reason:
            reason = "空白源块，已折叠" if not sb.get("non_empty") else "章节标题或纯格式行未进入派发切片，已折叠"
            code = "empty" if not sb.get("non_empty") else "heading_or_format"
        folded.append({
            **sb,
            "status": "folded",
            "reason_code": code,
            "reason": reason,
            "stages": sorted({str(r.get("stage") or "") for r in rows if r.get("stage")}) or ["clean"],
            "checked_stages": ["prefilter", "clean", "post_clean"],
            "trace": rows,
        })
    return source_blocks, folded

def _dslice(d: dict) -> SimpleNamespace:
    par = SimpleNamespace(raw_text=d["parent_text"], evidence_spans=d["spans"], is_word_structured=d["word"], word_req_cell_mode=d["rcell"], product_candidates=[], source_segments=[], source_block_ids=list(d.get("source_block_ids") or []))
    return SimpleNamespace(raw_text=d["text"], chapter_id=d["chapter_id"], chapter_path=d["chapter_path"], requirement_domain=d["domain"], section_path=d["chapter_path"], page_or_section=d["locator"], page=d["page"], evidence_spans=d["spans"], source_cell_coords=d["coords"], source_segments=[], is_word_structured=d["word"], word_req_cell_mode=d["rcell"], is_companion_only=False, physical_index=d["phys"], slice_start=d["s0"], slice_end=d["s1"], slice_index=d["si"], slice_total=d["st"], ordinal=d["si"], parent_unit=par, product_candidates=[], source_block_ids=list(d.get("source_block_ids") or []))

def _pack(entries: list, parts_count, units_per_part) -> list:
    if not entries:
        return []
    n = len(entries)
    if parts_count is not None:
        k = min(max(1, int(parts_count)), n)
        groups = [entries[i * n // k:(i + 1) * n // k] for i in range(k)]
    else:
        step, groups, cur = max(1, min(500, int(units_per_part or 35))), [], []
        for e in entries:
            if cur and (len(cur) >= step or sum(len(x.get("text") or "") for x in cur) + len(e.get("text") or "") > 11000):
                groups.append(cur)
                cur = []
            cur.append(e)
        if cur:
            groups.append(cur)
    for g in groups:
        for i, e in enumerate(g, start=1):
            e["id"] = f"U{i:03d}"
    return groups

def _pkt(core: dict, tpl: dict, ins: str) -> dict:
    in_d = "sha256:" + digest(core)
    return {**core, "input_digest": in_d, "result_template": {**tpl, "input_digest": in_d}, "instructions_zh": ins}

def _base(domain: WorkDomain, run_id: str, scope, part_id: str, base_rev: int, ref: dict) -> dict:
    return {"schema": "tw.work/1", "kind": domain.kind, "run": run_id, "part": part_id, "epoch": 1, "scope": {"org": "default", "project": scope.project_id, "lot": scope.lot_id}, "revisions": {"baseline": base_rev, "source_version": int(ref["version"])}, "source_ref": {k: ref[k] for k in ("source_doc_id", "version", "sha256", "origin_label")}, "context_only": [], "limits": {"max_result_bytes": 1048576, "max_items": 2000}, "output_schema": domain.output_schema}

def _read_pkt(paths, lot: str, run: str, part: str) -> dict:
    raw = read_work_nested_bytes(paths, lot, ["agent_work", run, "packets", f"{part}.json"])
    if raw is None:
        raise InvalidStateError("任务包文件缺失，无法校验", details={"part": part})
    return json.loads(raw.decode("utf-8"))

def _open_unread(conn, scope):
    return conn.execute(
        "SELECT warning_id,unit_ref,page_or_section FROM tender_extraction_warnings "
        "WHERE project_id=? AND lot_id=? AND state='open' AND ("
        "(warning_kind='scanned_page_unocr' AND reason_code='UNREAD_PAGE_NO_VISION') OR "
        "reason_code='UNREAD_SPREADSHEET_ATTACHMENT'"
        ") ORDER BY created_at, warning_id",
        (scope.project_id, scope.lot_id),
    ).fetchall()

def _extract_prepare(fn, data, parts_count, units_per_part, conn, scope, kw):
    sup_for = str(kw.get("supplement_run") or "")
    if sup_for:
        row = _get_row(conn, scope, _CMD_RUN, sup_for)
        om = json_load(row["receipt_json"], {}) if row is not None else {}
        _need(om.get("kind") != "tender.extract" or om.get("state") != "published", "--supplement-run 必须是本标包已发布 (published) 的 tender.extract 运行", field="supplement_run")
        prior = [{"unit_id": str(r["unit_ref"]), "warning_id": str(r["warning_id"]), "page_or_section": r["page_or_section"]} for r in _open_unread(conn, scope)]
        _need(not prior, "当前没有未恢复的 unread 缺口，无需补读")
        ex = _parse_doc(fn, data, procurement=False)
        sl = _slices(ex)
        blocks, folded = _source_manifest(ex, sl, [])
        chunks = _pack(sl, parts_count, units_per_part)
        _need(not chunks, "补读可读副本未解析出有效文字切片", field="file")
        return chunks, {
            "run_extra": {"supplement_for": sup_for, "prior_unread": prior, "chapters": _ch_rows(ex["chapters"]), "source_blocks": blocks, "folded_blocks": folded, "source_block_ids": [b["source_block_id"] for b in blocks]},
            "source_kind": "reference",
            "plan_extra": {"mode": "supplement", "prior_unread_count": len(prior), "source_block_ids": [b["source_block_id"] for b in blocks], "folded_blocks": folded, "source_block_count": len(blocks), "folded_block_count": len(folded)},
        }
    merge_mode = str(kw.get("merge_mode") or "replace").strip().lower()
    _need(merge_mode not in {"replace", "merge"}, "--merge-mode 仅支持 replace / merge", field="merge_mode")
    if Path(fn).suffix.lower() == ".xlsx":
        block_id = "SB-0001"
        entry = {
            "id": "", "text": "", "parent_text": "", "locator": f"表格附件:{fn}", "page": None,
            "chapter_path": "", "unread": True, "must": False,
            "pg_label": f"表格附件：{fn}", "kind": "spreadsheet_attachment", "attachment_kind": "spreadsheet",
            "source_block_ids": [block_id], "source_block_id": block_id,
        }
        blocks = [{"source_block_id": block_id, "ordinal": 1, "kind": "spreadsheet_attachment", "page_or_section": f"表格附件:{fn}", "text_preview": str(fn), "non_empty": True}]
        chunks = _pack([entry], parts_count, units_per_part)
        return chunks, {
            "run_extra": {"chapters": [], "merge_mode": merge_mode, "spreadsheet_attachment": True, "source_blocks": blocks, "folded_blocks": [], "source_block_ids": [block_id]},
            "source_kind": "procurement",
            "plan_extra": {
                "mode": "extract", "merge_mode": merge_mode, "unread_planned": 1,
                "chapter_count": 0, "spreadsheet_unread_planned": 1,
                "source_block_ids": [block_id], "folded_blocks": [], "source_block_count": 1, "folded_block_count": 0,
            },
        }
    ex = _parse_doc(fn, data, procurement=True)
    scan_bid_by_ord = {int(sb.get("ordinal") or 0): str(sb.get("source_block_id") or "") for sb in ex["source_blocks"]}

    def scan_e(su):
        pg = (su.meta or {}).get("logical_page")
        ordinal = int(getattr(su, "ordinal", 0) or 0)
        bid = str(scan_bid_by_ord.get(ordinal) or f"SB-{ordinal:04d}")
        return {"id": "", "text": "", "parent_text": "", "locator": str(su.page_or_section or ""), "page": pg, "chapter_path": str((su.meta or {}).get("section_path") or ""), "unread": True, "must": False, "pg_label": f"第{pg}页" if pg else str(su.page_or_section or ""), "source_block_ids": [bid], "source_block_id": bid}
    sl = _slices(ex)
    scan_entries = [scan_e(u) for u in ex["scans"]]
    blocks, folded = _source_manifest(ex, sl, scan_entries)
    tagged = [(s["key"], s) for s in sl] + [([int(u.ordinal), -1, -1, 0], e) for u, e in zip(ex["scans"], scan_entries, strict=True)]
    merged = [e for _, e in sorted(tagged, key=lambda x: x[0])]
    chunks = _pack(merged, parts_count, units_per_part)
    _need(not chunks, "招标文件未解析出可切分的正文或扫描页", field="file")
    return chunks, {
        "run_extra": {"chapters": _ch_rows(ex["chapters"]), "merge_mode": merge_mode, "source_blocks": blocks, "folded_blocks": folded, "source_block_ids": [b["source_block_id"] for b in blocks]},
        "source_kind": "procurement",
        "plan_extra": {"mode": "extract", "merge_mode": merge_mode, "unread_planned": len(ex["scans"]), "chapter_count": len(ex["chapters"]), "source_block_ids": [b["source_block_id"] for b in blocks], "folded_blocks": folded, "source_block_count": len(blocks), "folded_block_count": len(folded)},
    }

def _extract_packet(domain, run_id, scope, part_id, base_rev, ref, chunk, info):
    is_sup = bool((info.get("run_extra") or {}).get("supplement_for"))
    srcs = [{k: v for k, v in u.items() if k != "key"} for u in chunk]
    targets = [{"id": s["id"], "locator": s["locator"], "page": s.get("page"), "kind": str(s.get("kind") or ("scan_page" if s.get("unread") else "text_slice")), "must_extract": bool(s.get("must")), "unread_expected": bool(s.get("unread")), "source_block_ids": list(s.get("source_block_ids") or [])} for s in srcs]
    run_extra = info.get("run_extra") or {}
    core = {**_base(domain, run_id, scope, part_id, base_rev, ref), "targets": targets, "sources": srcs, "source_block_ids": list(run_extra.get("source_block_ids") or []), "folded_blocks": list(run_extra.get("folded_blocks") or [])}
    core["prior_unread" if is_sup else "unread_candidates"] = info["run_extra"]["prior_unread"] if is_sup else [t["id"] for t in targets if t["unread_expected"]]
    tpl = {"schema": "tw.result/1", "kind": domain.kind, "run": run_id, "part": part_id, "epoch": 1, "requirements": [{"local_id": f"{part_id}-1", "unit_ids": [srcs[0]["id"]] if srcs else [], "quote": "", "domain": "technical", "importance_level": "normal", "owner": "bidder", "material_kind": None, "product_group": None}], "skipped": [], "unread": [], "timeline": []}
    ins = ("契约：每个 targets.id 都须覆盖。requirements: [{local_id,unit_ids,quote,domain,importance_level,owner,material_kind,product_group}]，unit_ids 仅限本包 sources.id（可多个），quote 须为源块逐字原文或子串（留空则系统回填源切片原文）；"
           "importance_level 取 star_disqualify/triangle_key/scoring/normal（含★或否决措辞必须 star_disqualify，含▲/# 为 triangle_key），domain 取 technical/commercial，owner 取 vendor/bidder/business/commercial_team/shared（business/商务 等别名自动规范为 commercial_team）。未进 requirements 的 unit_id 放 skipped({unit_id,reason})，不得与 requirements 重叠；"
           "must_extract=true 的★/否决/▲/必抽源块禁止放入 skipped 或 unread；unread_expected=true 的扫描单元放 unread(unit_id 数组)。timeline: [{field,value,source,quote}]（field 为 clarification_deadline/bid_deadline/submission_mode/presentation_required/bid_validity_days，quote 须原文句）。禁止填 req_id。漏片/错引/伪造引文/自造正式ID均拒收。派发已保留全部非空源块（含模板章）及原始 source_block_ids，请按章节用途逐块提取或写明跳过理由；同一源块可拆多条，多条可跨源块引用。")
    if is_sup:
        ins += "补读恢复：requirements 用本包文本切片提取遗漏条款；unread 数组填【补读后仍未读到】的原缺口 id（取自 prior_unread[].unit_id），已恢复的缺口不要放进 unread。"
    return _pkt(core, tpl, ins)

def _sk_un(result: dict, allowed: set, un_allowed: set | None = None):
    sk_raw, un_raw = result.get("skipped") or [], result.get("unread") or []
    _need(not isinstance(sk_raw, list) or not isinstance(un_raw, list), "skipped 与 unread 必须为数组")
    n_sk = [{"unit_id": s["unit_id"], "reason": s["reason"].strip()[:300]} for s in sk_raw if isinstance(s, dict) and isinstance(s.get("unit_id"), str) and isinstance(s.get("reason"), str) and len(s["reason"].strip()) >= 2]
    _need(len(n_sk) != len(sk_raw), "skipped 元素须为 {unit_id, reason} 且 reason ≥2 字符")
    n_un = [(u if isinstance(u, str) else (u.get("unit_id") if isinstance(u, dict) else None)) for u in un_raw]
    sk_s, un_s, ua = {s["unit_id"] for s in n_sk}, set(n_un), allowed if un_allowed is None else un_allowed
    bad_cond = None in n_un or len(n_un) != len(un_s) or len(n_sk) != len(sk_s) or bool(sk_s & un_s) or not sk_s <= allowed or not un_s <= ua
    _need(bad_cond, "skipped/unread 存在重复、格式错误、重叠或越界 unit_id", details={"bad": sorted(str(x) for x in ((sk_s - allowed) | (un_s - ua)))[:20]})
    return n_sk, n_un

def _check_tl(paths, lot: str, m: dict, raw_tl, pkt: dict) -> list:
    if raw_tl is None:
        return []
    _need(not isinstance(raw_tl, list), "timeline 必须为数组")
    all_src = [s for p in m["parts"] for s in (_read_pkt(paths, lot, m["run"], p["part"]).get("sources") or [])]
    hay_all = compact("\n".join(str(s.get("parent_text") or s.get("text") or "") for s in all_src))
    smap = {s["id"]: s for s in pkt.get("sources") or []}
    out = []
    for t in raw_tl:
        quote = str(t.get("quote") or "").strip() if isinstance(t, dict) else ""
        _need(not isinstance(t, dict) or t.get("field") not in _TIMELINE_FIELDS or not quote or compact(quote) not in hay_all, "timeline 字段非法或 quote 未在源文档原文中找到（拒绝伪造出处）", field="timeline")
        src = t.get("source", "")
        _need(isinstance(src, str) and src in smap and compact(quote) not in compact(str(smap[src].get("parent_text") or smap[src].get("text") or "")), "timeline.quote 不在 source 指定的 unit_id 源块中")
        out.append({"field": t["field"], "value": t.get("value"), "source": str(src)[:120], "quote": quote})
    return out

def _extract_check(conn, scope, paths, m, meta, result, raw_bytes):
    _need(raw_bytes > int(meta["max_result_bytes"]), "结果字节数超过该分片上限")
    pkt = _read_pkt(paths, scope.lot_id, m["run"], meta["part"])
    src_map, expected = {s["id"]: s for s in pkt["sources"]}, set(meta["unit_ids"])
    is_sup = bool((m.get("extra") or {}).get("supplement_for"))
    prior_ids = {g["unit_id"] for g in ((m.get("extra") or {}).get("prior_unread") or [])}
    n_sk, n_un = _sk_un(result, expected, prior_ids if is_sup else expected)
    _need(not is_sup and set(n_un) - {s["id"] for s in pkt["sources"] if s.get("unread")}, "非扫描文字源块不得标记为 unread（仅无文字层扫描页可列 unread）")
    reqs = result.get("requirements") if result.get("requirements") is not None else result.get("items")
    _need(not isinstance(reqs, list), "result.requirements 必须为数组")
    ai_in, used = [], set()
    host_domain_flags: dict[tuple[tuple[str, ...], str], bool] = {}
    for item_index, r in enumerate(reqs, start=1):
        _need(not isinstance(r, dict), "requirements 每项须为对象")
        item_ref = str(r.get("local_id") or r.get("title") or (r.get("quote") or "")[:40] or f"#{item_index}")
        _need(r.get("req_id"), "禁止宿主自造正式条款 ID（req_id），正式 ID 由系统生成", field="req_id", details={"index": item_index, "item": item_ref, "field": "req_id"})
        uids = r.get("unit_ids")
        _need(not isinstance(uids, list) or not uids or any(not isinstance(u, str) or u not in expected for u in uids), "requirements.unit_ids 为空或引用了本片未派发的 unit_id（错片/跨包拒收）", field="unit_ids", details={"index": item_index, "item": item_ref, "field": "unit_ids", "unit_ids": uids})
        _need(any(src_map[u].get("unread") for u in uids), "扫描未读单元无文字层，不能作为已读 requirement，请放 unread 或补可读副本")
        lvl, dom_v, owner_raw, mk, pg = str(r.get("importance_level") or "normal"), r.get("domain", r.get("requirement_domain")), r.get("owner") or "bidder", r.get("material_kind"), r.get("product_group")
        owner = _canonical_owner(owner_raw)
        _need(owner is None, f"第 {item_index} 条 requirements 字段 owner 取值不合法：{owner_raw!r}（允许：{'/'.join(OWNER_ALLOWED)}，business/商务 自动映射 commercial_team）", field="owner", details={"index": item_index, "item": item_ref, "field": "owner", "value": owner_raw, "allowed": list(OWNER_ALLOWED)})
        for field_name, val, ok in (("importance_level", lvl, set(LEVELS)), ("material_kind", mk, set(MATERIAL_KIND_ENUM) | {None}), ("domain", dom_v, {"technical", "commercial", None})):
            _need(val not in ok, f"第 {item_index} 条 requirements 字段 {field_name} 取值不合法：{val!r}", field=field_name, details={"index": item_index, "item": item_ref, "field": field_name, "value": val})
        _need(pg is not None and (not isinstance(pg, str) or len(pg) > 120), "product_group 须为不超过 120 字符的字符串或 null")
        hay = compact("\n".join(dict.fromkeys(str(src_map[u]["parent_text"]) for u in uids)))
        quote = str(r.get("quote") or "").strip() or str(src_map[uids[0]]["text"]).strip()
        _need(not compact(quote) or compact(quote) not in hay, "requirement.quote 未在所引 unit_ids 源块原文中找到", field="quote", details={"unit_ids": uids})
        explicit_domain = dom_v if dom_v in {"technical", "commercial"} else None
        host_domain_flags[(tuple(dict.fromkeys(uids)), compact(quote))] = explicit_domain is not None
        ai_in.append(_AIRequirement(source_quote=quote, unit_ids=list(dict.fromkeys(uids)), importance_level=_marker_level(quote) or lvl, owner=owner, material_kind=mk, product_group=pg, requirement_domain=explicit_domain, original_marker=_original_marker(quote), title=str(r.get("title") or "")[:28]))
        used.update(uids)
    sk_s, un_s = {s["unit_id"] for s in n_sk}, set(n_un)
    _need((used & (sk_s | un_s)) or (expected - (used | sk_s | un_s)), "提交存在漏片 target 或同一 target 既提取又跳过/未读", details={"missing_unit_ids": sorted(expected - (used | sk_s | un_s))[:20], "overlap_unit_ids": sorted(used & (sk_s | un_s))[:20]})
    must_ids = {t["id"] for t in pkt["targets"] if t.get("must_extract")}
    _need(must_ids & (sk_s | un_s), "must_extract=true 的★/否决/▲/必抽源块不得以 skipped 或 unread 跳过", field="skipped", details={"must_unit_ids": sorted(must_ids & (sk_s | un_s))[:20]})
    tl = _check_tl(paths, scope.lot_id, m, result.get("timeline"), pkt)
    sl_srcs = [s for s in pkt["sources"] if not s.get("unread")]
    part_slices = [_dslice(s) for s in sl_srcs]
    sent = {s["id"]: sl for s, sl in zip(sl_srcs, part_slices, strict=True)}
    hydrated = TenderService._validate_and_hydrate_batch_result(object.__new__(TenderService), _AIEnvelope(requirements=ai_in), kind="procurement", is_pdf_doc=False, parsed=SimpleNamespace(units=[]), units_in_batch=part_slices, sent_units=sent)
    adj = [it.model_copy(update={"source_unit_text": it.source_quote, "source_cell_coords": {**((sent[it.unit_ids[0]].source_cell_coords or {}) if it.unit_ids and it.unit_ids[0] in sent else {}), **(it.source_cell_coords or {}), "logical_page": src_map.get((it.unit_ids or [""])[0], {}).get("page")}}) for it in hydrated.requirements]
    uid_blocks = {s["id"]: list(s.get("source_block_ids") or ([s["source_block_id"]] if s.get("source_block_id") else [])) for s in pkt["sources"]}
    normalized = _normalize_ai_requirements(adj, part_slices, host_agent=True)
    traced: list[_AIRequirement] = []
    clause_map: list[dict[str, Any]] = []
    for index, item in enumerate(normalized, start=1):
        bids = sorted({bid for uid in item.unit_ids for bid in uid_blocks.get(uid, [])})
        if not bids:
            q = compact(item.source_quote or "")
            bids = sorted({
                bid
                for s in pkt["sources"]
                for bid in uid_blocks.get(s["id"], [])
                if q and q in compact(str(s.get("parent_text") or s.get("text") or ""))
            })
        explicit_domain = bool(host_domain_flags.get((tuple(item.unit_ids), compact(item.source_quote or "")), False))
        segs = [seg for seg in (item.source_segments or []) if not (isinstance(seg, dict) and seg.get("host_trace"))]
        segs.append({
            "synthetic": True, "source": "host_agent_trace", "host_trace": True,
            "source_block_ids": bids, "unit_ids": list(item.unit_ids),
            "host_domain_provided": explicit_domain,
        })
        traced.append(item.model_copy(update={"source_segments": segs}))
        clause_map.append({
            "index": index,
            "unit_ids": list(item.unit_ids),
            "source_block_ids": bids,
            "quote": item.source_quote,
            "title": item.title,
            "requirement_domain": item.requirement_domain,
            "owner": item.owner,
            "importance_level": item.importance_level,
            "host_domain_provided": explicit_domain,
        })
    disposition = {
        "extracted": [{"unit_ids": row["unit_ids"], "source_block_ids": row["source_block_ids"]} for row in clause_map],
        "skipped": [{"unit_id": s["unit_id"], "source_block_ids": uid_blocks.get(s["unit_id"], []), "reason": s["reason"]} for s in n_sk],
        "unread": [{"unit_id": uid, "source_block_ids": uid_blocks.get(uid, [])} for uid in n_un],
    }
    return [x.model_dump() for x in traced], n_sk, n_un, {
        "timeline": tl,
        "source_clause_map": clause_map,
        "original_clause_mapping": clause_map,
        "source_block_disposition": disposition,
    }

def _merge_tl(parsed_units, tl_items: list, sref: dict, rule_wins: bool = True) -> dict:
    vals = {t["field"]: t.get("value") for t in reversed(tl_items) if t.get("value") is not None}
    quotes = [{"field": t["field"], "quote": t["quote"]} for t in tl_items]
    payload = _timeline_payload(_AITimeline(**vals, source_quotes=quotes), sref)
    rule = _rule_timeline("\n".join(str(getattr(u, "raw_text", "") or "") for u in parsed_units), sref)
    conflicts = list(payload.get("conflicts") or [])
    for f in _TIMELINE_FIELDS:
        if rule.get(f) is None or (not rule_wins and payload.get(f) is not None):
            continue
        if rule_wins and payload.get(f) is not None and f in {"bid_deadline", "clarification_deadline"} and str(payload[f])[:10] != str(rule[f])[:10]:
            rq = next((q["quote"] for q in (rule.get("source_quotes") or []) if q.get("field") == f), "")
            oq = next((q["quote"] for q in quotes if q["field"] == f), "")
            if oq and rq:
                conflicts.append({"field": f, "status": "open", "quotes": [{"field": f, "source_ref": sref, "quote": q} for q in (oq, rq)]})
        payload[f] = rule[f]
    all_q = list(payload.get("source_quotes") or []) + list(rule.get("source_quotes") or [])
    payload["source_quotes"] = [q for i, q in enumerate(all_q) if q.get("quote") and (q.get("field"), q.get("quote")) not in {(x.get("field"), x.get("quote")) for x in all_q[:i]}]
    payload["conflicts"] = conflicts
    return payload

def _tl_view(conn, scope, nb: int) -> dict:
    return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in _TenderViewPatchMixin._timeline(conn, scope, nb).items()}

def _write_units(conn, scope, doc_id: str, units) -> None:
    conn.execute("DELETE FROM source_units WHERE project_id=? AND lot_id=? AND source_doc_id=?", (scope.project_id, scope.lot_id, doc_id))
    for i, u in enumerate(units, start=1):
        conn.execute("INSERT INTO source_units(project_id,lot_id,source_doc_id,page_or_section,ordinal,raw_text,search_text) VALUES(?,?,?,?,?,?,?)", (scope.project_id, scope.lot_id, doc_id, str(u.page_or_section or "") or f"单元{i}", i, str(u.raw_text or ""), str(u.raw_text or "")))

def _write_chapters(conn, scope, ref: dict, chs: list) -> None:
    for c in chs:
        conn.execute("INSERT INTO tender_chapter_map(project_id,lot_id,source_doc_id,source_version,chapter_id,parent_id,path,ordinal_start,ordinal_end,classification,classification_source,source_ranges_json,template_anchors_json,revision) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,1) ON CONFLICT(project_id,lot_id,source_doc_id,source_version,chapter_id) DO UPDATE SET path=excluded.path, classification=excluded.classification", (scope.project_id, scope.lot_id, ref["source_doc_id"], int(ref["version"]), c["chapter_id"], c.get("parent_id"), c["path"], int(c["ordinal_start"]), max(int(c["ordinal_start"]), int(c["ordinal_end"])), c["classification"], c.get("classification_source") or "rule", json_dump(c.get("source_ranges_json") or []), json_dump(c.get("template_anchors_json") or [])))

def _backfill_coords(prepared: list, merged: list) -> None:
    for it in prepared:
        q = compact(it["source_quote_text"])
        m0 = next((x for x in merged if compact(x.source_quote or "") == q), None) or next((x for x in merged if q and (q in compact(x.source_quote or "") or compact(x.source_quote or "") in q)), None)
        if m0 is not None:
            it["body"]["source_cell_coords"] = dict(m0.source_cell_coords or {})
            if (m0.source_cell_coords or {}).get("logical_page"):
                it["anchor_locator"]["page"] = m0.source_cell_coords["logical_page"]

def _merge_result_payload(summary: dict[str, Any], total: int) -> dict[str, Any]:
    added = list(summary.get("added_req_ids") or [])
    kept = list(summary.get("kept_req_ids") or [])
    removed = list(summary.get("removed_req_ids") or [])
    updated = list(summary.get("updated_req_ids") or [])
    return {
        "merge_mode": str(summary.get("merge_mode") or "replace"),
        "added": added,
        "kept": kept,
        "removed": removed,
        "added_requirements": added,
        "kept_requirements": kept,
        "removed_requirements": removed,
        "disappeared_requirements": removed,
        "updated_req_ids": updated,
        "merge_diff": {"added": added, "kept": kept, "removed": removed, "updated": updated},
        "requirement_count": int(total),
    }


def _trace_segment_blocks(item: Any) -> list[str]:
    for seg in (getattr(item, "source_segments", None) or []):
        if isinstance(seg, dict) and seg.get("host_trace"):
            return [str(x) for x in (seg.get("source_block_ids") or []) if x]
    return []


def _duplicate_clusters(prepared: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_quote: dict[str, list[dict[str, Any]]] = {}
    for it in prepared:
        q = compact(str(it.get("source_quote_text") or ""))
        if q:
            by_quote.setdefault(q, []).append(it)
    clusters: list[dict[str, Any]] = []
    for items in by_quote.values():
        bids = sorted({str(bid) for it in items for bid in (it.get("source_block_ids") or [])})
        chapters = sorted({str(it.get("chapter_path") or "") for it in items if it.get("chapter_path") is not None})
        if len(items) > 1 and (len(bids) > 1 or len(chapters) > 1):
            clusters.append({
                "code": "CROSS_SOURCE_DUPLICATE_CLUSTER",
                "severity": "warning",
                "quote": str(items[0].get("source_quote_text") or "")[:200],
                "source_block_ids": bids,
                "chapter_paths": chapters,
                "count": len(items),
                "user_message": "同一句话出现在多个章节或来源块中，系统已分别保留、没有合并或删除；请分别核对每处是否都属于有效要求。",
            })
    return clusters


def _source_coverage(
    m: dict[str, Any], recs: dict[str, dict[str, Any]], prepared: list[dict[str, Any]],
    packets: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, list[str]]]:
    extra = m.get("extra") or {}
    source_blocks = [row for row in (extra.get("source_blocks") or []) if isinstance(row, dict)]
    folded_blocks = [row for row in (extra.get("folded_blocks") or []) if isinstance(row, dict)]
    unit_blocks: dict[tuple[str, str], list[str]] = {}
    block_meta: dict[str, dict[str, Any]] = {}
    for p in m["parts"]:
        part = str(p.get("part") or "")
        pkt = packets.get(part) or {}
        must_targets = {str(t.get("id")): bool(t.get("must_extract")) for t in (pkt.get("targets") or []) if isinstance(t, dict)}
        for s in (pkt.get("sources") or []):
            if not isinstance(s, dict):
                continue
            uid = str(s.get("id") or "")
            bids = [str(x) for x in (s.get("source_block_ids") or ([s.get("source_block_id")] if s.get("source_block_id") else [])) if x]
            if not bids:
                bids = [f"SB-{int(s.get('phys') or 0) + 1:04d}"]
            unit_blocks[(part, uid)] = bids
            text = str(s.get("parent_text") or s.get("text") or "")
            for bid in bids:
                meta = block_meta.setdefault(bid, {
                    "source_block_ids": [bid], "unit_refs": [], "text_nonempty": False,
                    "text_preview": text[:120], "must_extract": False,
                    "chapter_path": str(s.get("chapter_path") or ""),
                    "page_or_section": str(s.get("locator") or ""),
                })
                meta["unit_refs"].append(f"{part}:{uid}")
                if text.strip():
                    meta["text_nonempty"] = True
                    if not meta.get("text_preview"):
                        meta["text_preview"] = text[:120]
                if must_targets.get(uid) or s.get("must"):
                    meta["must_extract"] = True
    extracted: dict[str, list[dict[str, Any]]] = {}
    sources_flat = [
        s for pkt in packets.values() for s in (pkt.get("sources") or []) if isinstance(s, dict)
    ]
    for it in prepared:
        bids = [str(x) for x in (it.get("source_block_ids") or []) if x]
        if not bids:
            q = compact(str(it.get("source_quote_text") or ""))
            if q:
                bids = sorted({
                    str(bid)
                    for s in sources_flat
                    for bid in (s.get("source_block_ids") or [])
                    if q and (q in compact(str(s.get("parent_text") or s.get("text") or "")) or compact(str(s.get("parent_text") or s.get("text") or "")) in q)
                })
        for bid in bids:
            if bid in block_meta:
                extracted.setdefault(bid, []).append({
                    "req_id": it.get("req_id"),
                    "quote": str(it.get("source_quote_text") or "")[:200],
                    "chapter_path": it.get("chapter_path"),
                    "requirement_domain": it.get("requirement_domain"),
                })
    skipped: dict[str, str] = {}
    unread: dict[str, str] = {}
    for p in m["parts"]:
        part = str(p.get("part") or "")
        r = recs.get(part) or {}
        for sk in (r.get("skipped") or []):
            if not isinstance(sk, dict):
                continue
            for bid in unit_blocks.get((part, str(sk.get("unit_id") or "")), []):
                skipped.setdefault(bid, str(sk.get("reason") or "宿主明示跳过"))
        for uid in (r.get("unread") or []):
            for bid in unit_blocks.get((part, str(uid)), []):
                unread.setdefault(bid, "宿主明示未读")
    dispatched = set(block_meta)
    extracted_ids, skipped_ids, unread_ids = set(extracted), set(skipped), set(unread)
    # A source block may hold several independently dispatched units (e.g. table rows):
    # conflict is only when the SAME unit is claimed both extracted and skipped/unread.
    extracted_units: set[tuple[str, str]] = set()
    skipped_units: set[tuple[str, str]] = set()
    unread_units: set[tuple[str, str]] = set()
    for p in m["parts"]:
        part = str(p.get("part") or "")
        r = recs.get(part) or {}
        for it in (r.get("items") or []):
            if isinstance(it, dict):
                for uid in (it.get("unit_ids") or []):
                    extracted_units.add((part, str(uid)))
        for sk in (r.get("skipped") or []):
            if isinstance(sk, dict):
                skipped_units.add((part, str(sk.get("unit_id") or "")))
        for uid in (r.get("unread") or []):
            unread_units.add((part, str(uid)))
    overlap_pairs = (extracted_units & (skipped_units | unread_units)) | (skipped_units & unread_units)
    overlap = sorted({bid for part, uid in overlap_pairs for bid in unit_blocks.get((part, uid), [])})
    uncovered = sorted(dispatched - (extracted_ids | skipped_ids | unread_ids))
    must_missing = sorted({bid for bid, meta in block_meta.items() if meta.get("must_extract") and bid not in extracted_ids})
    folded_map = {str(f.get("source_block_id")): f for f in folded_blocks if f.get("source_block_id")}
    orig_nonempty = {str(sb.get("source_block_id")) for sb in source_blocks if sb.get("source_block_id") and sb.get("non_empty")}
    if not source_blocks:
        orig_nonempty = set(dispatched)
    unexplained = sorted(orig_nonempty - dispatched - set(folded_map))
    unexplained = sorted(set(unexplained) | {
        bid for bid in orig_nonempty if bid in folded_map and not str(folded_map[bid].get("reason") or "").strip()
    })
    diff = {
        "missing_source_block_ids": sorted(set(uncovered) | set(unexplained)),
        "must_missing_source_block_ids": must_missing,
        "overlap_source_block_ids": overlap,
        "unexplained_source_block_ids": unexplained,
    }
    blocks: list[dict[str, Any]] = []
    for bid in sorted(orig_nonempty | dispatched | set(folded_map)):
        if bid in extracted_ids:
            status = "extracted"
        elif bid in skipped_ids:
            status = "skipped"
        elif bid in unread_ids:
            status = "unread"
        elif bid in folded_map:
            status = "folded"
        else:
            status = "unexplained"
        meta = block_meta.get(bid) or {}
        folded = folded_map.get(bid) or {}
        blocks.append({
            "source_block_id": bid,
            "status": status,
            "must_extract": bool(meta.get("must_extract")),
            "reason": str(folded.get("reason") or skipped.get(bid) or unread.get(bid) or ""),
            "reason_code": str(folded.get("reason_code") or ""),
            "chapter_path": str(meta.get("chapter_path") or ""),
            "page_or_section": str(meta.get("page_or_section") or folded.get("page_or_section") or ""),
            "quote_preview": str(meta.get("text_preview") or folded.get("text_preview") or "")[:120],
            "extracted_clauses": extracted.get(bid, []),
        })
    summary = {
        "source_block_count": len(orig_nonempty),
        "dispatched_count": len(dispatched),
        "extracted_count": len(extracted_ids),
        "skipped_count": len(skipped_ids),
        "unread_count": len(unread_ids),
        "folded_count": len(folded_map),
        "unexplained_count": len(unexplained),
        "missing_count": len(diff["missing_source_block_ids"]),
        "coverage_state": "complete" if not any(diff.values()) else "incomplete",
        "coverage_diff": diff,
        "blocks": blocks,
        "folded_blocks": folded_blocks,
    }
    if any(diff.values()):
        parts_msg = []
        if diff["must_missing_source_block_ids"]:
            parts_msg.append(f"必抽条款 {len(diff['must_missing_source_block_ids'])} 条没有进入发布")
        if diff["overlap_source_block_ids"]:
            parts_msg.append(f"{len(diff['overlap_source_block_ids'])} 个源块去向互相冲突")
        other = len(diff["missing_source_block_ids"])
        if other:
            parts_msg.append(f"{other} 个非空源块未说明去向")
        user_msg = "；".join(parts_msg) + "。系统已阻止提交，请补抽缺失条款或为跳过/未读写明理由后重试。"
        raise InvalidStateError(
            f"源块去向核对未通过：{user_msg}",
            details={
                **diff,
                "missing": diff["missing_source_block_ids"],
                "coverage_diff": diff,
                "source_block_coverage": summary,
                "user_message": user_msg,
            },
        )
    return summary, diff


def _publish_annotations(
    m: dict[str, Any], recs: dict[str, dict[str, Any]], prepared: list[dict[str, Any]],
    coverage: dict[str, Any], diff: dict[str, list[str]],
) -> dict[str, Any]:
    clause_map: list[dict[str, Any]] = []
    for p in m["parts"]:
        dr = (recs.get(str(p.get("part") or "")) or {}).get("domain_result") or {}
        for row in (dr.get("source_clause_map") or []):
            if isinstance(row, dict):
                clause_map.append({**row, "part": p.get("part")})
    review_warnings: list[dict[str, Any]] = []
    for it in prepared:
        for w in (it.get("warnings") or []):
            if isinstance(w, dict):
                review_warnings.append({
                    **w, "req_id": it.get("req_id"),
                    "source_quote": str(it.get("source_quote_text") or "")[:200],
                })
    clusters = _duplicate_clusters(prepared)
    published_map = [
        {
            "req_id": it.get("req_id"),
            "source_quote": it.get("source_quote_text"),
            "source_block_ids": list(it.get("source_block_ids") or []),
            "source_unit_ids": list(it.get("source_unit_ids") or []),
            "chapter_path": it.get("chapter_path"),
            "requirement_domain": it.get("requirement_domain"),
            "ai_owner": it.get("ai_owner"),
            "warnings": list(it.get("warnings") or []),
        }
        for it in prepared
    ]
    return {
        "source_block_coverage": coverage,
        "coverage_diff": diff,
        "missing_source_block_ids": diff["missing_source_block_ids"],
        "must_missing_source_block_ids": diff["must_missing_source_block_ids"],
        "overlap_source_block_ids": diff["overlap_source_block_ids"],
        "unexplained_source_block_ids": diff["unexplained_source_block_ids"],
        "source_block_disposition": coverage.get("blocks") or [],
        "source_block_ids": list((m.get("extra") or {}).get("source_block_ids") or []),
        "folded_blocks": list((m.get("extra") or {}).get("folded_blocks") or []),
        "original_clause_mapping": clause_map,
        "source_clause_map": clause_map,
        "published_clause_mapping": published_map,
        "warnings": [*review_warnings, *clusters],
        "review_warnings": review_warnings,
        "duplicate_clusters": clusters,
    }

def _extract_publish(paths, conn, scope, actor, m, recs, *, dry_run, engine, operation_key, projects_root):
    ref, repo = m["source_ref"], WorkbenchRepository(projects_root)
    is_sup = bool((m.get("extra") or {}).get("supplement_for"))
    merge_mode = str((m.get("extra") or {}).get("merge_mode") or "replace").strip().lower()
    _need(merge_mode not in {"replace", "merge"}, "merge_mode 仅支持 replace / merge", field="merge_mode")
    spreadsheet_attachment = bool((m.get("extra") or {}).get("spreadsheet_attachment"))
    src_row = conn.execute("SELECT * FROM sources WHERE project_id=? AND lot_id=? AND source_doc_id=?", (scope.project_id, scope.lot_id, ref["source_doc_id"])).fetchone()
    loaded = load_registered_source_bytes(paths, scope, dict(src_row)) if src_row is not None else None
    if loaded is None:
        raise InvalidStateError("来源原件不可读，无法发布")
    if spreadsheet_attachment:
        parsed = SimpleNamespace(sha256=ref["sha256"], units=[])
        ex = {"parsed": parsed, "scans": [], "cleaned": [], "chapters": [], "lp": {}}
    else:
        ex = _parse_doc(loaded[0], loaded[1], procurement=not is_sup)
        parsed = ex["parsed"]
    packets = {str(p["part"]): _read_pkt(paths, scope.lot_id, m["run"], p["part"]) for p in m["parts"]}
    slices_all = [_dslice(s) for p in m["parts"] for s in (packets[str(p["part"])].get("sources") or []) if not s.get("unread")]
    by_phys: dict[int, set[str]] = {}
    source_texts: list[tuple[str, list[str]]] = []
    for p in m["parts"]:
        for s in (packets[str(p["part"])].get("sources") or []):
            bids = [str(x) for x in (s.get("source_block_ids") or ([s.get("source_block_id")] if s.get("source_block_id") else [])) if x]
            if s.get("phys") is not None:
                by_phys.setdefault(int(s["phys"]), set()).update(bids)
            source_texts.append((str(s.get("parent_text") or s.get("text") or ""), bids))
    host_owner_by_block: dict[str, set[str]] = {}
    for p in m["parts"]:
        dr = (recs[p["part"]].get("domain_result") or {})
        for row in (dr.get("source_clause_map") or []):
            if not isinstance(row, dict):
                continue
            owner_val = str(row.get("owner") or "").strip()
            if not owner_val:
                continue
            for bid in (row.get("source_block_ids") or []):
                host_owner_by_block.setdefault(str(bid), set()).add(owner_val)
    merged = _merge_and_reconstruct_requirements([_AIRequirement(**d) for p in m["parts"] for d in (recs[p["part"]].get("items") or [])], [], slices_all)

    def _resolve_bids(item: Any) -> list[str]:
        bids = _trace_segment_blocks(item)
        if not bids and item.source_physical_index is not None:
            bids = sorted(by_phys.get(int(item.source_physical_index), set()))
        if not bids:
            q = compact(item.source_quote or "")
            if q:
                bids = sorted({
                    str(bid) for text, bids0 in source_texts
                    if q and (q in compact(text) or compact(text) in q)
                    for bid in bids0
                })
        return bids

    merged_entries: list[tuple[_AIRequirement, list[str]]] = []
    for item in merged:
        bids = _resolve_bids(item)
        if item.owner == "vendor" and (_hidden_commercial(str(item.source_quote or "")) or item.hidden_commercial_item):
            host_owners = {owner for bid in bids for owner in host_owner_by_block.get(bid, set())}
            if len(host_owners) == 1:
                restored_owner = next(iter(host_owners))
                if restored_owner != "vendor":
                    item = item.model_copy(update={"owner": restored_owner})
        merged_entries.append((item, bids))
    merged = [item for item, _bids in merged_entries]
    merged_block_lookup = {id(item): bids for item, bids in merged_entries}
    chs = (m.get("extra") or {}).get("chapters") or _ch_rows(ex["chapters"])
    sref = {"source_doc_id": ref["source_doc_id"], "version": int(ref["version"]), "sha256": ref["sha256"]}
    tl_payload = _merge_tl(parsed.units, [t for p in m["parts"] for t in ((recs[p["part"]].get("domain_result") or {}).get("timeline") or [])], sref, rule_wins=not is_sup)
    now, svc = iso(), _svc(projects_root)
    prepared, _ = svc._prepare_requirements_for_publish(
        ai_requirements=merged, parsed=parsed, analysis_units=parsed.units,
        source_doc_id=ref["source_doc_id"], is_pdf_doc=False, stage2_preview=None,
        pdf_words=[], host_agent_mode=True, source_block_lookup=merged_block_lookup,
    )
    coverage, coverage_diff = _source_coverage(m, recs, prepared, packets)
    annotations = _publish_annotations(m, recs, prepared, coverage, coverage_diff)
    if dry_run:
        mode = "supplement" if is_sup else ("merge" if merge_mode == "merge" else "extract")
        out = {"would_publish": True, "requirement_count": len(prepared), "chapter_count": len(chs), "mode": mode, "merge_mode": merge_mode}
        if not is_sup and merge_mode == "merge":
            preview_plan = svc._merge_plan(conn, scope, ref["source_doc_id"], prepared, preserve_cross_source=True)
            preview_total = len(preview_plan["added_req_ids"]) + len(preview_plan["updated_req_ids"]) + len(preview_plan["kept_req_ids"])
            out.update(_merge_result_payload({
                "merge_mode": "merge",
                "added_req_ids": preview_plan["added_req_ids"],
                "updated_req_ids": preview_plan["updated_req_ids"],
                "kept_req_ids": preview_plan["kept_req_ids"],
                "removed_req_ids": preview_plan["removed_req_ids"],
            }, preview_total))
        out.update(annotations)
        return out
    base_before = int(repo.state(conn, scope)["baseline_revision"])
    _backfill_coords(prepared, merged)
    _write_units(conn, scope, ref["source_doc_id"], parsed.units)
    ext = {"generation_mode": "agent", "work_run": m["run"], **({"supplement_for": m["extra"]["supplement_for"]} if is_sup else {})}
    conn.execute("UPDATE sources SET ingest_state='indexed', ext_json=? WHERE project_id=? AND lot_id=? AND source_doc_id=?", (json_dump(ext), scope.project_id, scope.lot_id, ref["source_doc_id"]))
    if not is_sup:
        pw, gaps, umap = [], [], []
        for p in m["parts"]:
            smap = {s["id"]: s for s in _read_pkt(paths, scope.lot_id, m["run"], p["part"])["sources"]}
            for uid in recs[p["part"]].get("unread") or []:
                ms, wid = smap.get(uid) or {}, new_id("WARN")
                is_sheet_attachment = (
                    str(ms.get("kind") or "") == "spreadsheet_attachment"
                    or str(ms.get("attachment_kind") or "") == "spreadsheet"
                )
                pg, loc = ms.get("page"), str(ms.get("locator") or "")
                pl, gid = (str(ms.get("pg_label") or f"第{pg}页") if pg else loc), f"{p['part']}:{uid}"
                if is_sheet_attachment:
                    warning_kind, reason_code, gap_kind = "uncovered_unit", "UNREAD_SPREADSHEET_ATTACHMENT", "spreadsheet_unread"
                    detail = f"{pl} 为表格类附件，当前未解析其表格内容，已单列 unread 缺口，不静默忽略；请转换为可读文本或人工补录后恢复。"
                else:
                    warning_kind, reason_code, gap_kind = "scanned_page_unocr", "UNREAD_PAGE_NO_VISION", "scanned_page_unocr"
                    detail = f"{pl}（{loc}）为扫描图片无文字层，未获视觉转录，已单列 unread 缺口；请补可读副本后用 --supplement-run 恢复。"
                umap.append({"gap_id": gid, "warning_id": wid, "kind": gap_kind})
                gaps.append({"unit_id": uid, "gap_id": gid, "page": pg, "locator": loc, "page_or_section": pl, "warning_id": wid, "state": "open", "kind": gap_kind})
                pw.append({"warning_id": wid, "warning_kind": warning_kind, "importance_level": "normal", "unit_ref": gid, "chapter_path": str(ms.get("chapter_path") or "")[:200], "page_or_section": pl, "source_quote": "", "reason_code": reason_code, "detail_message": detail, "cell_coords": {}})
        _write_chapters(conn, scope, ref, chs)
        merge_summary: dict[str, Any] = {}
        receipt, _ = svc._publish_procurement_tx(conn, paths, scope, actor, task_id=None, source_doc_id=ref["source_doc_id"], source_version=int(ref["version"]), parsed=parsed, kind="procurement", companion=None, staged=[], precomputed_companion_warnings=[], pending_warnings=pw, prepared_requirements=prepared, chapters=chs, timeline_payload=tl_payload, cleaning_stats={"chapter_count": len(chs), "tender_ocr_log_ids": [], "ocr_entries": []}, chapter_log_ids=[], body_log_ids=[], timeline_log_ids=[], ai_result=None, operation_key=operation_key, request={"work_run": m["run"], "kind": "tender.extract"}, now=now, preview_pdf_artifact_ids=[], source_work_names=[], complete_publication=lambda r: None, on_inline_rag=None, inline_chunk_target=600, inline_overlap=15, publication_committed=lambda: True, telemetry={"batches": len(m["parts"]), "completed_batches": len(m["parts"]), "total_batches": len(m["parts"]), "cumulative_calls": 0}, manage_transaction=False, merge_mode=merge_mode, merge_summary=merge_summary, host_agent_mode=True)
        nb = int(repo.state(conn, scope)["baseline_revision"])
        m.setdefault("extra", {})["unread_warnings"] = umap
        nxt = _fin_next(scope, projects_root)
        if gaps:
            scmd = f"tw --root {projects_root} --json work prepare -p {scope.project_id} -l {scope.lot_id} --kind tender.extract --supplement-run {m['run']} --file <可读副本.docx>"
            nxt.insert(1, {"type": "supplement_unread", "reason": "存在 unread 扫描或表格附件缺口，补可读副本生成补读任务包恢复", "suggested_command": scmd, "command": scmd})
        current_ids = [str(r["req_id"]) for r in conn.execute("SELECT req_id FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1 ORDER BY COALESCE(source_order, 999999), req_id", (scope.project_id, scope.lot_id)).fetchall()]
        requirement_count = len(current_ids) if merge_mode == "merge" else len(prepared)
        req_ids = current_ids if merge_mode == "merge" else [it["req_id"] for it in prepared]
        out = {"baseline_revision": nb, "chapters": chs, "requirement_count": requirement_count, "req_ids": req_ids, "timeline": _tl_view(conn, scope, nb), "unread": [g["unit_id"] for g in gaps], "unread_unit_ids": [g["unit_id"] for g in gaps], "unread_gaps": gaps, "coverage_state": "partial_unread" if gaps else "complete", "generation_mode": "agent", "task_id": receipt["task_id"], "formal_ids_generated_by": "tender.publish", "pending_confirmations": ["招标范围人工确认（tw tender confirm-scope）"], "next_actions": nxt}
        out.update(_merge_result_payload(merge_summary, requirement_count))
        out.update(annotations)
        return out
    exist = conn.execute("SELECT req_id, source_quote, source_order FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1", (scope.project_id, scope.lot_id)).fetchall()
    eq = {compact(r["source_quote"]) for r in exist}
    max_num = max([int(r["req_id"].split("-")[1]) for r in exist if re.fullmatch(r"REQ-\d+", str(r["req_id"]))] or [0])
    max_ord = max([int(r["source_order"] or 0) for r in exist] or [0])
    main_chs = {r["path"]: r["chapter_id"] for r in conn.execute("SELECT chapter_id, path FROM tender_chapter_map WHERE project_id=? AND lot_id=?", (scope.project_id, scope.lot_id)).fetchall()}
    fresh = []
    for it in prepared:
        if compact(it["source_quote_text"]) in eq:
            continue
        eq.add(compact(it["source_quote_text"]))
        max_num += 1
        it.update({"req_id": f"REQ-{max_num:03d}", "chapter_id": main_chs.get(it["chapter_path"]) or it["chapter_id"]})
        fresh.append(it)
    nb = int(repo.bump(conn, scope, "baseline_revision"))
    for it in fresh:
        max_ord += 1
        conn.execute("INSERT INTO v11_requirements(project_id,lot_id,req_id,revision,requirement_level,original_marker,clause_label,title,source_doc_id,source_version,source_sha256,source_quote,score_points,level_needs_review,change_kind,is_current,body_json,operator,created_at,chapter_id,chapter_path,requirement_domain,product_group,vendor_scope,material_kind,source_order,domain_needs_review) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (scope.project_id, scope.lot_id, it["req_id"], 1, it["ai_level"], it["original_marker"], it["clause_label"], it["text_title"], ref["source_doc_id"], int(ref["version"]), parsed.sha256, it["source_quote_text"], str(it["ai_score"]) if it["ai_score"] is not None else None, it["has_title"], "added", 1, json_dump(it["body"]), actor.operator, now, it["chapter_id"], it["chapter_path"], it["requirement_domain"], it["product_group"], it["vendor_scope"], it["material_kind"], max_ord, it["domain_needs_review"]))
        conn.execute("INSERT INTO tender_requirement_locators(project_id,lot_id,req_id,revision,locator_json) VALUES(?,?,?,?,?)", (scope.project_id, scope.lot_id, it["req_id"], 1, json_dump(it["anchor_locator"])))
    svc._sync_vendor_assignments(conn, scope)
    svc._sync_deviation_requirements(conn, scope, actor)
    svc._mark_deviation_stale(conn, scope)
    still_open = {u for p in m["parts"] for u in (recs[p["part"]].get("unread") or [])}
    recovered, remaining = [], []
    for w in _open_unread(conn, scope):
        if str(w["unit_ref"]) not in still_open:
            conn.execute("UPDATE tender_extraction_warnings SET state='included',baseline_revision=?,resolved_by=?,resolution_note=?,resolved_at=? WHERE project_id=? AND lot_id=? AND warning_id=? AND state='open'", (nb, actor.operator, "补可读副本已恢复读取", now, scope.project_id, scope.lot_id, w["warning_id"]))
            recovered.append(str(w["unit_ref"]))
        else:
            remaining.append({"warning_id": w["warning_id"], "gap_id": w["unit_ref"], "page_or_section": w["page_or_section"]})
    _rollover_open_warnings(conn, scope, base_before, nb)
    svc._inherit_timeline(conn, scope, actor, base_before, nb)
    task = repo.create_task(conn, scope, actor, kind="tender_ingest", zone_id="tender:ingest", operation_key=operation_key, subject=("source", ref["source_doc_id"]), result={"source_doc_id": ref["source_doc_id"], "revision": nb, "supplement_for": m["extra"]["supplement_for"], "added_requirements": len(fresh), "invocation_log_ids": []})
    out = {"baseline_revision": nb, "chapters": chs, "requirement_count": len(exist) + len(fresh), "added_requirement_count": len(fresh), "added_req_ids": [it["req_id"] for it in fresh], "recovered_unread": recovered, "open_unread_gaps": remaining, "unread_unit_ids": [r["gap_id"] for r in remaining], "coverage_state": "partial_unread" if remaining else "complete", "generation_mode": "agent", "task_id": task["task_id"], "formal_ids_generated_by": "tender.agent.supplement", "timeline": _tl_view(conn, scope, nb)}
    out.update(annotations)
    return out

def _match_add(text: str, current: list) -> tuple[list, bool]:
    t_cmp = compact(text)
    sig = bool(re.search(r"修改为|修订为|调整为|变更为|改为|取消|撤销|删除|废止|新增|增加|补充|延期|顺延|澄清|更正|不再要求|现确定为|提高至|降低至", text))
    if not t_cmp or (not sig and (re.search(r"其余.{0,16}(?:不变|维持)|未变更.{0,12}(?:不变|维持)|不作变更|仍按原", text) or (len(text.strip()) <= 40 and re.match(r"^第[一二三四五六七八九十百\d]+章", text.strip())))):
        return [], False
    codes, matched, best_ov = set(_NUMBERING_RE.findall(text)), [], 0.0
    for r in current:
        q = str(r["source_quote"] or "")
        r_codes = set(_NUMBERING_RE.findall(q)) | set(_NUMBERING_RE.findall(str(r["clause_label"] or "")))
        q_cmp = compact(q)
        ov = (len(set(t_cmp) & set(q_cmp)) / max(1, min(len(set(t_cmp)), len(set(q_cmp))))) if t_cmp else 0.0
        if (codes & r_codes) or ov >= 0.45 or (len(t_cmp) >= 8 and t_cmp[:16] in q_cmp):
            matched.append(str(r["req_id"]))
            best_ov = max(best_ov, ov)
    aff = bool((matched and (sig or best_ov >= 0.5 or "★" in text or "▲" in text)) or (not matched and sig and re.search(r"★|▲|须|应|参数|截止|保证金|评分|提供|新增", text)))
    return matched[:10], aff

def _add_prepare(fn, data, parts_count, units_per_part, conn, scope, kw):
    current = [dict(r) for r in conn.execute("SELECT req_id, revision, title, source_quote, clause_label, chapter_path, requirement_level, requirement_domain FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1 ORDER BY COALESCE(source_order, 999999), req_id", (scope.project_id, scope.lot_id)).fetchall()]
    _need(not current, "当前标包尚无已发布招标条款，请先完成 tender.extract 拆标发布后再提交补遗", field="file")
    ex = _parse_doc(fn, data, procurement=False)
    blocks = [{"id": "", "text": str(u.raw_text or "").strip(), "locator": str(u.page_or_section or ""), "page": (u.meta or {}).get("logical_page")} for u in ex["cleaned"] if str(u.raw_text or "").strip()]
    for b in blocks:
        b["matched_req_ids"], b["affected"] = _match_add(b["text"], current)
    _need(not any(b["affected"] for b in blocks), "补遗文件未识别到影响现行招标条款的差异片段，拒绝生成空补遗任务包", field="file")
    idx = {r["req_id"]: r for r in current}
    chunks = _pack(blocks, parts_count, units_per_part)
    for c in chunks:
        for b in c:
            b["current_terms"] = [idx[rid] for rid in b.get("matched_req_ids") or [] if rid in idx]
    return chunks, {"run_extra": {}, "source_kind": "addendum", "plan_extra": {"mode": "addendum", "affected_units": sum(1 for b in blocks if b["affected"]), "current_requirements": len(current)}}

def _add_packet(domain, run_id, scope, part_id, base_rev, ref, chunk, info):
    srcs = [{"id": u["id"], "locator": u["locator"], "page": u.get("page"), "text": u["text"], "affected": bool(u["affected"]), "matched_req_ids": u["matched_req_ids"]} for u in chunk]
    targets = [{"id": u["id"], "locator": u["locator"], "kind": "addendum_unit", "affected": bool(u["affected"]), "matched_req_ids": u["matched_req_ids"]} for u in chunk]
    cur_terms = list({t["req_id"]: t for u in chunk for t in (u.get("current_terms") or [])}.values())[:40]
    core = {**_base(domain, run_id, scope, part_id, base_rev, ref), "targets": targets, "sources": srcs, "current_terms": cur_terms}
    tpl = {"schema": "tw.result/1", "kind": domain.kind, "run": run_id, "part": part_id, "epoch": 1, "diff": [{"unit_id": srcs[0]["id"] if srcs else "U001", "old_req": None, "change_kind": "modify", "quote": "", "affected_ids": []}], "skipped": [], "unread": [], "timeline": []}
    ins = ("补遗差异契约：只对受影响片段输出 diff: [{unit_id,old_req,change_kind,quote,affected_ids}]。unit_id 引本包 sources.id（省略时 quote 唯一匹配本包源块可自动归属）；quote 须补遗原文逐字句；change_kind 取 add/modify/revoke/clarify/conflict；"
           "old_req 对 modify/revoke/clarify 填 current_terms 中的现行真实 REQ-xxx（add 填 null）；affected_ids 填受影响现行 REQ-xxx 数组。未产生 diff 的 unit_id 放 skipped({unit_id,reason})，diff/skipped/unread 的 unit_id 互斥且并集等于 targets。未变更条款严禁重吐。漏片/错引 unit_id/old_req/伪造 quote 必拒收。")
    return _pkt(core, tpl, ins)

def _add_reuse(pkts: list, m: dict) -> dict:
    out = {}
    for p in pkts:
        if any(bool(t.get("affected")) for t in p["targets"]):
            continue
        pid, sk = p["part"], [{"unit_id": t["id"], "reason": "本片段未受补遗影响，复用现行基线"} for t in p["targets"]]
        rc = {"schema": "tw.receipt/1", "receipt_id": "WRR-" + uuid.uuid4().hex[:10].upper(), "action": "work.reuse", "run": m["run"], "part": pid, "epoch": int(p["epoch"]), "kind": m["kind"], "scope": m["scope"], "input_digest": p["input_digest"], "reused": True, "reused_from_baseline": m["baseline_revision"], "result_digest": "sha256:" + digest({"reuse": pid, "in": p["input_digest"], "sk": sk}), "items": [], "skipped": sk, "unread": [], "domain_result": {"timeline": []}}
        out[pid] = {**rc, "candidate_digest": digest({"reuse_part": pid, "input_digest": p["input_digest"]})}
    return out

def _add_check(conn, scope, paths, m, meta, result, raw_bytes):
    _need(raw_bytes > int(meta["max_result_bytes"]), "结果字节数超过该分片上限")
    pkt = _read_pkt(paths, scope.lot_id, m["run"], meta["part"])
    expected = set(meta["unit_ids"])
    diff_raw = result.get("diff") if result.get("diff") is not None else result.get("items")
    _need(not isinstance(diff_raw, list), "result.diff 必须为数组")
    n_sk, n_un = _sk_un(result, expected)
    cur = {str(r["req_id"]): r for r in conn.execute(_CUR_SQL, (scope.project_id, scope.lot_id)).fetchall()}
    prepped, used = [], set()
    for d in diff_raw:
        _need(not isinstance(d, dict), "diff 每项须为对象")
        quote = str(d.get("quote") or d.get("addendum_quote") or "").strip()
        uid = d.get("unit_id") or d.get("source_unit_id") or ((d.get("new_source") or {}).get("unit_id") if isinstance(d.get("new_source"), dict) else None)
        _need(not quote, "diff.quote 不能为空，须提供补遗原文引文", field="quote")
        _need(uid is not None and uid not in expected, "diff.unit_id 不属于本片 targets（错片/跨包引用拒收）", field="unit_id", details={"unit_id": uid})
        if not uid:
            hits = [s["id"] for s in pkt["sources"] if compact(quote) in compact(s["text"])]
            _need(len(hits) != 1, "无法将 diff.quote 唯一归属到本片 unit_id，请显式填写 unit_id")
            uid = hits[0]
        ctype = _ADD_KIND.get(str(d.get("change_kind") or d.get("action") or d.get("change_type") or "clarify").strip().lower())
        _need(ctype is None, "change_kind 仅允许 add/modify/revoke/clarify/conflict", field="change_kind")
        old_req = d.get("old_req") or d.get("target_req_id") or d.get("req_id")
        if isinstance(old_req, str) and old_req.strip().upper() in {"", "NONE", "NULL", "N/A"}:
            old_req = None
        _need(old_req is not None and str(old_req).strip() not in cur, "diff.old_req 不是当前标包有效的现行条款 ID", field="old_req", details={"old_req": old_req})
        old_req = None if ctype == "add" or old_req is None else str(old_req).strip()
        aff = d.get("affected_ids") if d.get("affected_ids") is not None else ([old_req] if old_req else [])
        _need(not isinstance(aff, list) or any(not isinstance(x, str) or x not in cur for x in aff), "diff.affected_ids 含不存在的现行条款 ID 或类型非数组", field="affected_ids")
        if ctype in {"modify", "revoke"} and not old_req and aff:
            old_req = aff[0]
        sp = d.get("target_section_path") or (str(cur[old_req]["clause_label"] or "") if old_req else "")
        oq = str(cur[old_req]["source_quote"]) if old_req else d.get("old_quote")
        prepped.append((uid, ctype, old_req, quote, oq, sp, str(d.get("impact_summary") or ""), d.get("affected_surfaces") or ["deviation"], list(dict.fromkeys(aff))))
        used.add(uid)
    sk_s, un_s = {s["unit_id"] for s in n_sk}, set(n_un)
    _need((used & (sk_s | un_s)) or (expected - (used | sk_s | un_s)), "diff/skipped/unread 未满足互斥且全集覆盖本片 targets", details={"missing_unit_ids": sorted(expected - (used | sk_s | un_s))[:20]})
    objs = [SimpleNamespace(raw_text=s["text"]) for s in pkt["sources"]]
    sent = {s["id"]: o for s, o in zip(pkt["sources"], objs, strict=True)}
    wire = [{"change_id": f"TMP-{i + 1:03d}", "change_type": pr[1], "target_req_id": pr[2], "addendum_quote": pr[3], "original_quote": pr[4], "target_section_path": pr[5] or None, "impact_summary": pr[6] or None, "affected_surfaces": pr[7], "unit_ids": [pr[0]]} for i, pr in enumerate(prepped)]
    canon = TenderService._validate_addendum_diffs(wire, objs, sent_units=sent)
    out = [{**c, "target_req_id": pr[2], "affected_ids": pr[8], "unit_id": pr[0]} for c, pr in zip(canon, prepped, strict=True)]
    return out, n_sk, n_un, {"timeline": _check_tl(paths, scope.lot_id, m, result.get("timeline"), pkt)}

def _add_publish(paths, conn, scope, actor, m, recs, *, dry_run, engine, operation_key, projects_root):
    ref, repo = m["source_ref"], WorkbenchRepository(projects_root)
    base_now = int(repo.state(conn, scope)["baseline_revision"])
    diffs = [d for p in m["parts"] if not p.get("reused") for d in (recs[p["part"]].get("items") or [])]
    tl_items = [t for p in m["parts"] for t in ((recs[p["part"]].get("domain_result") or {}).get("timeline") or [])]
    if dry_run:
        return {"would_publish": True, "diff_count": len(diffs), "baseline_revision": base_now, "addendum_state": "candidate"}
    _need(not diffs and not tl_items, "补遗候选为空（无有效变更差异），拒绝发布空补遗")
    clean_diffs = []
    for d in diffs:
        cd = {k: d[k] for k in ("change_type", "target_section_path", "original_quote", "addendum_quote", "impact_summary", "affected_surfaces", "target_req_id") if d.get(k) is not None}
        clean_diffs.append(cd)
    all_src_texts = [s["text"] for p in m["parts"] if not p.get("reused") for s in _read_pkt(paths, scope.lot_id, m["run"], p["part"])["sources"]]
    eff_units = []
    for d in diffs:
        qcmp = compact(str(d.get("addendum_quote") or ""))
        full = next((t for t in all_src_texts if qcmp and qcmp in compact(t)), str(d.get("addendum_quote") or ""))
        eff_units.append(SimpleNamespace(raw_text=(full if len(full.strip()) >= 6 else full + " 补遗依据"), page_or_section="补遗片段"))
    vals = {t["field"]: t.get("value") for t in reversed(tl_items) if t.get("value") is not None}
    ai_env = _AIEnvelope(addendum_diffs=clean_diffs, timeline=_AITimeline(**vals))
    src_r = conn.execute("SELECT * FROM sources WHERE project_id=? AND lot_id=? AND source_doc_id=?", (scope.project_id, scope.lot_id, ref["source_doc_id"])).fetchone()
    ld = load_registered_source_bytes(paths, scope, dict(src_r))
    parsed = SourceParser().parse(ld[0], ld[1], isolate=False)
    _write_units(conn, scope, ref["source_doc_id"], parsed.units)
    svc = _svc(projects_root)
    receipt, _ = svc._publish_addendum_tx(conn, paths, scope, actor, source_doc_id=ref["source_doc_id"], source_version=int(ref["version"]), parsed=parsed, state=repo.state(conn, scope), analysis_units=eff_units, addendum_units=eff_units, ai_result=SimpleNamespace(value=ai_env), dispatched_items=eff_units, cleaning_stats={"tender_ocr_log_ids": [], "ocr_entries": []}, chapter_log_ids=[], body_log_ids=[], timeline_log_ids=[], operation_key=operation_key, request={"work_run": m["run"], "kind": "tender.addendum"}, now=iso(), preview_pdf_artifact_ids=[], source_work_names=[], complete_publication=lambda r: None, on_inline_rag=None, inline_chunk_target=600, inline_overlap=15, publication_committed=lambda: True, filename=str(ref["origin_label"]), source_key_value=str(ref["source_doc_id"]), telemetry={}, manage_transaction=False)
    addendum_id = str(json_load(conn.execute("SELECT result_json FROM workbench_tasks WHERE task_id=?", (receipt["task_id"],)).fetchone()["result_json"], {})["addendum_id"])
    conn.execute("UPDATE sources SET ingest_state='indexed', ext_json=? WHERE project_id=? AND lot_id=? AND source_doc_id=?", (json_dump({"generation_mode": "agent", "work_run": m["run"], "addendum_id": addendum_id}), scope.project_id, scope.lot_id, ref["source_doc_id"]))
    s_cmd = f"tw --root {projects_root} --json tender addendum-show -p {scope.project_id} -l {scope.lot_id} --addendum {addendum_id}"
    a_cmd = f"tw --root {projects_root} --json tender addendum-apply -p {scope.project_id} -l {scope.lot_id} --addendum {addendum_id} --confirmed-by <具名自然人>"
    nxt = [{"type": "addendum_show", "actor": "human", "reason": "自然人查看补遗候选差异与影响清单（addendum-show）", "command": s_cmd, "suggested_command": s_cmd}, {"type": "addendum_apply", "actor": "human", "reason": "自然人确认后应用补遗变更（addendum-apply --confirmed-by）", "command": a_cmd, "suggested_command": a_cmd}]
    return {"baseline_revision": base_now, "addendum_id": addendum_id, "addendum_state": "candidate", "diff_count": len(clean_diffs), "addendum_changes": len(eff_units), "affected_req_ids": sorted({str(d.get("target_req_id")) for d in clean_diffs if d.get("target_req_id")}), "task_id": receipt["task_id"], "generation_mode": "agent", "pending_confirmations": ["补遗变更需自然人查看 addendum-show 并确认后执行 addendum-apply"], "next_actions": nxt, "chapters": []}

def _read_extra(conn, scope, m):
    gaps = [{"warning_id": r["warning_id"], "unit_id": r["unit_ref"], "page_or_section": r["page_or_section"]} for r in _open_unread(conn, scope)]
    out = {"open_unread_count": len(gaps), "open_unread_gaps": gaps}
    aid = (m.get("last_finish_receipt") or {}).get("addendum_id")
    row = conn.execute("SELECT state FROM tender_addenda_v12 WHERE project_id=? AND lot_id=? AND addendum_id=? ORDER BY revision DESC LIMIT 1", (scope.project_id, scope.lot_id, aid)).fetchone() if aid else None
    if aid:
        out.update({"addendum_id": aid, "addendum_state": row["state"] if row else "candidate"})
    return out

register_work_domain(WorkDomain("tender.extract", "tender.extract/1", dict, allow_unread=True, prepare_hook=_extract_prepare, packet_hook=_extract_packet, check_part=_extract_check, publish_domain=_extract_publish, read_extra=_read_extra))
register_work_domain(WorkDomain("tender.addendum", "tender.addendum/1", dict, prepare_hook=_add_prepare, packet_hook=_add_packet, check_part=_add_check, reuse_parts=_add_reuse, publish_domain=_add_publish, read_extra=_read_extra))
