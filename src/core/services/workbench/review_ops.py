# fmt: off
"""阶段 4 切片 1：模块 E 定向范围复审、跨文件对账、合同业绩核验与六态处置（0-LLM、严格只读）。"""
from __future__ import annotations

import hashlib
import io
import json
import re
import unicodedata
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from xml.etree import ElementTree as ET

from defusedxml import ElementTree as SafeET
from defusedxml.common import DefusedXmlException
from core.errors import InvalidInputError
from core.services.parsing.docx_pipeline import submission_forensics
from core.services.workbench.review_graph.reconcile import (
    _cell_val as _cell_val, _dispositions as _dispositions, _field_label as _field_label,
    _merge as _merge, _prev_disposition as _prev_disposition, _prev_list as _prev_list,
    _reconcile as _reconcile, _rows_fields as _rows_fields, _source_fields as _source_fields,
    _table_fields as _table_fields, _text_fields as _text_fields, _warranty_val as _warranty_val,
    _xlsx_fields as _xlsx_fields, save_decision_ledger as save_decision_ledger,
)

_W, _R = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}", "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_A, _V = "{http://schemas.openxmlformats.org/drawingml/2006/main}", "{urn:schemas-microsoft-com:vml}"
_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_RESIDUE_RE = re.compile(r"\bT(O)DO\b|\bF[I]XME\b|\bT[B]D\b|X{3}|待补充|请补充|待填写|内部提醒|【内部提醒】|待完善", re.I)
_NEG_RE = re.compile(r"不予提供|不能满足|无法满足|不满足|不支持|不提供|未提供|不响应|拒绝(?:提供|响应|承诺)|负偏离")
_DATE_RE = re.compile(r"(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?")
_NUM_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:%|Gbps|Mbps|Tbps|GB|TB|MB|GHz|MHz|W|kW|台|套|个|年|月|路|核)?", re.I)
_NEG_NOTE_RE = re.compile(r"如有\S{0,4}偏离[^\n。；]{0,10}注明|若(?:不|有)?满足[^\n。；]{0,20}(?:填写|注明|填列)|如(?:不|有)?满足[^\n。；]{0,20}(?:填写|注明|填列)|(?:填写|注明|填列)\s*负偏离")


def review_warning_flags(report: Mapping[str, Any]) -> dict[str, Any]:
    """Summarize review report warning flags (visual unverified count and open star warnings)."""
    count = int(report.get("unverified_embedded_images") or 0)
    star_open = report.get("probe_code") == "TENDER_STAR_WARNINGS_OPEN"
    for item in report.get("unverified_scope") or []:
        if not isinstance(item, Mapping):
            continue
        code = str(item.get("reason_code") or "")
        if code == "PENDING_VISUAL_VERIFICATION":
            count = max(count, int(item.get("detected_image_count") or 1))
        elif code == "TENDER_STAR_WARNINGS_OPEN":
            star_open = True
    for item in report.get("findings") or []:
        if not isinstance(item, Mapping):
            continue
        if item.get("probe_code") == "TENDER_STAR_WARNINGS_OPEN":
            star_open = True
        if item.get("probe_code") == "PENDING_VISUAL_VERIFICATION":
            detail = item.get("technical_detail")
            detected = detail.get("detected_image_count") if isinstance(detail, Mapping) else None
            count = max(count, int(detected or 1))
    return {"unverified_embedded_images": count, "tender_star_warnings_open": star_open}


def _ops_user_message(msg: str, field: str) -> str:
    if "json" in field.casefold() or "JSON" in msg or "contracts_json" in msg:
        return "读取的清单或参数不是可识别的格式，本次未处理；请检查文件是否为有效的 JSON 文件、内容是否完整后重试。"
    if ".docx" in msg or "ZIP" in msg or "XML" in msg or "docx" in field.casefold() or "word/document.xml" in msg:
        return "提供的 Word 文件已损坏、不是有效的 .docx 文件或内部结构不完整，本次无法读取内容；请用 Word 重新另存为标准 .docx 文件后再上传。"
    if "diff" in field.casefold() or "diff" in msg:
        return "两份文件的对比未能完成（输入文件无法读取或格式不符）；请确认两份 Word 文件均可正常打开且路径正确后重试。"
    return "文件路径不正确、文件不存在或格式不符合要求，本次未处理；请检查路径是否正确、文件是否存在且格式符合要求后重试。"


def _ops_err(msg: str, field: str) -> InvalidInputError:
    return InvalidInputError(msg, field=field, details={"user_message": _ops_user_message(msg, field)})


def _req(cond: object, msg: str, field: str) -> None:
    if not cond:
        raise _ops_err(msg, field)

def _check_path(raw: str | Path, field: str, suffix: str) -> Path:
    text = str(raw).strip()
    _req(bool(text) and "\x00" not in text and ".." not in re.split(r"[\\/]+", text), f"{field} 路径非法或含 .. 段", field)
    p = Path(text).expanduser()
    _req(not p.is_symlink() and p.is_file() and p.suffix.lower() == suffix, f"{field} 不存在、为符号链接或格式非 {suffix}: {p}", field)
    try:
        return p.resolve(strict=True)
    except OSError as exc:
        raise _ops_err(f"{field} 无法解析路径: {exc}", field=field) from exc

def _load_json(raw: Any, field: str) -> Any:
    if not isinstance(raw, (str, Path)):
        return raw
    try:
        return json.loads(_check_path(raw, field, ".json").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise _ops_err(f"{field} 不是合法 UTF-8 JSON：{exc}", field=field) from exc

def _compact(text: Any) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(text or ""))).casefold()

def _clean_val(text: Any) -> str:
    return str(text or "").strip().strip("。；;，,、 ").strip()

def _split_list(values: Sequence[str] | None) -> list[str]:
    return list(dict.fromkeys(p for item in values or () for p in (s.strip() for s in re.split(r"[,，]", str(item))) if p))

def _node_text(node: Any, skip_deleted: bool = True) -> str:
    tag = str(node.tag)
    if tag in {_W + "del", _W + "moveFrom"}:
        return "" if skip_deleted else "".join(str(t.text or "") for t in node.iter(_W + "delText"))
    if tag in {_W + "t", _W + "delText"}:
        return str(node.text or "") if (not skip_deleted or tag == _W + "t") else ""
    return " " if tag == _W + "tab" else "".join(_node_text(c, skip_deleted) for c in node)

def _heading_level(text: str, style: str, outline: str) -> int | None:
    t = text.strip()
    if not t or t in {"目录", "目 录"} or "toc" in style.casefold() or re.search(r"(?:\.{3,}|…{2,})", t):
        return None
    hm = re.match(r"^(?:heading|标题)\s*([1-9])$", style, re.I)
    if hm:
        return int(hm.group(1))
    if outline.isdigit():
        return min(9, int(outline) + 1)
    if len(t) > 48:
        return None
    m4 = re.match(r"^(\d+(?:\.\d+)+)\s+\S.{0,38}$", t)
    if m4 and not t.endswith("。"):
        return min(4, len(m4.group(1).split(".")))
    pats = [(r"^第[一二三四五六七八九十百\d]+章(?:\s+\S.*|[：:]\s*\S.*)?$", 1), (r"^第[一二三四五六七八九十百\d]+节(?:\s+\S.*|[：:]\s*\S.*)?$", 2), (r"^([一二三四五六七八九十]+|\d{1,2})[、.](?!\d)\s*[^，。；;]{1,30}$", 1)]
    return next((lv for pat, lv in pats if re.match(pat, t)), None)

def _iter_blocks(container: Any) -> Any:
    for child in container:
        local = str(child.tag).rsplit("}", 1)[-1]
        if local in {"p", "tbl"}:
            yield child
        elif local in {"sdt", "sdtContent", "customXml", "ins", "moveTo"}:
            yield from _iter_blocks(child)

def _parse_docx_bytes(data: bytes, label: str, field: str = "bid_docx") -> dict[str, Any]:
    """Parse DOCX bytes in true body order with comments/revisions/links/image counts."""
    if not zipfile.is_zipfile(io.BytesIO(data)):
        raise _ops_err(f"{field} 不是合法的 .docx ZIP 文件：{label}", field)
    forensic = submission_forensics(data)
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = set(zf.namelist())
            _req(not any(n.startswith("../") or n.startswith("/") for n in names), f"{field} ZIP 包含非法路径穿越项", field)
            _req("word/document.xml" in names, f"{field} 缺少 word/document.xml", field)
            root = SafeET.fromstring(zf.read("word/document.xml"))
            body = root.find(f"{_W}body")
            _req(body is not None, f"{field} 缺少文档正文 w:body", field)
            rels = {
                str(r.get("Id") or ""): str(r.get("Target") or "")
                for r in (
                    SafeET.fromstring(zf.read("word/_rels/document.xml.rels")).iter(f"{_REL}Relationship")
                    if "word/_rels/document.xml.rels" in names else ()
                )
                if r.get("TargetMode", "Internal") == "External" and str(r.get("Type") or "").endswith("/hyperlink")
            }
            cc_ids = {
                str(c.get(f"{_W}id") or "")
                for c in SafeET.fromstring(zf.read("word/comments.xml")).iter(f"{_W}comment")
            } if "word/comments.xml" in names else set()
    except (zipfile.BadZipFile, ET.ParseError, DefusedXmlException, OSError, ValueError) as exc:
        raise _ops_err(f"{field} 文档 XML 损坏无法解析：{exc}", field=field) from exc
    assert body is not None
    blocks, tables, all_ch, stack = [], [], [], {}
    cur_ch, rev_set = "未分章", {_W + t for t in ("ins", "del", "moveFrom", "moveTo")}
    ref_cids: set[str] = set()
    for el in _iter_blocks(body):
        rev_n = sum(1 for s in el.iter() if s.tag in rev_set)
        hrefs = [rels[str(h.get(f"{_R}id"))] for h in el.iter(f"{_W}hyperlink") if str(h.get(f"{_R}id")) in rels]
        ref_cids.update(str(c.get(f"{_W}id") or "") for c in el.iter(f"{_W}commentRangeStart"))
        ref_cids.update(str(c.get(f"{_W}id") or "") for c in el.iter(f"{_W}commentReference"))
        ref_cids.discard("")
        if str(el.tag) == f"{_W}p":
            b_cids = sorted(
                ({str(c.get(f"{_W}id") or "") for c in el.iter(f"{_W}commentRangeStart")}
                 | {str(c.get(f"{_W}id") or "") for c in el.iter(f"{_W}commentReference")}) - {""}
            )
            c_n = len(b_cids)
            text = _node_text(el, True).strip()
            ps, ol = el.find(f"{_W}pPr/{_W}pStyle"), el.find(f"{_W}pPr/{_W}outlineLvl")
            lv = _heading_level(
                text,
                str(ps.get(f"{_W}val") or "") if ps is not None else "",
                str(ol.get(f"{_W}val") or "") if ol is not None else "",
            )
            if lv is not None and text:
                stack = {**{k: v for k, v in stack.items() if k < lv}, lv: text}
                cur_ch = text if lv == 1 else cur_ch
                if lv == 1 and text not in all_ch:
                    all_ch.append(text)
            if text or rev_n or c_n:
                blocks.append({
                    "chapter": cur_ch,
                    "headings": " / ".join(stack.values()),
                    "location": f"段落{len(blocks) + 1}",
                    "text": text,
                    "comment_ids": b_cids,
                    "comment_count": c_n,
                    "rev_count": rev_n,
                    "hrefs": hrefs,
                })
        else:
            rows = [[_clean_val(_node_text(tc, True)) for tc in tr.findall(f"{_W}tc")] for tr in el.findall(f"{_W}tr")]
            lines = [" | ".join(c for i, c in enumerate(cells) if c and (i == 0 or c != cells[i - 1])) for cells in rows]
            for ri, (line, tr) in enumerate(zip(lines, el.findall(f"{_W}tr"), strict=False), 1):
                r_cids = sorted(
                    ({str(c.get(f"{_W}id") or "") for c in tr.iter(f"{_W}commentRangeStart")}
                     | {str(c.get(f"{_W}id") or "") for c in tr.iter(f"{_W}commentReference")}) - {""}
                )
                if line or rev_n or r_cids:
                    blocks.append({
                        "chapter": cur_ch,
                        "headings": " / ".join(stack.values()),
                        "location": f"表格行{ri}",
                        "text": line,
                        "comment_ids": r_cids,
                        "comment_count": len(r_cids),
                        "rev_count": rev_n,
                        "hrefs": hrefs,
                    })
            tables.extend([{"chapter": cur_ch, "headers": rows[0], "rows": rows[1:]}] if rows else [])
    all_cids = cc_ids | ref_cids
    imgs = sum(1 for b in root.iter(f"{_A}blip") if b.get(f"{_R}embed") or b.get(f"{_R}link"))
    imgs += sum(1 for v in root.iter(f"{_V}imagedata") if v.get(f"{_R}id"))
    return {
        "path": label,
        "blocks": blocks,
        "tables": tables,
        "all_chapters": all_ch,
        "comment_count": len(all_cids),
        "comment_refs": len(ref_cids),
        "unreferenced_comment_ids": sorted(cc_ids - ref_cids),
        "revision_count": sum(1 for s in body.iter() if s.tag in rev_set),
        "external_links": sorted({u for u in rels.values() if u.startswith(("http://", "https://"))}),
        "image_count": int(imgs),
        "submission_forensics": forensic,
    }


def _parse_docx(raw_path: str | Path, field: str = "bid_docx") -> dict[str, Any]:
    path = _check_path(raw_path, field, ".docx")
    return _parse_docx_bytes(path.read_bytes(), str(path), field)

def _block_vendor(block: Mapping[str, Any], vendors: Sequence[str]) -> str:
    hay = _compact(f"{block.get('chapter', '')} {block.get('headings', '')} {block.get('text', '')}")
    return next((v for v in vendors if _compact(v) and _compact(v) in hay), "")

def _chapter_matches(chapter: str, hint: str) -> bool:
    """Boundary-safe chapter match: numeric prefix 3.2 matches 3.2 HIS, never 3.20 PACS."""
    c_ch, c_hint = _compact(chapter), _compact(hint)
    if not c_ch or not c_hint:
        return False
    if c_ch == c_hint:
        return True
    m_ch = re.match(r"^(\d+(?:\.\d+)*)", c_ch)
    m_hint = re.match(r"^(\d+(?:\.\d+)*)", c_hint)
    if m_ch or m_hint:
        if not (m_ch and m_hint):
            return False
        na, nb = m_ch.group(1), m_hint.group(1)
        return na == nb or na.startswith(nb + ".") or nb.startswith(na + ".")
    return c_hint in c_ch or c_ch in c_hint


def _chap_ok(chapter: str, includes: Sequence[str]) -> bool:
    return not includes or any(_chapter_matches(chapter, r) for r in includes)

def _scope_blocks(doc: Mapping[str, Any], includes: Sequence[str], vendors: Sequence[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    kept, skipped = [], []
    for b in doc["blocks"]:
        hit = _block_vendor(b, vendors)
        reason = "excluded_vendor" if hit else ("chapter_not_included" if not _chap_ok(str(b["chapter"]), includes) else "")
        (skipped.append({"location": b["location"], "chapter": b["chapter"], "reason": reason, "vendor": hit}) if reason else kept.append(dict(b)))
    return kept, skipped

def _finding(rule: str, kind: str, sev: str, title: str, b: Mapping[str, Any], *, disq: bool, extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    quote = str(b.get("text") or b.get("location") or "")[:240]
    f :dict [str ,Any ]={"rule":rule ,"kind":kind ,"severity":sev ,"is_disqualifier":bool (disq ),"title":title ,"chapter":str (b .get ("chapter")or "全文"),"location":str (b .get ("location")or ""),"quote":quote ,"evidence":quote ,"source_quote":quote ,"risk":"交标合规或废标红线风险"if disq else "评审扣分、澄清或专业性质疑风险","impact":"可能导致否决投标/资格不符"if disq else "可能影响评分一致性或文件严肃性","fix":"按招标依据与交标规范核实原文并修订后复核"if disq else "核实对应段落并清理/统一口径后复核"}
    f.update(extra or {})
    f["id"] = f["finding_id"] = "F-" + hashlib.sha256(f"{rule}|{f['chapter']}|{f.get('token') or f.get('field') or ''}|{re.sub(r'\s+', '', quote)[:60]}".encode()).hexdigest()[:12]
    return f

def _local_findings(blocks: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out, seen_cids = [], set()
    for b in blocks:
        text = str(b["text"])
        toks, neg = list(dict.fromkeys(m.group(0) for m in _RESIDUE_RE.finditer(text))), ([] if _NEG_NOTE_RE.search(text) else list(dict.fromkeys(m.group(0) for m in _NEG_RE.finditer(text))))
        cands: list[tuple[bool, tuple[str, str, str, str, bool, dict[str, Any]]]] = [(b["rev_count"] > 0, ("TRACK_CHANGES_UNACCEPTED", "disqualify", "critical", "交标稿含未接受修订痕迹", True, {"revision_count": b["rev_count"], "fix": "在 Word 中接受或拒绝全部修订后保存"})), (bool(toks), ("INTERNAL_REVIEW_RESIDUE", "consistency_gap", "high", "正文残留 AI/内部审校或待补词", False, {"token": toks[0] if toks else "", "tokens": toks, "fix": "删除审校提醒并补齐正式投标表述"})), (bool(neg), ("NEGATIVE_DEVIATION", "disqualify", "critical", "存在负偏离或否定响应表述", True, {"token": neg[0] if neg else "", "tokens": neg, "fix": "对照招标要求核实并消除非授权负偏离"})), (bool(b["hrefs"]), ("EXTERNAL_HYPERLINK", "consistency_gap", "medium", "正文含外部超链接跳转", False, {"urls": list(b["hrefs"]), "fix": "交标前移除不必要的外部超链接"}))]
        out.extend(_finding(item[0], item[1], item[2], item[3], b, disq=item[4], extra=item[5]) for cond, item in cands if cond)
        for cid in b.get("comment_ids", []):
            cid_s = str(cid)
            if cid_s and cid_s not in seen_cids:
                seen_cids.add(cid_s)
                out.append(_finding("DOCX_COMMENTS_NONZERO", "disqualify", "critical", "交标稿残留 Word 批注", b, disq=True, extra={"comment_id": cid_s, "token": f"comment:{cid_s}", "comment_count": 1, "fix": "删除全部批注并清除批注引用"}))
    return out

def _first_key(item: Mapping[str, Any], keys: Sequence[str]) -> Any:
    return next((item[k] for k in keys if k in item and item[k] is not None), None)

def _tri_bool(v: Any) -> bool | None:
    if isinstance(v, (bool, int, float)):
        return bool(v)
    s = str(v or "").strip().casefold()
    neg, pos = any(t in s for t in ("未签", "未盖", "无签", "缺", "false", "否", "无")) or s in {"0", "n", "no"}, s in {"true", "1", "yes", "y", "是", "有", "盖章", "签章"} or "已签" in s or "已盖" in s
    return False if (s and neg) else (True if (s and pos) else None)

def _iso_date(v: Any) -> str:
    m = _DATE_RE.search(str(v or ""))
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat() if m else ""
    except ValueError:
        return ""

def _amount(v: Any) -> float | None:
    s = str(v).replace(",", "").replace("，", "").replace("¥", "").replace("￥", "").strip() if v is not None and not isinstance(v, bool) else ""
    m = re.search(r"\d+(?:\.\d+)?", s)
    return round(float(m.group(0)) * (10000.0 if "万" in s else 1.0), 2) if m else None

def _qualify(idx: int, it: Any, expected: str, min_d: str, max_d: str) -> dict[str, Any]:
    _req(isinstance(it, Mapping), f"contracts_json 第 {idx + 1} 项不是 JSON 对象", "contracts_json")
    assert isinstance(it, Mapping)
    c_no, party = _clean_val(_first_key(it, ("contract_no", "contract_id", "contractNo", "合同号", "合同编号", "编号"))), _clean_val(_first_key(it, ("party", "bidder", "entity", "主体", "签约主体", "合同主体", "乙方", "subject")))
    dt, amt = _iso_date(_first_key(it, ("date", "sign_date", "signDate", "签订日期", "签约日期", "日期", "合同日期"))), _amount(_first_key(it, ("amount", "contract_amount", "合同金额", "金额")))
    mat, signed = _clean_val(_first_key(it, ("subject_matter", "subjectMatter", "target", "标的", "合同标的", "标的名称", "项目名称", "scope", "title"))), _tri_bool(_first_key(it, ("signed", "sealed", "has_seal", "hasSeal", "是否签章", "签章", "已签章", "盖章")))
    subj_mm = (bool(expected and party and _compact(party) != _compact(expected)) or any(it.get(k) is True for k in ("subject_mismatch", "party_mismatch")) or any(it.get(k) is False for k in ("subject_match", "party_match")))
    dt_exp, miss_seal = bool(any(it.get(k) is True for k in ("expired", "date_expired", "out_of_range")) or (min_d and dt and dt < min_d) or (max_d and dt and dt > max_d)), signed is False
    dq = (["subject_mismatch"] if subj_mm else []) + (["date_expired"] if dt_exp else []) + (["missing_seal"] if miss_seal else [])
    ins = ([] if party else ["missing_party"]) + ([] if dt else ["missing_date"]) + ([] if (amt is not None and amt > 0) else ["missing_amount"]) + ([] if mat else ["missing_subject_matter"]) + ([] if signed is not None else ["signature_unverified"])
    status, reasons = ("disqualified", dq) if dq else (("insufficient_evidence", ins) if ins else ("qualified", []))
    return {"orig_index":idx ,"contract_no":c_no ,"party":party ,"date":dt ,"amount":amt ,"subject_matter":mat ,"signed":signed ,"status":status ,"qualified":status =="qualified","reasons":reasons ,"reason_codes":reasons ,"missing_seal":miss_seal ,"date_expired":dt_exp ,"subject_mismatch":subj_mm ,"missing_party":not party ,"insufficient_reasons":ins ,"evidence_fact_unchanged":True }

def _same_c(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    no = bool(a["contract_no"] and b["contract_no"] and _compact(a["contract_no"]) == _compact(b["contract_no"]))
    tri = bool(a["party"] and a["date"] and a["amount"] is not None and _compact(a["party"]) == _compact(b["party"]) and a["date"] == b["date"] and a["amount"] == b["amount"])
    return no or tri

def _audit_contracts(raw: Any, vendors: Sequence[str], default_subject: str) -> dict[str, Any]:
    raw = _load_json(raw, "contracts_json")
    min_d = max_d = ""
    if isinstance(raw, Mapping):
        items = raw.get("contracts") if isinstance(raw.get("contracts"), list) else raw.get("items")
        _req(isinstance(items, list), "contracts_json 对象须含 contracts 数组", "contracts_json")
        expected = str(_first_key(raw, ("expected_subject", "expected_party", "bidder")) or default_subject)
        min_d, max_d = _iso_date(_first_key(raw, ("min_date", "date_from", "since", "业绩起始日期"))), _iso_date(_first_key(raw, ("max_date", "date_to", "until", "业绩截止日期")))
    elif isinstance(raw, list):
        items, expected = raw, default_subject
    else:
        raise _ops_err("contracts_json 必须是合同数组或含 contracts 的对象", "contracts_json")
    assert isinstance(items, list)
    all_norm = [_qualify(i, it, expected, min_d, max_d) for i, it in enumerate(items)]
    norm = [c for c in all_norm if not any(_compact(v) in _compact(f"{c['party']} {c['subject_matter']}") for v in vendors if _compact(v))]
    groups: list[list[dict[str, Any]]] = []
    for c in norm:
        hit = next((g for g in groups if _same_c(g[0], c)), None)
        (groups.append([c]) if hit is None else hit.append(c))
    duplicates, checks = [], []
    for grp in groups:
        rep = grp[0]
        if len(grp) > 1:
            by_no = bool(rep["contract_no"] and all(x["contract_no"] and _compact(x["contract_no"]) == _compact(rep["contract_no"]) for x in grp[1:]))
            duplicates .append ({"contract_no":rep ["contract_no"],"party":rep ["party"],"date":rep ["date"],"amount":rep ["amount"],"count":len (grp ),"kept_index":rep ["orig_index"],"duplicate_indices":[x ["orig_index"]for x in grp [1 :]],"reason":"contract_no"if by_no else "party_date_amount"})
        checks.append({k: v for k, v in rep.items() if k != "orig_index"})
    counts = {s: sum(1 for c in checks if c["status"] == s) for s in ("qualified", "insufficient_evidence", "disqualified")}
    issues = {k: [c["contract_no"] or f"#{c['party']}" for c in checks if c[k]] for k in ("missing_seal", "date_expired", "subject_mismatch")}
    summary = {"input_count": len(items), "excluded_count": len(all_norm) - len(norm), "unique_count": len(checks), "duplicate_removed": len(norm) - len(checks), **counts}
    return {"checks": checks, "duplicates": duplicates, "summary": summary, "issues": issues}

def scoped_audit(bid_docx: str | Path, *, commercial_docx: str | Path | None = None, deviation_xlsx: str | Path | None = None,
                 contracts_json: Any = None, prev_findings: Any = None, include_chapters: Sequence[str] | None = None,
                 exclude_vendors: Sequence[str] | None = None, only_disqualifiers: bool = False, has_tender_basis: bool = True,
                 decision_ledger_out: str | Path | None = None) -> dict[str, Any]:
    """0-LLM 定向范围复审：交标取证、跨文件对账、业绩去重资格核验与六态处置（严格只读）。"""
    includes, vendors = _split_list(include_chapters), _split_list(exclude_vendors)
    bid = _parse_docx(bid_docx, "bid_docx")
    kept_bid, skipped = _scope_blocks(bid, includes, vendors)
    raw_findings = _local_findings(kept_bid)
    if bid["external_links"] and not includes:
        f =_finding ("EXTERNAL_HYPERLINK","consistency_gap","medium","文档含外部超链接",{"chapter":"全文","location":"外部超链接关系","text":f"共 {len (bid ['external_links'])} 个外部链接"},disq =False ,extra ={"urls":bid ["external_links"][:20 ],"fix":"交标前移除外部超链接"})
        raw_findings.extend([f] if not any(v in json.dumps(f, ensure_ascii=False) for v in vendors) else [])
    if bid["unreferenced_comment_ids"] and not includes:
        raw_findings.extend(_finding("DOCX_COMMENTS_NONZERO", "disqualify", "critical", "文档 comments.xml 存在批注", {"chapter": "全文", "location": "comments.xml", "text": f"comments.xml 含批注 comment_id={cid}"}, disq=True, extra={"comment_id": cid, "token": f"comment:{cid}", "comment_count": bid["comment_count"], "fix": "删除全部批注并清除批注引用"}) for cid in bid["unreferenced_comment_ids"])
    if not includes:
        shared_forensics = bid.get("submission_forensics") or {}
        signal_meta = {
            "IMAGE_CLIPPING": ("disqualify", "critical", "disqualify", "图片裁切异常或尺寸越界", True),
            "OLE_EMBEDDING": ("disqualify", "critical", "disqualify", "交标文件含 OLE 嵌入对象", True),
            "TRACKED_CHANGES_OR_COMMENTS": ("disqualify", "critical", "disqualify", "交标文件残留修订或批注", True),
            "EXTERNAL_LINK_OR_IMAGE": ("disqualify", "critical", "disqualify", "交标文件含外部链接或外链图片", True),
            "MISSING_VISUAL_CHECK": ("consistency_gap", "high", "unverified", "文档含图片或嵌入对象但缺少视觉核验", False),
        }
        for signal in shared_forensics.get("signals") or []:
            if not isinstance(signal, dict):
                continue
            rule = str(signal.get("rule") or "")
            meta = signal_meta.get(rule)
            if meta is None:
                continue
            kind, severity, group, title, disq = meta
            part, locator = str(signal.get("part") or ""), str(signal.get("locator") or "")
            detail = str(signal.get("detail") or title)
            raw_findings.append(_finding(rule, kind, severity, title, {"chapter": "交标取证", "location": f"{part} | {locator}", "text": detail}, disq=disq, extra={"part": part, "locator": locator, "blocking": bool(signal.get("blocking")), "report_group": group, "probe_code": rule, "part_location": f"{part}#{locator}", "fix": "校正/清理后重新交标体检" if disq else "完成视觉渲染回看核验或人工核对原件"}))
    sources, present = {"technical": _source_fields(bid, kept_bid, vendors, includes, skipped)}, ["technical"]
    if commercial_docx is not None:
        comm = _parse_docx(commercial_docx, "commercial_docx")
        kept_c, skip_c = _scope_blocks(comm, includes, vendors)
        skipped.extend(skip_c)
        sources["commercial"] = _source_fields(comm, kept_c, vendors, includes, skipped)
        present.append("commercial")
    if deviation_xlsx is not None:
        sources["deviation"] = _xlsx_fields(_check_path(deviation_xlsx, "deviation_xlsx", ".xlsx"), vendors, skipped)
        present.append("deviation")
    mismatches = [m for m in _reconcile(sources, present) if not any(_compact(v) in _compact(json.dumps(m["sources"], ensure_ascii=False)) for v in vendors if _compact(v))]
    raw_findings.extend(
        _finding(
            "CROSS_FILE_RECONCILIATION", m["kind"], m["severity"],
            f"跨文件{m['label']}{'无法判断' if m.get('status') == 'undetermined' else '不一致'}",
            {"chapter": "跨文件对账", "location": ",".join(m["sources"]), "text": m["detail"]},
            disq=m["is_disqualifier"],
            extra={
                "field": m["field"], "values_by_source": m["sources"],
                "device_key": m.get("device_key"), "status": m.get("status", "mismatch"),
                "determination": m.get("determination"),
                "fix": "统一技术稿、商务稿与偏离表对应字段口径；缺少设备键时按设备名称/序号补齐后复核",
            },
        )
        for m in mismatches
    )
    default_subj = sources["technical"]["bidder"][0] if len(sources["technical"]["bidder"]) == 1 else ""
    cb = _audit_contracts(contracts_json, vendors, default_subj) if contracts_json is not None else None
    for idx, c in enumerate(cb["checks"] if cb else []):
        if c["status"] != "qualified":
            disq, label = c["status"] == "disqualified", c["contract_no"] or f"第{idx + 1}件业绩"
            raw_findings.append(_finding("CONTRACT_DISQUALIFIED" if disq else "CONTRACT_INSUFFICIENT_EVIDENCE", "disqualify" if disq else "consistency_gap", "critical" if disq else "high", "合同业绩不具备资格" if disq else "合同业绩证据不足", {"chapter": "业绩合同核验", "location": f"合同{label}", "text": f"合同 {label} 主体 {c['party']} 标的 {c['subject_matter']}"}, disq=disq, extra={"contract_no": c["contract_no"], "token": c["contract_no"] or None, "reason_codes": c["reasons"], "fix": "更换符合要求且签章齐全的真实合同业绩或补齐证明原件"}))
    findings, inc_ch = [f for f in raw_findings if not (only_disqualifiers and not f["is_disqualifier"])], [ch for ch in bid["all_chapters"] if _chap_ok(ch, includes)] or ([] if includes else (["未分章"] if bid["blocks"] else []))
    exc_ch, notes = [ch for ch in bid["all_chapters"] if ch not in inc_ch], ((only_disqualifiers, "非废标项检查（--only-disqualifiers 仅查废标红线项）"), (not has_tender_basis, "招标要求符合性（--no-tender-basis：只有成稿无招标依据，仅查稿件自身问题）"), (bid["image_count"] > 0, "内嵌图片视觉核验（0-LLM 未看图）"))
    unreviewed = list(vendors) + exc_ch + [i for i in includes if not any(_compact(i) in _compact(ch) or _compact(ch) in _compact(i) for ch in bid["all_chapters"])] + [msg for cond, msg in notes if cond]
    sb ={"included_chapters":inc_ch ,"excluded_chapters":exc_ch ,"excluded_vendors":vendors ,"only_disqualifiers":bool (only_disqualifiers ),"unreviewed_scope":unreviewed ,"whole_book_pass_allowed":False ,"has_tender_basis":bool (has_tender_basis ),"tender_basis_available":bool (has_tender_basis ),"unreviewed_details":skipped ,"statement":"本次仅为限定范围 0-LLM 定向复审；未审范围明确列示，绝不据此宣称整本合格或符合招标要求。"}
    anomalies = [
        {
            "code": f["rule"],
            "severity": "blocking" if f["is_disqualifier"] else "warning",
            "evidence": f"{f['title']} @ {f['location']}",
            "auto_fixable": False,
            "user_message": (
                f"{f['title']}（位于 {f['chapter']} {f['location']}）。"
                f"{f.get('impact') or '可能影响交标合规性'}；建议：{f.get('fix') or '请人工核对原文并修订'}。"
            ),
        }
        for f in findings
    ]
    disp = _dispositions(findings, prev_findings, vendors, includes, bool(only_disqualifiers), present + (["contracts"] if contracts_json is not None else []))
    if decision_ledger_out is not None:
        disp["decision_ledger_path"] = str(save_decision_ledger(decision_ledger_out, disp))
    submission_forensics_payload = bid.get("submission_forensics") or {}
    forensic_verdict = str(submission_forensics_payload.get("verdict") or "unverified")
    return { "ok": True, "kind": "review_scoped_audit", "state": "completed", "llm_calls": 0, "bid_docx": bid["path"], "scope_boundary": sb, "included_chapters": inc_ch, "unreviewed_scope": unreviewed, "whole_book_pass_allowed": False, "tender_basis_available": bool(has_tender_basis), "compliance_claim_allowed": False, "findings": findings, "finding_count": len(findings), "forensic": {"comment_count": bid["comment_count"], "comment_refs": bid["comment_refs"], "revision_count": bid["revision_count"], "external_links": bid["external_links"], "verdict": forensic_verdict, "signals": submission_forensics_payload.get("signals") or []}, "submission_forensics": submission_forensics_payload, "forensic_verdict": forensic_verdict, "image_audit": {"embedded_image_count": int(bid["image_count"]), "status": "unverified", "note": "尚未进行视觉核验"}, "reconciliation_mismatches": mismatches, "contract_checks": cb["checks"] if cb else [], "duplicate_contracts": cb["duplicates"] if cb else [], "contract_summary": cb["summary"] if cb else {"input_count": 0, "unique_count": 0, "qualified": 0, "insufficient_evidence": 0, "disqualified": 0}, "contract_issues": cb["issues"] if cb else {"missing_seal": [], "date_expired": [], "subject_mismatch": []}, "dispositions": disp, "evidence_fact_unchanged": True, "anomalies": anomalies, }

@dataclass
class _DiffInput:
    structured_blocks: list[Any]
    revision_ledger: list[dict[str, Any]]

def diff_docx(old_docx: str | Path, new_docx: str | Path) -> dict[str, Any]:
    """0-LLM 结构化版本差异（复用 review_graph.structured_diff，只读不落地）。"""
    from core.services.parsing.hub import DocumentHub
    from core.services.workbench.review_graph.structured_diff import structured_diff
    old_p, new_p = _check_path(old_docx, "old", ".docx"), _check_path(new_docx, "new", ".docx")
    for p, fld in ((old_p, "old"), (new_p, "new")):
        _req(zipfile.is_zipfile(p), f"{fld} 不是合法的 .docx 文件：{p.name}", fld)
        try:
            with zipfile.ZipFile(p) as zf:
                _req("word/document.xml" in zf.namelist(), f"{fld} 缺少 word/document.xml", fld)
                SafeET.fromstring(zf.read("word/document.xml"))
        except (zipfile.BadZipFile, ET.ParseError, DefusedXmlException, OSError) as exc:
            raise _ops_err(f"{fld} docx 结构损坏：{exc}", fld) from exc
    parsed: dict[str, Any] = {}
    for p, fld in ((old_p, "old"), (new_p, "new")):
        try:
            parsed[fld] = DocumentHub().parse_document(p.read_bytes(), filename=p.name, source_doc_id=p.stem)
        except Exception as exc:
            raise _ops_err(f"{fld} 输入 docx 无法解析：{exc}", fld) from exc
    c_old, c_new = parsed["old"], parsed["new"]
    def shim(canon: Any) -> _DiffInput:
        sblocks = [SimpleNamespace(kind="table", text="", headers=list(getattr(b, "headers", ()) or ()), rows=[list(r[2] if isinstance(r, tuple) and len(r) > 2 else r) for r in (getattr(b, "rows", ()) or ())], locator=str(getattr(b, "locator", "") or ""))
                   if str(getattr(b, "kind", "")) == "table" else SimpleNamespace(kind=str(getattr(b, "kind", "")), text=str(getattr(b, "text", "") or "")) for b in canon.structured_blocks]
        return _DiffInput(sblocks, list(getattr(canon, "revision_ledger", None) or []))
    s_old, s_new = shim(c_old), shim(c_new)
    try:
        base = structured_diff(s_old, s_new)
    except InvalidInputError:
        raise
    except Exception as exc:
        raise _ops_err(f"diff 对比失败：{exc}", "diff") from exc
    if not isinstance(base, Mapping):
        raise _ops_err("diff 对比未返回结构化结果", "diff")
    base_ok = bool(base.get("ok", True))
    changes = base.get("changes") or []
    numeric_changes = [n for n in ({"clause_key": ch.get("clause_key"), "kind": "clause", "before_values": [m.group(0).strip() for m in _NUM_RE.finditer(str(ch.get("before") or ""))], "after_values": [m.group(0).strip() for m in _NUM_RE.finditer(str(ch.get("after") or ""))], "before": ch.get("before"), "after": ch.get("after")} for ch in changes if ch.get("kind") == "modified") if n["before_values"] != n["after_values"]]
    numeric_changes += [{"clause_key": tc.get("key"), "kind": "table_row", "before_values": tc.get("before"), "after_values": tc.get("after"), "before": tc.get("before"), "after": tc.get("after")}
                        for tc in base.get("table_changes") or [] if tc.get("kind") == "row_modified"]
    row_diff = []
    for tc in (base.get("table_changes") or []):
        item = {"kind": tc.get("kind"), "key": tc.get("key")}
        if "before" in tc:
            item["before"] = tc["before"]
        if "after" in tc:
            item["after"] = tc["after"]
        row_diff.append(item)
    old_h, new_h = ([str(getattr(b, "text", "") or "").strip() for b in c.structured_blocks if str(getattr(b, "kind", "")) == "heading" and str(getattr(b, "text", "") or "").strip()] for c in (c_old, c_new))
    ch_changes = [{"kind": k, "type": "chapter", "chapter": t, "before": t if k == "removed" else "", "after": "" if k == "removed" else t} for k, src, oth in (("removed", old_h, new_h), ("added", new_h, old_h)) for t in src if t not in oth]
    return {
        "ok": base_ok, "kind": "review_diff", "state": "completed", "llm_calls": 0, "read_only": True, "old": str(old_p), "new": str(new_p), "changes": changes,
        "added_clauses": [c for c in changes if c.get("kind") == "added"], "removed_clauses": [c for c in changes if c.get("kind") == "removed"], "modified_clauses": [c for c in changes if c.get("kind") == "modified"],
        "chapter_changes": ch_changes, "headings": {"old": old_h, "new": new_h}, "numeric_changes": numeric_changes, "table_changes": base.get("table_changes") or [], "row_differences": row_diff,
        "hidden_negative_deviations": base.get("hidden_negative_deviations") or [], "anomalies": base.get("anomalies") or [], "summary": base.get("summary") or {}, "has_unaccepted_track_changes": bool((base.get("summary") or {}).get("has_unaccepted_track_changes")),
    }
