"""选章原章照录 + 逐条/表末汇答点对点独立 Word 导出器（纯本地 python-docx/lxml，洁净室独立实现）。"""

from __future__ import annotations

import copy
import io
import json
import os
import re
import uuid
import zipfile
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import qn
from lxml.etree import XMLSyntaxError

from core.errors import ChecksBlockedError, InvalidInputError, ScopeDeniedError
from core.models import ActorContext, Scope
from core.storage.platform import windows_sqlite

W_P, W_TBL, W_TR, W_TC = (qn(f"w:{name}") for name in ("p", "tbl", "tr", "tc"))
_W14 = "{http://schemas.microsoft.com/office/word/2010/wordml}"
_STRIP_TAGS = ("bookmarkStart", "bookmarkEnd", "commentRangeStart", "commentRangeEnd", "commentReference")
_AMB_FLAGS = ("role_ambiguity", "subject_ambiguity", "bidder_role_ambiguity", "role_ambiguous", "subject_ambiguous")


class P2PConflictError(ChecksBlockedError):
    code = "TABLE_MODE_CONFLICT"


class RoleAmbiguityError(ChecksBlockedError):
    code = "ROLE_AMBIGUITY_CONFIRM_REQUIRED"


def _safe_path(raw: str | Path, field: str, must_exist: bool) -> Path:
    text = os.fspath(raw)
    if not isinstance(text, str) or not text.strip() or "\x00" in text or ".." in re.split(r"[\\/]+", text.strip()):
        raise InvalidInputError(f"{field} 路径为空、含非法字符或路径穿越段", field=field)
    cand = Path(text.strip()).expanduser()
    if cand.is_symlink():
        raise ScopeDeniedError(f"{field} 不允许使用符号链接", field=field)
    resolved = Path(os.path.abspath(str(cand))) if windows_sqlite.is_windows() else cand.resolve()
    if must_exist and not resolved.is_file():
        raise InvalidInputError(f"{field} 文件不存在或不是普通文件", field=field)
    return resolved


def _ws(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def _text(el: Any) -> str:
    return "".join(str(t.text or "") for t in el.findall(".//" + qn("w:t")))


def _make_resp_p(response: str) -> Any:
    body = response.strip()
    body = body if body.startswith(("响应：", "响应:", "应答：", "应答:")) else "响应：" + body
    xml = ('<w:p xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:pPr>'
           '<w:spacing w:before="60" w:after="120" w:line="300" w:lineRule="auto"/><w:jc w:val="left"/></w:pPr><w:r><w:rPr>'
           '<w:rFonts w:ascii="宋体" w:hAnsi="宋体" w:eastAsia="宋体"/><w:b/><w:color w:val="000000"/><w:sz w:val="21"/>'
           '</w:rPr><w:t xml:space="preserve">' + escape(body) + "</w:t></w:r></w:p>")
    return parse_xml(xml)


def _clean_copy(el: Any) -> Any:
    cloned = copy.deepcopy(el)
    for tag in _STRIP_TAGS:
        for node in list(cloned.findall(".//" + qn("w:" + tag))):
            if node.getparent() is not None:
                node.getparent().remove(node)
    for node in cloned.iter():
        for attr in (_W14 + "paraId", _W14 + "textId"):
            node.attrib.pop(attr, None)
    return cloned


def _role_ambiguous(cfg: Mapping[str, Any]) -> bool:
    rb = str(cfg.get("bidder_role") or "").strip().casefold()
    raw_items = [cfg.get(k) for k in ("ambiguity", "ambiguities")]
    items: list[Any] = [x for v in raw_items for x in (v if isinstance(v, list) else [v]) if isinstance(x, (str, Mapping))]
    hit_flag = any(cfg.get(k) is True or (isinstance(cfg.get(k), str) and str(cfg[k]).casefold() in {"true", "1", "yes"}) for k in _AMB_FLAGS)
    hit_item = any((isinstance(i, str) and any(k in i for k in ("角色", "主体", "role", "Role"))) or
                   (isinstance(i, Mapping) and str(i.get("code") or "") in {"ROLE_AMBIGUITY", "SUBJECT_AMBIGUITY"}) for i in items)
    bad_status = str(cfg.get("role_status") or "").strip().casefold() in {"ambiguous", "unknown", "unclear", "pending", "待确认"}
    return (bool(rb) and rb not in {"bidder", "tenderer"}) or hit_flag or hit_item or bad_status


def _resolve_row(token: Any, rows: list[Any], data_rows: list[int]) -> int | None:
    if isinstance(token, dict):
        token = token.get("row", token.get("index", token.get("match")))
    if isinstance(token, bool):
        return None
    if isinstance(token, int):
        return token if 0 <= token < len(rows) else None
    s = str(token or "").strip()
    if not s:
        return None
    if s.isdigit():
        hit = next((r for r in data_rows if (rows[r].findall("./" + W_TC) and _text(rows[r].findall("./" + W_TC)[0]).strip() == s)), None)
        n = int(s)
        return hit if hit is not None else (n if n < len(rows) else None)
    return next((r for r in data_rows if _ws(s) in _ws(_text(rows[r]))), None)


def _match_paragraphs(selected: list[Any], specs: list[Any]) -> tuple[dict[int, str], list[dict[str, Any]]]:
    body_paras = [i for i, el in enumerate(selected) if el.tag == W_P]
    used: set[int] = set()
    after: dict[int, str] = {}
    unmatched: list[dict[str, Any]] = []
    for spec in specs:
        if not isinstance(spec, dict):
            raise InvalidInputError("paragraphs 项必须为对象", field="responses")
        match, resp = str(spec.get("match") or "").strip(), str(spec.get("response") or "").strip()
        if not match or not resp:
            raise InvalidInputError("paragraphs 项的 match 与 response 均不能为空", field="responses")
        hits = [i for i in body_paras if _ws(match) in _ws(_text(selected[i]))]
        p_idx, occ = spec.get("paragraph_index", spec.get("para_index")), spec.get("occurrence", spec.get("nth"))
        has_occ = "occurrence" in spec or "nth" in spec
        if has_occ and (not isinstance(occ, int) or isinstance(occ, bool) or occ < 1):
            raise InvalidInputError("occurrence 必须为 ≥1 的整数（1 起序号）", field="occurrence")
        if isinstance(p_idx, int) and not isinstance(p_idx, bool):
            hits = [body_paras[p_idx]] if 0 <= p_idx < len(body_paras) and body_paras[p_idx] in hits else []
        cands = ([hits[occ - 1]] if 1 <= occ <= len(hits) else []) if has_occ and isinstance(occ, int) else [i for i in hits if i not in used]
        ctx = str(spec.get("context_before") or spec.get("context") or spec.get("section") or "").strip()
        if ctx:
            nctx, win = _ws(ctx), (1 if spec.get("context_before") else 5)
            cands = [i for i in cands if any(nctx in _ws(_text(selected[j]))
                     for j in body_paras[max(0, body_paras.index(i) - win):body_paras.index(i)])]
        if has_occ and len(cands) == 1 and cands[0] in used:
            unmatched.append({"match": match, "occurrence": occ, "reason": "conflict", "conflict": True})
        elif len(cands) == 1:
            used.add(cands[0])
            after[cands[0]] = resp
        elif len(cands) > 1:
            info = [{"body_index": i, "text": _text(selected[i])[:60]} for i in cands[:8]]
            unmatched.append({"match": match, "reason": "ambiguous", "ambiguity": True, "candidates": info})
        else:
            unmatched.append({"match": match, "reason": "not_found"})
    return after, unmatched


def _plan_tables(selected: list[Any], specs: list[Any], mode: str) -> dict[str, Any]:
    tbl_pos = [i for i, el in enumerate(selected) if el.tag == W_TBL]
    row_resps: dict[int, dict[int, str]] = {}
    tbl_after: dict[int, str] = {}
    unmatched: list[dict[str, Any]] = []
    uncovered: list[dict[str, Any]] = []
    uncovered_tables: list[dict[str, Any]] = []
    row_mapping: list[dict[str, Any]] = []
    seen_t: set[int] = set()
    aggs, cells_n, matched_t = 0, 0, 0
    for spec in specs:
        if not isinstance(spec, dict) or not isinstance(spec.get("index"), int) or isinstance(spec.get("index"), bool):
            raise InvalidInputError("tables 项必须包含整数 index（0 起序号）", field="responses")
        t_idx = int(spec["index"])
        cov, extra = spec.get("row_coverage"), spec.get("rows")
        if t_idx < 0 or (cov is not None and not isinstance(cov, list)):
            raise InvalidInputError("tables.index 不能为负且 row_coverage 必须为数组", field="responses")
        if t_idx in seen_t or t_idx >= len(tbl_pos):
            why = "duplicate_table_index" if t_idx in seen_t else "table_index_out_of_range"
            unmatched.append({"type": "table", "index": t_idx, "reason": why})
            continue
        seen_t.add(t_idx)
        pos = tbl_pos[t_idx]
        rows = list(selected[pos].findall("./" + W_TR))
        data_rows = list(range(1, len(rows))) if len(rows) > 1 else ([0] if rows else [])
        resolved = [(ri, tok) for tok in list(cov or []) + list(extra or [])
                    if (ri := _resolve_row(tok, rows, data_rows)) is not None
                    and (not isinstance(tok, dict) or str(tok.get("response") or "").strip())]
        covered = {ri for ri, _ in resolved}
        per_row = {ri: str(tok["response"]).strip() for ri, tok in resolved if isinstance(tok, dict) and str(tok.get("response") or "").strip()}
        resp = str(spec.get("response") or "").strip()
        if mode == "table_end" and not resp:
            unmatched.append({"type": "table", "index": t_idx, "reason": "missing_response"})
            continue
        if mode == "table_end":
            tbl_after[pos] = resp
            aggs, matched_t = aggs + 1, matched_t + 1
            done = covered & set(data_rows)
            applied = {r: resp for r in sorted(done)}
        else:
            targets = sorted(covered | set(per_row)) if (cov is not None or extra is not None) else data_rows
            applied = {r: (per_row.get(r) or resp) for r in targets if (per_row.get(r) or resp)}
            done = set(applied)
            if applied:
                row_resps[pos] = applied
                cells_n, matched_t = cells_n + len(applied), matched_t + 1
        for r in data_rows:
            tcs = rows[r].findall("./" + W_TC)
            label = _text(tcs[0]).strip() if tcs else ""
            row_mapping.append({"table_index": t_idx, "row_index": r, "row_label": label,
                                "covered": r in done, "response": applied.get(r) if r in done else None})
        uncov = sorted(set(data_rows) - done)
        for r in uncov:
            tcs = rows[r].findall("./" + W_TC)
            label = _text(tcs[0]).strip() if tcs else ""
            uncovered.append({"table_index": t_idx, "row_index": r, "row_label": label, "preview": _text(rows[r])[:60],
                              "mode": mode, "reason": "no_evidence_mapping" if mode == "table_end" else "no_response_mapping"})
    for t_idx in range(len(tbl_pos)):
        if t_idx in seen_t:
            continue
        pos = tbl_pos[t_idx]
        rows = list(selected[pos].findall("./" + W_TR))
        data_rows = list(range(1, len(rows))) if len(rows) > 1 else ([0] if rows else [])
        uncovered_tables.append({"table_index": t_idx, "row_count": len(data_rows), "reason": "table_not_covered"})
        for r in data_rows:
            tcs = rows[r].findall("./" + W_TC)
            label = _text(tcs[0]).strip() if tcs else ""
            uncovered.append({"table_index": t_idx, "row_index": r, "row_label": label, "preview": _text(rows[r])[:60],
                              "mode": mode, "reason": "table_not_covered"})
            row_mapping.append({"table_index": t_idx, "row_index": r, "row_label": label,
                                "covered": False, "response": None})
    return {"row_resps": row_resps, "tbl_after": tbl_after, "unmatched": unmatched, "uncovered_rows": uncovered,
            "uncovered_tables": uncovered_tables, "row_mapping": row_mapping, "aggs": aggs, "cells_n": cells_n,
            "matched_t": matched_t}


def parse_responses_config(responses: Mapping[str, Any] | str | Path) -> dict[str, Any]:
    if isinstance(responses, Mapping):
        cfg = dict(responses)
    else:
        rp = _safe_path(responses, "responses", True)
        if rp.stat().st_size > 16 * 1024 * 1024:
            raise InvalidInputError("responses 文件超过 16MB 上限", field="responses")
        try:
            cfg = json.loads(rp.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise InvalidInputError("responses 文件不是合法 UTF-8 JSON", field="responses") from exc
    if not isinstance(cfg, dict):
        raise InvalidInputError("responses JSON 根节点必须是对象", field="responses")
    return cfg


def export_chapter_p2p(
    *, source_docx: str | Path, responses: Mapping[str, Any] | str | Path, out: str | Path,
    bidder_role: str | None = None, table_mode: str | None = None, force_row_by_row: bool = False,
    scope: Scope | None = None, actor: ActorContext | None = None, confirmation_id: str | None = None,
    confirmed_scope_items: list[str] | None = None, formal: bool = False,
) -> dict[str, Any]:
    from core.services.workbench.deviation.confirmation import ConfirmationRequiredError, _normalize_scope
    if (scope is not None or actor is not None) and not confirmation_id:
        raise ConfirmationRequiredError("点对点导出必须先完成拆标范围确认，已拒绝导出",
                                        details={"reason": "not_confirmed", "operation_kind": "tender_scope"})
    src, target = _safe_path(source_docx, "source_docx", True), _safe_path(out, "out", False)
    if target.suffix.lower() != ".docx" or target == src:
        raise InvalidInputError("输出路径必须为 .docx 且不得覆盖原章源文件（原稿严格只读）", field="out")
    if (bidder_role is not None and bidder_role not in {"bidder", "tenderer"}) or (table_mode is not None and table_mode not in {"row_by_row", "table_end"}):
        raise InvalidInputError("bidder_role 仅支持 bidder/tenderer，table_mode 仅支持 row_by_row/table_end", field="options")
    cfg = parse_responses_config(responses)
    if confirmed_scope_items is not None and confirmed_scope_items != ["all"]:
        raw_scope, _text = _normalize_scope(cfg.get("scope"))
        declared = raw_scope or ["all"]
        out_of_scope = [item for item in declared if item not in confirmed_scope_items]
        if out_of_scope:
            message = ("点对点导出省略或留空 scope 时默认覆盖全量，但确认范围未覆盖全部目标行，已拒绝导出"
                       if not raw_scope else "点对点导出的请求范围超出已确认范围，已拒绝导出")
            raise ConfirmationRequiredError(
                message,
                details={"reason": "scope_out_of_bounds", "operation_kind": "tender_scope",
                         "out_of_scope": out_of_scope[:50], "confirmed_scope": confirmed_scope_items})
    is_formal = bool(formal or cfg.get("formal") is True or cfg.get("profile") == "formal" or cfg.get("delivery") == "formal")
    try:
        with zipfile.ZipFile(src) as zf:
            infos = zf.infolist()
            if len(infos) > 5000 or sum(i.file_size for i in infos) > 256 * 1024 * 1024:
                raise InvalidInputError("源 Word 解压体积或条目超限，疑似压缩炸弹", field="source_docx")
        doc = Document(str(src))
    except InvalidInputError:
        raise
    except (zipfile.BadZipFile, ValueError, KeyError, OSError, XMLSyntaxError) as exc:
        raise InvalidInputError("源文件不是可解析的合法 Word(docx) 文档", field="source_docx") from exc
    if bidder_role is None and _role_ambiguous(cfg):
        raise RoleAmbiguityError(
            "检测到应答主体角色歧义（投标方/招标方未明确）。请先示范 1 条确认角色，确认后显式传入 --bidder-role bidder 或 tenderer 重试。",
            details={"role_ambiguity": True, "sample_required": True, "hint": "先示范 1 条确认主体角色后再批量导出"})
    cfg_mode = str(cfg.get("table_mode") or "").strip()
    if cfg_mode and cfg_mode not in {"row_by_row", "table_end"}:
        raise InvalidInputError("responses.table_mode 仅支持 row_by_row / table_end", field="table_mode")
    mode = table_mode or cfg_mode or "row_by_row"
    if bool(force_row_by_row or cfg.get("force_row_by_row")) and mode == "table_end":
        raise P2PConflictError(
            "招标强制逐行应答与表末汇答方式冲突：已指定强制逐行（force_row_by_row），不能使用表末汇答（--table-mode table_end），请改为逐行或确认取消强制限制",
            details={"table_mode": mode, "force_row_by_row": True, "conflict": "force_row_by_row_vs_table_end"})
    paragraphs, tables = cfg.get("paragraphs") or [], cfg.get("tables") or []
    if not isinstance(paragraphs, list) or not isinstance(tables, list):
        raise InvalidInputError("responses.paragraphs 与 tables 必须为数组", field="responses")
    body = doc.element.body
    selected = list(body)
    para_after, p_unmatched = _match_paragraphs(selected, paragraphs)
    tplan = _plan_tables(selected, tables, mode)
    unmatched = p_unmatched + tplan["unmatched"]
    uncov = tplan["uncovered_rows"]
    uncov_tables = tplan["uncovered_tables"]
    if is_formal and (unmatched or uncov or uncov_tables):
        raise ChecksBlockedError(
            "正式交付稿存在未匹配段落或未覆盖表格/表格行，拒绝导出", code="P2P_COVERAGE_INCOMPLETE",
            details={"unmatched_count": len(unmatched), "uncovered_count": len(uncov),
                     "uncovered_table_count": len(uncov_tables), "uncovered_rows": uncov[:200],
                     "uncovered_tables": uncov_tables[:200], "table_mode": mode})
    for el in selected:
        body.remove(el)
    out_idx = 0
    for i, el in enumerate(selected):
        cloned = _clean_copy(el)
        extra = [_make_resp_p(para_after[i])] if i in para_after and str(para_after[i]).strip() else []
        if el.tag == W_TBL:
            trs = cloned.findall("./" + W_TR)
            for r_idx, txt in sorted(tplan["row_resps"].get(i, {}).items()):
                if not str(txt).strip():
                    continue
                tcs = trs[r_idx].findall("./" + W_TC) if 0 <= r_idx < len(trs) else []
                if tcs:
                    tcs[-1].append(_make_resp_p(txt))
            if i in tplan["tbl_after"] and str(tplan["tbl_after"][i]).strip():
                extra.append(_make_resp_p(tplan["tbl_after"][i]))
        for node in (cloned, *extra):
            body.insert(out_idx, node)
            out_idx += 1
    buf = io.BytesIO()
    doc.save(buf)
    if windows_sqlite.is_windows():
        windows_sqlite.write_private_file_atomic(target, buf.getvalue(), overwrite=True, label="点对点导出文件")
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(buf.getvalue())
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, target)
        except BaseException:
            with suppress(OSError):
                tmp.unlink()
            raise
    quality_gate = "warn" if (unmatched or uncov or uncov_tables) else "pass"
    notes = (([f"有 {len(unmatched)} 条未唯一匹配"] if unmatched else [])
             + ([f"有 {len(uncov)} 行未覆盖"] if uncov else [])
             + ([f"有 {len(uncov_tables)} 张表格未覆盖"] if uncov_tables else []))
    scope_payload = {"project_id": scope.project_id, "lot_id": scope.lot_id} if scope is not None else None
    return {"ok": True, "out_path": str(target), "out": str(target), "matched": len(para_after) + tplan["cells_n"] + tplan["aggs"],
            "matched_paragraphs": len(para_after), "matched_tables": tplan["matched_t"], "unmatched": unmatched,
            "table_end_aggregations": tplan["aggs"], "uncovered_rows": uncov, "uncovered_tables": uncov_tables,
            "row_mapping": tplan["row_mapping"],
            "quality_gate": quality_gate, "table_mode": mode, "bidder_role": bidder_role, "warnings": notes,
            "scope": scope_payload, "actor": actor.operator if actor is not None else None,
            "confirmation_id": confirmation_id, "formal": is_formal,
            "bound": {"project": scope.project_id if scope is not None else None, "lot": scope.lot_id if scope is not None else None,
                      "baseline_revision": None, "scope": scope_payload, "confirmation_id": confirmation_id,
                      "input_hash": None, "artifact_id": None}}


def _load_doc_body(source: str | Path | bytes) -> list[Any]:
    doc = Document(io.BytesIO(bytes(source))) if isinstance(source, (bytes, bytearray)) else Document(str(_safe_path(source, "source_docx", True)))
    return list(doc.element.body)


def inspect_p2p_layout(source: str | Path | bytes) -> dict[str, Any]:
    """In-memory layout index of body paragraphs and tables for host p2p packet addressing."""
    selected = _load_doc_body(source)
    body_paras = [i for i, el in enumerate(selected) if el.tag == W_P]
    paras, seen_text = [], {}
    for p_idx, body_idx in enumerate(body_paras):
        txt, key = _text(selected[body_idx]).strip(), _ws(_text(selected[body_idx]).strip())
        seen_text[key] = seen_text.get(key, 0) + 1
        paras.append({"paragraph_index": p_idx, "body_index": body_idx, "text": txt, "occurrence_of_text": seen_text[key], "blank": not bool(txt)})
    tables, tbl_positions = [], [i for i, el in enumerate(selected) if el.tag == W_TBL]
    for t_idx, pos in enumerate(tbl_positions):
        rows = list(selected[pos].findall("./" + W_TR))
        data_rows = list(range(1, len(rows))) if len(rows) > 1 else ([0] if rows else [])
        rinfo = [{"row_index": r, "row_label": (_text(rows[r].findall("./" + W_TC)[0]).strip() if rows[r].findall("./" + W_TC) else ""), "text": _text(rows[r])[:200]} for r in data_rows]
        tables.append({"index": t_idx, "row_count": len(rows), "data_rows": data_rows, "rows": rinfo})
    return {"paragraphs": paras, "tables": tables, "non_empty_paragraphs": sum(1 for p in paras if not p["blank"])}


def plan_p2p_answers(source: str | Path | bytes, responses: Mapping[str, Any], *, table_mode: str | None = None, force_row_by_row: bool = False) -> dict[str, Any]:
    """Pure pre-export validation and planning reusing _match_paragraphs/_plan_tables (zero file writes)."""
    selected = _load_doc_body(source)
    cfg = parse_responses_config(responses)
    cfg_mode = str(cfg.get("table_mode") or "").strip()
    if cfg_mode and cfg_mode not in {"row_by_row", "table_end"}:
        raise InvalidInputError("responses.table_mode 仅支持 row_by_row / table_end", field="table_mode")
    mode = table_mode or cfg_mode or "row_by_row"
    if mode not in {"row_by_row", "table_end"}:
        raise InvalidInputError("table_mode 仅支持 row_by_row / table_end", field="table_mode")
    f_rbr = bool(force_row_by_row or cfg.get("force_row_by_row"))
    if f_rbr and mode == "table_end":
        raise P2PConflictError("招标强制逐行应答与表末汇答方式冲突：已指定强制逐行（force_row_by_row），不能使用表末汇答（table_end）",
                               details={"table_mode": mode, "force_row_by_row": True, "conflict": "force_row_by_row_vs_table_end"})
    paragraphs, tables = cfg.get("paragraphs") or [], cfg.get("tables") or []
    if not isinstance(paragraphs, list) or not isinstance(tables, list):
        raise InvalidInputError("responses.paragraphs 与 tables 必须为数组", field="responses")
    _pa, p_unmatched = _match_paragraphs(selected, paragraphs)
    tplan, tbl_positions, invalid_tokens = _plan_tables(selected, tables, mode), [i for i, el in enumerate(selected) if el.tag == W_TBL], []
    for spec in tables:
        if not isinstance(spec, dict) or not isinstance(spec.get("index"), int) or isinstance(spec.get("index"), bool):
            continue
        t_idx = int(spec["index"])
        if t_idx < 0 or t_idx >= len(tbl_positions) or (spec.get("row_coverage") is not None and not isinstance(spec.get("row_coverage"), list)):
            continue
        rows = list(selected[tbl_positions[t_idx]].findall("./" + W_TR))
        data_rows = list(range(1, len(rows))) if len(rows) > 1 else ([0] if rows else [])
        for tok in list(spec.get("row_coverage") or []) + list(spec.get("rows") or []):
            ri = _resolve_row(tok, rows, data_rows)
            if (ri is None or ri not in data_rows) and str(tok).strip():
                invalid_tokens.append({"type": "row_token", "table_index": t_idx, "token": str(tok)[:80], "reason": "row_token_not_found"})
    unmatched, uncov, uncov_t = p_unmatched + tplan["unmatched"] + invalid_tokens, tplan["uncovered_rows"], tplan["uncovered_tables"]
    return {"matched": len(_pa) + tplan["cells_n"] + tplan["aggs"], "matched_paragraphs": len(_pa), "matched_tables": tplan["matched_t"],
            "unmatched": unmatched, "invalid_row_tokens": invalid_tokens, "uncovered_rows": uncov, "uncovered_tables": uncov_t,
            "row_mapping": tplan["row_mapping"], "table_end_aggregations": tplan["aggs"], "table_mode": mode, "force_row_by_row": f_rbr,
            "quality_gate": "warn" if (unmatched or uncov or uncov_t) else "pass"}
