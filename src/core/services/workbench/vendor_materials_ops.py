"""阶段 2 切片 2：B3 材料批次分层核验（audit-batch）与 B4 函件原表批填（fill-letters），纯确定性 0-LLM。"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import io
import json
import os
import re
import shutil
import tempfile
import unicodedata
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from docx import Document
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph

from core.errors import DomainError, InvalidInputError
from core.storage.platform import windows_sqlite

MATERIAL_EXTS = frozenset({".doc", ".docx", ".xls", ".pdf", ".txt", ".md", ".markdown", ".csv"})
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
CATEGORIES = ("renamed_duplicate", "exact_duplicate", "replaced_version", "new_item")
LAYERS = ("reusable_generic", "bidder_bound", "brand_bound", "project_bound", "lot_bound")
_T = r"([^\s，。；:]{1,40})"
_HF = ("header", "first_page_header", "even_page_header", "footer", "first_page_footer", "even_page_footer")
_RE_BID = re.compile(r"授权函|授权书|授权委托|售后.{0,4}承诺|服务承诺|承诺函|人员业绩|业绩证明|合同业绩")
_RE_GEN = re.compile(r"彩页|白皮书|宣传册|产品手册|brochure|datasheet|规格书|参数表|通用认证", re.I)
_RE_BRD = re.compile(r"品牌|商标|检测报告|认证证书|资质证书|测试报告")
_RE_COMP = re.compile(r"[一-龥A-Za-z0-9]{1,26}(?:股份有限公司|有限公司|公司|集团|研究院)")
_RE_SUF = re.compile(r"股份有限公司|有限公司|公司|集团|研究院|采购中心|中心|单位")
_RE_BLBL = re.compile(r"(?:投标人|投标单位|投标主体|被授权人|供应商)\s*(?:名称)?\s*[:：是为]\s*" + _T)
_RE_ZAUTH = re.compile(r"兹授权\s*[:：]?\s*([^\s，。；:\n]{2,40}?)(?=\s*(?:为|作为|参与|在|投标|$))", re.M)
_RE_EXCL = re.compile(r"(?:仅限|仅供|专属于)\s*([^\s，。；:]{2,28}?(?:公司|集团))\s*(?:投标|使用|$)", re.M)
_RE_TEN = re.compile(r"(?:招标人|采购人|建设单位|招标单位)\s*(?:名称)?\s*[:：为]\s*" + _T)
_RE_ZHI = re.compile(r"^\s*致\s*[:：]\s*([^\s，。；:\n]{2,40})", re.M)
_RE_ZB = re.compile(r"(?m)(?:^|\s)致(?![\s:：])([^\s，。；:：\n]{1,12})")
_RE_VEN = re.compile(r"(?:制造商|生产厂家|原厂|授权方|出具单位)\s*(?:名称)?\s*[:：为]\s*" + _T)
_RE_BRAND = re.compile(r"(?:适用|指定|投标)?品牌(?:名称)?\s*[:：为]\s*([A-Za-z0-9一-龥\-_.]{1,30})")
_NON_ENT = frozenset(("用于", "本项", "本次", "投标", "项目", "材料", "使用", "贵公司", "贵单位"))
_BRAND_GROUPS = ("华为|huawei", "h3c|华三|新华三", "思科|cisco", "锐捷|ruijie", "中兴|zte", "浪潮|inspur", "深信服|sangfor")
_BRAND_ALIAS = {a: g.split("|")[0] for g in _BRAND_GROUPS for a in g.split("|")}
_BRAND_TOKENS = {g.split("|")[0]: tuple(g.split("|")) for g in _BRAND_GROUPS}
_RE_PCODE = re.compile(r"(?:项目编号|招标编号|采购编号|项目代码)\s*[:：是为]\s*([A-Za-z0-9][A-Za-z0-9_\-/.]{2,39})")
_RE_LOT = re.compile(
    r"LOT[-_ ]?(\d+)|(?:标段|标包|包件|分包)\s*[:：是为]?\s*第?\s*([0-9]+|[一二三四五六七八九十]{1,3})"
    r"|第\s*([0-9]+|[一二三四五六七八九十]{1,3})\s*(?:标段|标包|包件|包|分包)|(?<![A-Za-z])包\s*(\d+)"
)
_RE_MFR = re.compile(r"(?:制造商|生产厂家|生产厂商|原厂|授权方|出具单位|出具方)\s*(?:名称)?\s*[:：为]\s*([^\s，。；:：\n]{2,40})")
_RE_INC_PRE = re.compile(r"(?:现有品牌|原有品牌|现有|原有|兼容|利旧|存量|在用|既有|原|旧)\s*$")
_CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_AL = ("project_name|项目名称", "project_code|项目编号", "bidder_name|投标人|投标人名称")
_AL += ("tenderer_name|招标人|招标人名称|采购人", "bid_date|投标日期", "validity_period|有效期|投标有效期", "product_name|产品名称")
_FA = {a.casefold(): r.split("|")[0] for r in _AL for a in r.split("|")}
_AL_GROUP = {r.split("|")[0]: tuple(r.split("|")) for r in _AL}

_PH = re.compile(r"\{\{\s*([^{}]{1,60}?)\s*\}\}|【\s*([^【】\n]{1,40}?)\s*】|<\s*([^<>\n]{1,40}?)\s*>")
_RE_TODO = re.compile(r"<\s*待填[：:]\s*([^<>\n]+?)\s*>")
_WAIT_FILL_RE = re.compile(r"^待(?:填|补充)\s*[:：]\s*")
_SIG_LINE = re.compile(r"(?:签字|签章|盖章|公章|签名)\s*[）)]?\s*[:：]\s*([^：:\n]*)$")
_SIGT = re.compile(r"签字|签章|盖章|公章|签名|seal", re.I)
_SIGP = re.compile(r"(?:签字|签章|盖章|公章|签名)\s*[）)]?\s*[:：]?\s*$")
_SIGL = re.compile(r"(?:法定代表人|授权代表)\s*[（(]\s*(?:签字|签章)\s*[）)]\s*[:：]\s*$")
_SIGW = re.compile(r"盖章|签章|签字")
_SIGLN = re.compile(r"[^。\n：:]{0,20}[（(](?:盖章|签字|签章)[）)]")
_FISH = re.compile(r"名称|编号|日期|有效期|型号|期限|代码|电话|金额|数量|品牌|厂家")


def _cpath(raw: str | Path, field: str, *, is_dir: bool = False, exts: frozenset[str] | None = None) -> Path:
    t = str(raw).strip()
    if not t or "\x00" in t or ".." in re.split(r"[\\/]+", t):
        raise InvalidInputError(f"{field} 路径非法或含 ..", field=field)
    p = Path(t).expanduser()
    ok = p.is_dir() if is_dir else (p.is_file() and (exts is None or p.suffix.lower() in exts))
    if not ok or p.is_symlink():
        raise InvalidInputError(f"{field} 不存在或为符号链接: {p}", field=field)
    return p.resolve(strict=True)


def _is_ole2(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(8) == _OLE2_MAGIC
    except OSError:
        return False


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)), "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _cmp(s: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s or ""))


def _bkey(stem: str) -> str:
    s = unicodedata.normalize("NFKC", stem).casefold()
    s = re.sub(r"20\d{6}|新版|旧版|最终版|副本|(?<![a-z0-9])v\d+(?:\.\d+)*|v\d+(?:\.\d+)*$", " ", s)
    s = re.sub(r"\d+\s*$", " ", s)
    return re.sub(r"[\W_]+", "", s)


def _scan(root: Path) -> list[Path]:
    fs: list[Path] = []
    for dp, dns, fns in os.walk(root, followlinks=False):
        dns[:] = [d for d in dns if not d.startswith(".") and not (Path(dp) / d).is_symlink()]
        fs += [
            Path(dp) / fn
            for fn in fns
            if not fn.startswith(".")
            and not (Path(dp) / fn).is_symlink()
            and (Path(dp) / fn).suffix.lower() in MATERIAL_EXTS
        ]
    return sorted(fs, key=lambda p: p.name)


def _read_mat(path: Path) -> tuple[str, str, list[dict[str, str]]]:
    sfx, lines, metas = path.suffix.lower(), [], []
    if sfx in {".doc", ".xls"} or _is_ole2(path):
        raise ValueError("OLE2 binary document is not directly readable")
    if sfx == ".docx":
        doc = Document(str(path))
        lines = []
        for i, p in enumerate(doc.paragraphs, 1):
            if p.text and p.text.strip():
                lines.append({"loc": f"段{i}", "text": p.text.strip()})
        for ti, tb in enumerate(doc.tables, 1):
            for ri, row in enumerate(tb.rows, 1):
                cs = list(dict.fromkeys((c.text or "").strip() for c in row.cells if (c.text or "").strip()))
                if cs:
                    lines.append({"loc": f"表{ti}行{ri}", "text": " | ".join(cs)})
        for si, sec in enumerate(doc.sections, 1):
            for a in _HF:
                hf = getattr(sec, a, None)
                if hf is not None and not hf.is_linked_to_previous:
                    ps = [Paragraph(el, hf).text.strip() for el in hf._element.iter(qn("w:p"))]
                    lines += [{"loc": f"眉脚{si}", "text": t} for t in ps if t]
        cp = doc.core_properties
        metas = [str(v) for v in (cp.author, cp.title, cp.subject, cp.comments) if v]
    elif sfx == ".pdf":
        from core.services.parsing.pdf_utils import PdfReader

        r = PdfReader(str(path))
        for pno, pg in enumerate(r.pages, 1):
            lines += [
                {"loc": f"页{pno}", "text": ln.strip()} for ln in (pg.extract_text() or "").splitlines() if ln.strip()
            ]
        metas = [str(v) for v in r.metadata.values() if v] if r.metadata else []
    elif sfx in {".txt", ".md", ".markdown", ".csv"}:
        txt = _dec_text(path.read_bytes())
        lines = [{"loc": f"行{i}", "text": ln.strip()} for i, ln in enumerate(txt.splitlines(), 1) if ln.strip()]
    return "\n".join(x["text"] for x in lines), "\n".join(metas), lines


def _dec_text(raw: bytes) -> str:
    for enc in ("utf-8-sig", "gb18030"):
        try:
            txt = raw.decode(enc)
        except UnicodeDecodeError:
            continue
        bad = sum(1 for ch in txt if ch not in "\t\n\r\f\v" and unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Co", "Cn"})
        if "\x00" not in txt and "\ufffd" not in txt and (not txt or bad / len(txt) <= 0.05):
            return txt
        break
    raise ValueError("TEXT_UNREADABLE")


def _cent(raw: str) -> str:
    v = unicodedata.normalize("NFKC", raw or "").strip(" \t：:，,。；、（）()")
    m = _RE_SUF.search(v)
    v = (v[: m.end()] if m else v).strip(" ：:，,。；、")
    return "" if v in _NON_ENT or v.startswith("用于") else v


def _sames(a: str, b: str) -> bool:
    na, nb = _cmp(a).casefold(), _cmp(b).casefold()
    return bool(na and nb) and (na == nb or (len(na) >= 3 and na in nb) or (len(nb) >= 3 and nb in na))


def _vals(text: str, rx: re.Pattern[str]) -> list[str]:
    out: list[str] = []
    for m in rx.finditer(text):
        v = _cent(m.group(1))
        if v and v not in out:
            out.append(v)
    return out


def _layer(stem: str, meta: str, body: str) -> str:
    np_, hd = f"{stem} {meta[:100]}", body[:300]
    if _RE_BID.search(np_) or _RE_BID.search(hd):
        return "bidder_bound"
    if _RE_GEN.search(np_) or "通用" in stem:
        return "reusable_generic"
    if _RE_BRD.search(np_) or _RE_BRAND.search(body):
        return "brand_bound"
    return "bidder_bound" if re.search(r"投标人[:：]", hd) else "reusable_generic"


def _bconf(scan: str, name: str, layer: str, cb: str) -> list[str]:
    if not cb:
        return []
    allow = _vals(scan, _RE_TEN) + _vals(scan, _RE_ZHI) + _vals(scan, _RE_VEN)
    cands = _vals(scan, _RE_BLBL) + _vals(scan, _RE_ZAUTH) + _vals(scan, _RE_EXCL)
    if layer == "bidder_bound":
        cands += _vals(scan, _RE_ZB)
        for ln in (name + "\n" + scan).splitlines():
            ctx = ln == name or bool(re.search(r"投标人|业绩|被授权", ln) and not re.search(r"盖章|原厂", ln))
            for m in _RE_COMP.finditer(ln) if ctx else ():
                v = _cent(m.group(0))
                if v and v not in cands:
                    cands.append(v)
    out: list[str] = []
    for v in cands:
        if not _sames(v, cb) and not any(_sames(v, a) for a in allow) and v not in out:
            out.append(v)
    return out


def _cnum(raw: str) -> int | None:
    if raw.isdigit():
        return int(raw)
    if raw in _CN_NUM:
        return _CN_NUM[raw]
    if raw == "十":
        return 10
    if raw.startswith("十") and raw[1:] in _CN_NUM:
        return 10 + _CN_NUM[raw[1:]]
    if "十" in raw and len(raw) == 3 and raw[0] in _CN_NUM and raw[2] in _CN_NUM:
        return _CN_NUM[raw[0]] * 10 + _CN_NUM[raw[2]]
    return None


def _lot_nums(text: str) -> set[int]:
    out: set[int] = set()
    for m in _RE_LOT.finditer(text or ""):
        raw = next((g for g in m.groups() if g is not None), "")
        n = _cnum(raw)
        if n is not None:
            out.add(n)
    return out


def _brand_key(name: str) -> str:
    nb = _cmp(name).casefold()
    if nb in _BRAND_ALIAS:
        return _BRAND_ALIAS[nb]
    for key, toks in _BRAND_TOKENS.items():
        if any(t in nb for t in toks):
            return key
    return nb


def _brand_matches(found: str, cb: str) -> bool:
    ta, tb = _cmp(found).casefold(), _cmp(cb).casefold()
    if not ta or not tb:
        return True
    if _brand_key(found) == _brand_key(cb):
        return True
    return ta in tb or (len(tb) >= 2 and tb in ta)


def _incumbent_before(text: str, pos: int) -> bool:
    bef = re.sub(r"\s+", "", text[max(0, pos - 12) : pos])
    return bool(_RE_INC_PRE.search(bef))


def _brconf(text: str, cb: str) -> list[str]:
    out: list[str] = []

    def _add(raw: str) -> None:
        tok = _cent(raw) or re.split(r"[（(]", raw)[0].strip(" ：:，,。；、")
        if tok and not _brand_matches(tok, cb) and tok not in out:
            out.append(tok)

    if not cb:
        return out
    for m in _RE_BRAND.finditer(text):
        pbrand = m.start() + m.group(0).index("品牌")
        if _incumbent_before(text, pbrand):
            continue
        tok = re.sub(r"品牌$", "", m.group(1)) or m.group(1)
        if not _brand_matches(tok, cb) and tok not in out:
            out.append(tok)
    for m in _RE_MFR.finditer(text):
        le = text.find("\n", m.end())
        ln = text[text.rfind("\n", 0, m.start()) + 1 : le if le != -1 else len(text)]
        if re.search(r"现有品牌|原有品牌|利旧|存量|在用", ln):
            continue
        _add(m.group(1))
    return out


def _pcodes(text: str) -> list[str]:
    out: list[str] = []
    for m in _RE_PCODE.finditer(text or ""):
        v = m.group(1).rstrip("。.，,；;")
        if v and v not in out:
            out.append(v)
    return out


def _code_eq(a: str, b: str) -> bool:
    ta, tb = _cmp(a).casefold(), _cmp(b).casefold()
    return bool(ta and tb) and (ta == tb or (len(tb) >= 4 and tb in ta) or (len(ta) >= 4 and ta in tb))


def _version_hint(stem: str) -> str:
    s = unicodedata.normalize("NFKC", stem or "")
    if m := re.search(r"[Vv](\d+(?:\.\d+)*)", s):
        return f"V{m.group(1)}"
    if m := re.search(r"20\d{6}", s):
        return m.group(0)
    return next((k for k in ("新版", "旧版", "最终版", "副本", "定稿", "终稿") if k in s), "")


def _issue_msg(issue: str) -> str:
    if issue == "SCANNED_PDF_NO_TEXT":
        return "扫描 PDF 无文本层，无法核验主体/品牌/标段内容，需 OCR 识别或重传带文本层 PDF"
    if issue == "OLE2_UNREADABLE":
        return "旧版 OLE2 二进制（.doc/.xls）或伪装 OLE2 文档，无法直读核验，请转换重传为标准 .docx/.xlsx 或 OCR 识别"
    return "文件损坏、不可读或无有效文本内容，无法核验，请重传可读文件或先 OCR 识别"


def _classify(r: dict[str, Any], ex: list[dict[str, Any]], bl: Any, cb: str, cbr: str, cpc: str = "", clot: str = "") -> dict[str, Any]:
    issue, old, asset_amb, sug_cat, amb_names = str(r.get("read_issue") or ""), None, False, "", []
    cat = "exact_duplicate"
    if not issue:
        old = next((e for e in ex if e["nn"] == r["nn"] and e["sha"] == r["sha"]), None)
        if old is None:
            sh = [e for e in ex if r["sha"] and e["sha"] == r["sha"]]
            pool = [e for e in ex if r["bk"] and e["bk"] == r["bk"]]
            if sh:
                cat, old = "renamed_duplicate", sh[0]
            elif pool and len({e["sha"] for e in pool}) > 1:
                asset_amb, sug_cat = True, "replaced_version"
                amb_names = sorted({str(e["name"]) for e in pool})
            elif pool:
                cat, old = "replaced_version", pool[0]
            else:
                cat = "new_item"
    base_layer = _layer(r["stem"], r["meta"], r["text"])
    scan = f"{r['name']}\n{r['meta']}\n{r['text']}"
    bc, brc = _bconf(scan, r["name"], base_layer, cb), _brconf(scan, cbr)
    unb = base_layer == "bidder_bound" and bool(cb) and _cmp(cb).casefold() not in _cmp(r["text"]).casefold()
    pcodes, llots = _pcodes(r["text"]), _lot_nums(r["text"])
    p_bad = bool(cpc and pcodes and not any(_code_eq(p, cpc) for p in pcodes))
    cl_nums = _lot_nums(clot)
    l_bad = bool(clot and llots and cl_nums and not (llots & cl_nums))
    layer = base_layer
    if p_bad or (pcodes and not l_bad):
        layer = "project_bound"
    elif l_bad or llots:
        layer = "lot_bound"
    must, oname = (False if issue else bool(bc or brc or unb or p_bad or l_bad)), str(old["name"]) if old else ""
    rs = [f"主体冲突(当前{cb}):{'、'.join(bc)}"] if bc and not issue else []
    rs += [f"品牌冲突(当前{cbr}):{'、'.join(brc)}"] if brc else []
    rs += [f"未命中当前投标人({cb})"] if unb and not issue else []
    rs += [f"项目编号跨项目冲突(当前{cpc}):{'、'.join(pcodes)}"] if p_bad else []
    rs += [f"标段/包件跨标段冲突(当前{clot}):{'、'.join(str(n) for n in sorted(llots))}"] if l_bad else []
    refs = []
    if cat == "replaced_version" and old and bl and not (issue or asset_amb):
        for b in bl:
            if oname.lower() in b["text"].lower() and not any(x["location"] == b["loc"] for x in refs):
                refs.append({"type": "filename", "location": b["loc"], "match": oname})
        fb, newc = _cmp("\n".join(x["text"] for x in bl)), _cmp(r["text"])
        for ln in old["lines"]:
            lc = _cmp(ln["text"])
            if len(lc) >= 10 and lc in fb and lc not in newc:
                refs.append({"type": "content", "location": "全文", "match": ln["text"][:60]})
                break
    it: dict[str, Any] = {"category": cat, "change_type": cat, "new_name": r["name"], "old_name": oname, "name": r["name"],
                          "version_hint": _version_hint(r["stem"]), "read_issue": issue, "asset_ambiguous": asset_amb,
                          "ambiguous_candidates": amb_names, "suggested_category": sug_cat or cat,
                          "binding": layer, "reuse_layer": layer, "layer": layer, "is_duplicate": cat in {"exact_duplicate", "renamed_duplicate"},
                          "must_reissue": must, "forbidden_cross_use": must, "reuse_verdict": "must_reissue" if must else layer,
                          "reason": "；".join(rs) or "无冲突", "reasons": rs, "bid_references": refs, "referenced_in_bid": bool(refs)}
    if issue or asset_amb:
        msg = (_issue_msg(issue) if issue else
               f"同名/同基名已有资产存在多个内容版本（{'、'.join(amb_names)}），存在资产歧义，拒绝自动默认取首个，请人工指定基准版本")
        it.update({"suggested_layer": layer, "category": "pending_review", "change_type": "pending_review",
                   "binding": "pending_review", "reuse_layer": "pending_review", "layer": "pending_review", "old_name": "",
                   "is_duplicate": False, "pending_review": True, "must_reissue": False, "reuse_verdict": "pending_review",
                   "review_status": "pending_review", "quality_gate": "warn", "can_reuse": False,
                   "forbidden_cross_use": True, "referenced_in_bid": False})
        it["reasons"] = [msg] if issue else [*rs, msg]
        it["reason"] = "；".join(it["reasons"])
        it["next_actions"] = [{"action": "ocr_or_reupload" if issue else "resolve_asset_ambiguity", "reason": msg}]
    else:
        it.update({"pending_review": False, "can_reuse": not must, "quality_gate": "warn" if must else "pass"})
    return it


def audit_materials_batch(
    *, incoming_dir: str | Path, existing_dir: str | Path | None = None, bid_docx: str | Path | None = None,
    current_bidder: str | None = None, current_brand: str | None = None, current_project_code: str | None = None,
    current_lot: str | None = None,
) -> dict[str, Any]:
    """B3 核验：严格只读 0-LLM；不可读/OLE2/扫描件单列 pending_review 并告警，绝不混入有效分类。"""
    ir = _cpath(incoming_dir, "incoming_dir", is_dir=True)
    er = _cpath(existing_dir, "existing_dir", is_dir=True) if existing_dir is not None else None
    bp = _cpath(bid_docx, "bid_docx", exts=frozenset({".docx"})) if bid_docx is not None else None
    ifs, efs = _scan(ir), (_scan(er) if er is not None else [])
    if not ifs:
        raise InvalidInputError("incoming-dir 为空或无支持格式文件", field="incoming_dir")
    bad: list[str] = []
    pools: list[list[dict[str, Any]]] = []
    unread_recs: list[dict[str, Any]] = []
    for label, paths in (("in", ifs), ("ex", efs)):
        recs: list[dict[str, Any]] = []
        for fp in paths:
            sfx, issue, err_type, sha = fp.suffix.lower(), "", "", ""
            try:
                if sfx in {".doc", ".xls"} or _is_ole2(fp):
                    raise ValueError("OLE2_UNREADABLE")
                body, meta, lines = _read_mat(fp)
                sha = _sha(fp)
                if not body.strip():
                    issue = "SCANNED_PDF_NO_TEXT" if sfx == ".pdf" else "EMPTY_TEXT"
            except Exception as exc:
                body, meta, lines, sha = "", "", [], ""
                issue = "OLE2_UNREADABLE" if (sfx in {".doc", ".xls"} or _is_ole2(fp)) else "UNREADABLE_FILE"
                err_type = type(exc).__name__
            if issue:
                bad.append(f"{label}:{fp.name}:{issue}")
                unread_recs.append({"name": fp.name, "new_name": fp.name, "label": label,
                                    "scope": "incoming" if label == "in" else "existing", "issue": issue, "issue_code": issue,
                                    "error_type": err_type, "category": "pending_review", "pending_review": True,
                                    "can_reuse": False, "reason": _issue_msg(issue)})
            r: dict[str, Any] = {"name": fp.name, "stem": fp.stem, "text": body, "meta": meta, "sha": sha, "read_issue": issue}
            r.update({"nn": _cmp(fp.name).casefold(), "bk": _bkey(fp.stem), "lines": lines})
            recs.append(r)
        pools.append(recs)
    in_r, ex_r = pools[0], [e for e in pools[1] if not e["read_issue"] and e["sha"]]
    bl: list[dict[str, str]] = []
    if bp is not None:
        try:
            bl = _read_mat(bp)[2]
        except Exception as exc:
            raise InvalidInputError(f"投标稿读取失败: {type(exc).__name__}", field="bid_docx") from exc
    cb, cbr = (current_bidder or "").strip(), (current_brand or "").strip()
    cpc, clot = (current_project_code or "").strip(), (current_lot or "").strip()
    items = [_classify(r, ex_r, bl, cb, cbr, cpc, clot) for r in in_r]
    cats = {c: [x for x in items if x["category"] == c and not x["pending_review"]] for c in CATEGORIES}
    lays = {ly: [x for x in items if x["binding"] == ly and not x["pending_review"]] for ly in LAYERS}
    must, pending = [x for x in items if x["must_reissue"]], [x for x in items if x["pending_review"]]
    amb_items = [x for x in items if x["asset_ambiguous"]]
    cnt = {k: len(v) for k, v in {**cats, **lays}.items()}
    cnt.update({"must_reissue": len(must), "pending_review": len(pending), "unreadable": len(unread_recs)})
    warns: list[str] = []
    labels_zh = {"OLE2_UNREADABLE": "旧版 OLE2（.doc/.xls）不可直读文件", "SCANNED_PDF_NO_TEXT": "纯扫描无文本层 PDF",
                 "UNREADABLE_FILE": "损坏或读取失败文件", "EMPTY_TEXT": "空内容/无有效文本文件"}
    for code, label_zh in labels_zh.items():
        names = [u["name"] for u in unread_recs if u["scope"] == "incoming" and u["issue"] == code]
        if names:
            warns.append(f"{label_zh} {len(names)} 件（{'、'.join(names)}）已单列 pending_review 告警，不归入任何有效材料分类，请重传转换后文件或 OCR 识别")
    ex_un = [u["name"] for u in unread_recs if u["scope"] == "existing"]
    if ex_un:
        warns.append(f"已有材料目录 {len(ex_un)} 件文件不可读或无文本（{'、'.join(ex_un)}），已排除出换版/去重基准并列入 unreadable，请重传或 OCR 识别")
    if pending and not warns:
        warns.append(f"{len(pending)} 件材料待核（详见 pending_review），请重传或 OCR 识别")
    if amb_items:
        warns.append(f"{len(amb_items)} 件材料存在同名/同基名多版本资产歧义，已拒绝自动默认取首个资产并转人工确认：{', '.join(x['new_name'] for x in amb_items)}")
    gate = "warn" if (must or pending or unread_recs or amb_items) else "pass"
    anomalies = [{"code": u["issue"], "severity": "warning", "target_id": u["name"], "evidence": u["reason"]} for u in unread_recs]
    anomalies += [{"code": "ASSET_AMBIGUOUS", "severity": "warning", "target_id": x["new_name"], "evidence": x["reason"]} for x in amb_items]
    out: dict[str, Any] = {"ok": True, "read_only": True, "llm_calls": 0, "items": items, "counts": cnt, "quality_gate": gate,
                           "status": "WARN" if gate == "warn" else "PASS", "pending_review": pending, "needs_review": pending,
                           "ambiguous_assets": amb_items, "unreadable": bad, "unreadable_files": unread_recs,
                           "warnings": warns, "anomalies": anomalies,
                           "summary_zh": f"共{len(items)}件，待重开{len(must)}件，待核{len(pending)}件，不可读/无文本{len(unread_recs)}件",
                           "must_reissue": must, "bid_references": [b for x in items for b in x["bid_references"]]}
    next_actions: list[dict[str, Any]] = []
    in_bad_names = [u["name"] for u in unread_recs if u["scope"] == "incoming"]
    if in_bad_names:
        next_actions.append({"action": "ocr_or_reupload", "files": in_bad_names,
                             "reason": "无文本层扫描 PDF 请 OCR 识别或重传可检索文本版；OLE2（.doc/.xls）请转换重传后重跑 audit-batch"})
    if amb_items:
        next_actions.append({"action": "resolve_asset_ambiguity", "files": [x["new_name"] for x in amb_items],
                             "reason": "同名资产存在多个版本内容，拒绝自动首选，请清理旧版或明确唯一基准版本后重跑"})
    out["next_actions"] = next_actions
    out.update(cats)
    out.update(lays)
    return out


def _paras(doc: Any) -> list[Any]:
    out, roots = [Paragraph(el, doc) for el in doc.element.body.iter(qn("w:p"))], []
    for sec in doc.sections:
        for a in _HF:
            hf = getattr(sec, a, None)
            if hf is not None and not hf.is_linked_to_previous and all(hf._element is not r for r in roots):
                roots.append(hf._element)
                out += [Paragraph(el, hf) for el in hf._element.iter(qn("w:p"))]
    return out


def _splice(runs: list[Any], full: str, repls: list[tuple[int, int, str]]) -> None:
    owner, bufs, cur = [], [[] for _ in runs], 0
    for i, r in enumerate(runs):
        owner.extend([i] * len(r.text or ""))
    for s, e, val in repls:
        for j in range(cur, s):
            bufs[owner[j]].append(full[j])
        if s < len(full):
            bufs[owner[s]].append(val)
        cur = e
    for j in range(cur, len(full)):
        bufs[owner[j]].append(full[j])
    for r, b in zip(runs, bufs, strict=True):
        if "".join(b) != (r.text or ""):
            r.text = "".join(b)


def _pval(proj: Mapping[str, Any], fld: str, lk: str) -> Any:
    for k in (fld, lk, *_AL_GROUP.get(fld, ())):
        if k in proj and proj[k] is not None:
            return proj[k]
    return None


def _all_tables(doc: Any) -> list[Any]:
    roots, tbs = [], list(doc.tables)
    for sec in doc.sections:
        for a in _HF:
            hf = getattr(sec, a, None)
            if hf is not None and not hf.is_linked_to_previous and all(hf._element is not r for r in roots):
                roots.append(hf._element)
                tbs += list(hf.tables)
    i = 0
    while i < len(tbs):
        tbs += [c for row in tbs[i].rows for cell in row.cells for c in cell.tables]
        i += 1
    return tbs


def _sig_cells(doc: Any) -> dict[Any, tuple[str, str, bool]]:
    out: dict[Any, tuple[str, str, bool]] = {}
    for tb in _all_tables(doc):
        for row in tb.rows:
            cells = list(row.cells)
            for j, c in enumerate(cells):
                txt = (c.text or "").strip()
                if txt and _SIGT.search(txt):
                    lbl = txt.strip(" ：:") or "签章签字区"
                    out[c._tc] = (lbl, txt, True)
                    for k in filter(lambda x: 0 <= x < len(cells), (j - 1, j + 1)):
                        out.setdefault(cells[k]._tc, (lbl, (cells[k].text or "").strip(), False))
    return out


def _para_tc(p: Any) -> Any:
    el = p._element
    while el is not None and el.tag != qn("w:tc"):
        el = el.getparent()
    return el


def _clearp(p: Any, sigs: list[str], lbl: str) -> None:
    if p.runs and (repls := [(m.start(), m.end(), "") for m in _PH.finditer("".join(r.text or "" for r in p.runs))]):
        _splice(p.runs, "".join(r.text or "" for r in p.runs), repls)
    if lbl and lbl not in sigs:
        sigs.append(lbl)


def _fillp(p: Any, proj: Mapping[str, Any], prev: str, sigs: list[str], miss: list[str],
           filled: list[tuple[str, str]] | None = None) -> None:
    if not p.runs:
        return
    full = "".join(r.text or "" for r in p.runs)
    repls = []
    for m in _PH.finditer(full):
        inner = next((g for g in m.groups() if g is not None), "")
        was_marked = bool(_WAIT_FILL_RE.search(inner.strip()))
        lk = _WAIT_FILL_RE.sub("", inner.strip()).strip()
        if not lk:
            continue
        fld, (s, e) = _FA.get(lk.casefold(), lk), m.span()
        bef = full[max(0, s - 28) : s]
        st = bool(_SIGT.search(lk))
        sd = bool(re.fullmatch(r"\s*日期\s*[:：]?\s*", bef)) and bool(_SIGW.search(prev[-30:]))
        if st or _SIGP.search(bef) or _SIGL.search(bef) or sd:
            repls.append((s, e, ""))
            lbl = lk if st else (bef.strip(" ：:") or "签章签字区")
            if lbl not in sigs:
                sigs.append(lbl)
        elif m.group(1) is not None or was_marked or lk.casefold() in _FA or lk in proj or _FISH.search(lk):
            val = _pval(proj, fld, lk)
            if val is not None and str(val).strip():
                repls.append((s, e, str(val).strip()))
                if filled is not None and (fld, str(val).strip()) not in filled:
                    filled.append((fld, str(val).strip()))
            else:
                repls.append((s, e, f"<待填：{fld}>"))
                if fld not in miss:
                    miss.append(fld)
    if repls:
        _splice(p.runs, full, repls)


def _leak_vals(proj: Mapping[str, Any], fld: str) -> list[str]:
    raw = (str(proj[k]).strip() for k in _AL_GROUP.get(fld, (fld,)) if proj.get(k) is not None)
    return list(dict.fromkeys(x for x in raw if x))


def _leaks(text: str, proj: Mapping[str, Any], others: Sequence[Mapping[str, Any]]) -> list[str]:
    tc, out = _cmp(text), []
    keys = ("project_name", "bidder_name", "project_code", "tenderer_name")
    own = [cv for k in keys for v in _leak_vals(proj, k) if (cv := _cmp(v))]
    for o in others:
        out += [f"{k}:{v}" for k in keys for v in _leak_vals(o, k) if (vc := _cmp(v)) and len(vc) >= 2 and vc in tc and not any(vc in ov for ov in own) and f"{k}:{v}" not in out]
        own_d = {_cmp(v) for v in _leak_vals(proj, "bid_date")}
        for od in _leak_vals(o, "bid_date"):
            m = re.search(r"(\d{4})\D+(\d{1,2})\D+(\d{1,2})", od)
            vs = {od} | ({f"{m[1]}-{int(m[2]):02d}-{int(m[3]):02d}", f"{m[1]}年{int(m[2])}月{int(m[3])}日"} if m else set())
            out += [f"bid_date:{v}" for v in vs if v and _cmp(v) in tc and _cmp(od) not in own_d]
    return list(dict.fromkeys(out))


def _projects(raw: Any) -> list[dict[str, Any]]:
    data: Any = raw
    if not isinstance(raw, (list, Mapping)):
        s = str(raw).strip()
        if not s or "\x00" in s:
            raise InvalidInputError("projects_json 为空", field="projects_json")
        txt = s if s.startswith(("[", "{")) else _cpath(s, "projects_json").read_text(encoding="utf-8-sig")
        try:
            data = json.loads(txt)
        except json.JSONDecodeError as exc:
            raise InvalidInputError("projects_json 非合法 JSON", field="projects_json") from exc
    items = data if isinstance(data, list) else None
    if isinstance(data, dict):
        items = data.get("projects") or data.get("items")
    if not isinstance(items, list) or len(items) < 2 or not all(isinstance(x, dict) for x in items):
        raise InvalidInputError("须至少 2 个项目配置", field="projects_json")
    return items


def _out_plan(tpls: list[Path], projs: list[dict[str, Any]], out_dir: str | Path) -> dict[tuple[int, int], Path]:
    raw = str(out_dir).strip()
    if not raw or "\x00" in raw or ".." in re.split(r"[\\/]+", raw):
        raise InvalidInputError("out_dir 含 .. 或非法", field="out_dir")
    p = Path(raw).expanduser()
    if p.is_symlink() or (p.exists() and not p.is_dir()):
        raise InvalidInputError("out_dir 为符号链接或非目录", field="out_dir")
    win = windows_sqlite.is_windows()
    ores = Path(os.path.abspath(str(p))) if win else p.resolve()
    tdirs = {Path(os.path.abspath(str(t.parent))) for t in tpls} if win else {t.parent.resolve() for t in tpls}
    tpaths = {Path(os.path.abspath(str(t))) for t in tpls} if win else {t.resolve() for t in tpls}
    if ores in tdirs:
        raise InvalidInputError("out_dir 不得为母版目录", code="OUT_DIR_FORBIDDEN", field="out_dir")
    out, subs, codes = {}, [], set()
    for i, pr in enumerate(projs):
        code = str(pr.get("project_code") or "").strip()
        base = code or str(pr.get("project_name") or "").strip() or f"project_{i + 1}"
        if ".." in base or not base or any(c in base for c in ("/", "\\", "\x00")) or (code and code in codes):
            raise InvalidInputError(f"项目编号非法或重复: {base}", field="project_code")
        if code:
            codes.add(code)
        subs.append(base)
    if len({s.casefold() for s in subs}) != len(subs):
        raise InvalidInputError("项目输出子目录名称重复（项目编号/名称冲突）", field="project_code")
    ncnt = {t.name: sum(1 for x in tpls if x.name == t.name) for t in tpls}
    fnames: list[str] = []
    for ti, t in enumerate(tpls):
        fn, k = (f"{t.stem}_{ti + 1}{t.suffix}" if ncnt[t.name] > 1 else t.name), 2
        while any(fn.casefold() == x.casefold() for x in fnames):
            fn, k = f"{t.stem}_{ti + 1}_{k}{t.suffix}", k + 1
        fnames.append(fn)
    for pi, sub in enumerate(subs):
        for ti in range(len(tpls)):
            if win:
                tgt, rsub, rt = ores / sub / fnames[ti], ores / sub, ores / sub / fnames[ti]
            else:
                tgt, rsub = ores / sub / fnames[ti], (ores / sub).resolve()
                rt = tgt.resolve()
            badp = not rt.is_relative_to(ores) or rsub in tdirs or rt.parent in tdirs
            if badp or rt in tpaths or tgt.is_symlink() or (ores / sub).is_symlink():
                raise InvalidInputError(f"输出越界或覆盖母版: {rt}", code="OUT_DIR_FORBIDDEN", field="out_dir")
            out[pi, ti] = tgt
    return out


def _check_targets_free(paths: Mapping[tuple[int, int], Path]) -> None:
    if windows_sqlite.is_windows():
        for d in {t.parent for t in paths.values()}:
            if d.is_symlink() or (d.exists() and not d.is_dir()):
                raise InvalidInputError(f"输出子目录被非目录或符号链接占用: {d}", code="OUT_DIR_FORBIDDEN", field="out_dir")
        for t in paths.values():
            if windows_sqlite.probe_regular_leaf(t, label="批函导出目标"):
                raise InvalidInputError(f"目标文件已存在，拒绝覆盖: {t}", code="OUTPUT_EXISTS", field="out_dir")
        return
    for d in {t.parent for t in paths.values()}:
        if d.is_symlink() or (d.exists() and not d.is_dir()):
            raise InvalidInputError(f"输出子目录被非目录或符号链接占用: {d}", code="OUT_DIR_FORBIDDEN", field="out_dir")
    for t in paths.values():
        if t.is_symlink() or t.exists():
            raise InvalidInputError(f"目标文件已存在，拒绝覆盖: {t}", code="OUTPUT_EXISTS", field="out_dir")


def _verify_staged_letter(staged: Path, proj: Mapping[str, Any], others: Sequence[Mapping[str, Any]],
                          shape: list[tuple[int, int]], miss: list[str], filled: list[tuple[str, str]]) -> None:
    if not staged.is_file() or staged.stat().st_size <= 0:
        raise InvalidInputError("批函暂存文件为空，非空校验失败", code="LETTER_VERIFY_FAILED")
    rb = Document(str(staged))
    text = "\n".join(p.text or "" for p in _paras(rb))
    lk = _leaks(text, proj, others)
    if lk:
        raise InvalidInputError(f"防串项目校验失败: {'; '.join(lk[:3])}", code="CROSS_PROJECT_LEAK")
    problems: list[str] = []
    if not text.strip():
        problems.append("回读正文为空")
    if [(len(x.rows), len(x.columns)) for x in rb.tables] != shape:
        problems.append("表格结构变化")
    todos = {m.group(1).strip() for m in _RE_TODO.finditer(text)}
    if todos != set(miss):
        problems.append(f"待填占位符状态不一致(未标:{sorted(todos - set(miss))} 漏写:{sorted(set(miss) - todos)})")
    tc = _cmp(text)
    problems += [f"回填值回读缺失:{fld}" for fld, val in filled if _cmp(val) not in tc]
    for line in text.splitlines():
        m = _SIG_LINE.search(line)
        if m and m.group(1).strip(" _＿—-"):
            problems.append(f"签章区非空:{line.strip()[:30]}")
    for lbl, nt, is_lbl in _sig_cells(rb).values():
        if not is_lbl and nt.strip(" \t\r\n_＿—-：:"):
            problems.append(f"签章邻格非空:{lbl[:16]}/{nt[:20]}")
    if problems:
        raise InvalidInputError(f"批函回读校验失败，整批不发布: {'；'.join(problems[:4])}", code="LETTER_VERIFY_FAILED")


def _publish_no_overwrite(staged: Path, tgt: Path, published: list[Path]) -> None:
    if windows_sqlite.is_windows():
        try:
            windows_sqlite.write_private_file_atomic(tgt, staged.read_bytes(), overwrite=False, label="批函导出文件")
        except FileExistsError as exc:
            raise InvalidInputError(f"目标文件已存在，拒绝覆盖: {tgt}", code="OUTPUT_EXISTS", field="out_dir") from exc
        published.append(tgt)
        return
    try:
        os.link(staged, tgt)
        published.append(tgt)
        return
    except FileExistsError as exc:
        raise InvalidInputError(f"目标文件已存在，拒绝覆盖: {tgt}", code="OUTPUT_EXISTS", field="out_dir") from exc
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    fd, tmp_name = tempfile.mkstemp(prefix=".gaw-pub-", suffix=".tmp", dir=str(tgt.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(staged.read_bytes())
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        if tgt.is_symlink() or tgt.exists():
            raise InvalidInputError(f"目标文件已存在，拒绝覆盖: {tgt}", code="OUTPUT_EXISTS", field="out_dir")
        try:
            os.link(tmp, tgt)
        except FileExistsError as exc:
            raise InvalidInputError(f"目标文件已存在，拒绝覆盖: {tgt}", code="OUTPUT_EXISTS", field="out_dir") from exc
        published.append(tgt)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            published.append(tmp)
            raise


def fill_vendor_letters(*, templates: str | Sequence[str | Path], projects_json: Any, out_dir: str | Path) -> dict[str, Any]:
    """B4 批填：整批独立暂存→逐份回读→无冲突原子发布；失败整批回滚，缺字段告警码 5，签章留空。"""
    parts = templates.split(",") if isinstance(templates, str) else [str(t) for t in templates]
    tpls = [_cpath(x.strip(), "templates", exts=frozenset({".docx"})) for x in parts if x.strip()]
    if not tpls:
        raise InvalidInputError("templates 不能为空", field="templates")
    if len(set(tpls)) != len(tpls):
        raise InvalidInputError("templates 存在重复母版文件，请去重或明确指定不同母版", field="templates")
    projs = _projects(projects_json)
    paths = _out_plan(tpls, projs, out_dir)
    tb = [t.read_bytes() for t in tpls]
    _check_targets_free(paths)
    ores = Path(str(out_dir).strip()).expanduser()
    if windows_sqlite.is_windows():
        ores = Path(os.path.abspath(str(ores)))
    else:
        ores = ores.resolve()
    ores_existed = ores.exists()
    if windows_sqlite.is_windows():
        windows_sqlite.ensure_private_directory(ores, label="批函输出目录")
    else:
        ores.mkdir(parents=True, exist_ok=True, mode=0o700)
    stage_root = Path(tempfile.mkdtemp(prefix=".gaw-letters-stage-", dir=str(ores)))
    published: list[Path] = []
    created_dirs: list[Path] = []
    receipts: list[dict[str, Any]] = []
    staged_pairs: list[tuple[Path, Path]] = []
    try:
        for pi, proj in enumerate(projs):
            others = [p for j, p in enumerate(projs) if j != pi]
            for ti, t in enumerate(tpls):
                doc = Document(io.BytesIO(tb[ti]))
                shape = [(len(x.rows), len(x.columns)) for x in doc.tables]
                miss: list[str] = []
                sigs: list[str] = []
                filled: list[tuple[str, str]] = []
                ps = _paras(doc)
                protected = _sig_cells(doc)
                for i, p in enumerate(ps):
                    tc = _para_tc(p)
                    if tc is not None and tc in protected:
                        _clearp(p, sigs, protected[tc][0])
                    else:
                        _fillp(p, proj, ps[i - 1].text if i else "", sigs, miss, filled)
                    sigs += [m.group(0).strip(" ：:") for m in _SIGLN.finditer(p.text or "")]
                sigs = list(dict.fromkeys(sigs))
                staged = stage_root / f"{len(staged_pairs):04d}{t.suffix}"
                doc.save(str(staged))
                _verify_staged_letter(staged, proj, others, shape, miss, filled)
                rec: dict[str, Any] = {"project_code": str(proj.get("project_code") or ""), "template": t.name,
                                       "output_path": str(paths[pi, ti]), "template_path": str(t),
                                       "project_name": str(proj.get("project_name") or ""), "missing_fields": miss,
                                       "signature_placeholders": sigs, "cross_project_leak_check": "pass",
                                       "quality_gate": "warn" if miss else "pass", "status": "WARN" if miss else "PASS"}
                receipts.append(rec)
                staged_pairs.append((staged, paths[pi, ti]))
        _check_targets_free(paths)
        for staged, tgt in staged_pairs:
            if not tgt.parent.exists():
                created_dirs.append(tgt.parent)
            if windows_sqlite.is_windows():
                _publish_no_overwrite(staged, tgt, published)
                continue
            tgt.parent.mkdir(parents=True, exist_ok=True)
            _publish_no_overwrite(staged, tgt, published)
    except Exception as exc:
        rollback_failed: list[str] = []
        for p in reversed(published):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                rollback_failed.append(str(p))
        for d in reversed(created_dirs):
            with contextlib.suppress(OSError):
                d.rmdir()
        shutil.rmtree(stage_root, ignore_errors=True)
        if not ores_existed:
            with contextlib.suppress(OSError):
                ores.rmdir()
        rb = {"rollback_ok": not rollback_failed, "rollback_failed_paths": rollback_failed}
        if isinstance(exc, DomainError):
            exc.details = {**exc.details, **rb}
            if rollback_failed:
                exc.message = f"{exc.message}；回滚失败，残留路径：{'、'.join(rollback_failed)}"
            raise
        msg = (f"批函生成/回读/发布失败，整批回滚失败（{type(exc).__name__}）：{exc}；残留路径：{'、'.join(rollback_failed)}"
               if rollback_failed else f"批函生成/回读/发布失败，已整批回滚（{type(exc).__name__}）：{exc}")
        raise InvalidInputError(msg, code="LETTER_BATCH_ABORTED", details=rb) from exc
    finally:
        shutil.rmtree(stage_root, ignore_errors=True)
    miss_all = sorted({f for r in receipts for f in r["missing_fields"]})
    gate = "warn" if miss_all else "pass"
    out: dict[str, Any] = {"ok": True, "cross_project_leak_check": "pass", "llm_calls": 0, "quality_gate": gate,
                           "status": "WARN" if miss_all else "PASS", "state": "completed_with_warnings" if miss_all else "completed",
                           "exit_code": 5 if miss_all else 0, "recommended_exit_code": 5 if miss_all else 0,
                           "completed": True, "completed_with_warnings": bool(miss_all), "atomic_publish": True,
                           "staged_readback": "pass", "receipts": receipts, "files": receipts, "file_count": len(receipts),
                           "missing_fields": miss_all, "out_dir": str(out_dir), "warnings": [], "next_actions": []}
    out["signature_placeholders"] = list(dict.fromkeys(s for r in receipts for s in r["signature_placeholders"]))
    if miss_all:
        out["warnings"] = [f"{sum(1 for r in receipts if r['missing_fields'])} 份函件缺少必填字段（{'、'.join(miss_all)}），"
                           "已保留 <待填：字段名> 并完成整批无覆盖发布待人工补填，签章始终留空；详见各 receipt 的 missing_fields"]
        out["next_actions"] = [{"action": "fill_missing_fields", "missing_fields": miss_all,
                                "reason": "请按各项目回执 missing_fields 补齐缺项并人工签字盖章后再对外出具"}]
    return out


__all__ = ["CATEGORIES", "LAYERS", "audit_materials_batch", "fill_vendor_letters"]
