"""阶段 2 切片 1：B2「招标要求—厂商来料—当前投标稿」三方对照与自拟催料单查漏（0-LLM、严格只读）。

只读项目状态复用 WorkbenchRepository.open_readonly 受域只读连接：
不复制活动 DB/WAL、不触发迁移、零业务库与原件变化。
仅 `not_received`（显式提供 `--vendor-dir` 且未命中、非投标人出具项）进入 `vendor_request_list`。
数值判定复用 deviation.calibration；词重合只用于召回候选证据，
按条款＋设备键＋指标＋证据锚点比较，缺关键依据转 undetermined。
"""

from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path
from typing import Any

from core.errors import InvalidInputError, NotFoundError
from core.models import ActorContext, Scope
from core.services.workbench.deviation.calibration import (
    compare_metric,
    evaluate_evidence,
    normalize_quantity,
)

STATUSES = ("not_received", "received_not_in_bid", "in_bid_evidence_mismatch", "satisfied", "undetermined")
VENDOR_EXTS = frozenset({".docx", ".pdf", ".txt", ".md", ".markdown"})
CHECKLIST_EXTS = frozenset({".md", ".markdown", ".txt", ".docx"})
_STOP_TXT = "投标人 供应商 制造商 原厂 厂商 须提供 必须 应当 不低于 不少于 不超过 至少 提供 支持 "
_STOP_TXT += "具备 满足 要求 需要 配置 产品 设备 参数 指标 功能 进行 相关 材料 证明 资料 文件 响应 的 和 及 或 与 并"
_STOP_CJK = sorted(_STOP_TXT.split(), key=len, reverse=True)
_MODEL_RE = re.compile(
    r"(?<![A-Za-z0-9-])(?:[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)+|[A-Za-z]{1,6}\d{2,}[A-Za-z0-9]*)(?![A-Za-z0-9-])"
)
_MODEL_STD = ("IEEE", "ISO", "IEC", "ITU", "RFC", "GBT")
_UNITS = "gbps|mbps|tbps|gb|tb|mb|ghz|mhz|kw|kv|w|v|hz|个|台|口|路|条|对|芯|核|根|块|项|倍|%|万兆|千兆|小时|天|年|mm|cm"
_NUM_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(" + _UNITS + r")?", re.I)
_BIDDER_RE = re.compile(r"加盖公章|签章|投标函|法定代表人|授权委托书|保证金|财务报表|审计报告|开标一览|投标报价")
_NEG_RE = re.compile(
    r"不支持|不满足|不能满足|无法满足|负偏离|不含|无此功能|不具备|不能提供|无法提供|不提供|待补充|待填写"
)
_SQL_REQS = "SELECT * FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1 ORDER BY req_id"
_SQL_DEV = "SELECT row_id,req_id,response_text FROM deviation_rows_v11 WHERE project_id=? AND lot_id=?"
_SQL_DEV += " AND (row_id,revision) IN (SELECT row_id,MAX(revision) FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? GROUP BY row_id)"

_KNOWN_UNITS = frozenset({
    "bps", "kbps", "mbps", "gbps", "tbps", "千兆", "万兆", "百兆", "百g", "m/s", "mb/s", "kb/s", "gb/s",
    "kb", "mb", "gb", "tb", "pb", "kib", "mib", "gib", "tib", "pib",
    "gflops", "tflops", "pflops", "pps", "kpps", "mpps", "gpps",
    "小时", "日", "工作日", "月", "年", "h", "d", "天",
    "w", "kw", "mw", "uw", "μw", "gw", "mm", "cm", "m", "kg", "g", "u", "℃", "c", "db", "db(a)", "iops", "qps",
    "v", "hz", "khz", "mhz", "ghz", "ms", "ns", "us", "s",
    "个", "台", "口", "路", "条", "对", "芯", "核", "根", "块", "项", "倍", "只", "套", "组", "位", "层",
    "%", "万", "万元", "亿",
})
_UNIT_ALT = (
    "工作日|小时|千兆|万兆|百兆|百g|万元|db\\(a\\)|"
    "[A-Za-zμ]+(?:/[A-Za-z]+)?|"
    "%|℃|个|台|口|路|条|对|芯|核|根|块|项|倍|只|套|组|位|层|年|月|日|天"
)
_CLAIM_RE = re.compile(r"(?<![A-Za-z0-9_.-])(?P<num>\d+(?:\.\d+)?)\s*(?P<unit>" + _UNIT_ALT + r")?", re.I)
_CLAUSE_NUM_RE = re.compile(r"(?<![A-Za-z0-9])(\d+(?:\.\d+)+)(?![A-Za-z0-9])")
_DOTTED_MASK_RE = re.compile(r"(?<![A-Za-z0-9])(?:\d+\.)+\d+(?![A-Za-z0-9]|\.)")
_LEADING_CLAUSE_RE = re.compile(r"^\s*(?:\d+(?:\.\d+){0,4}[、.．\s]+|第[一二三四五六七八九十\d]+[章节条款][：:、\s]*)+")
_OP_PATTERNS = (
    ("<=", re.compile(r"不超过|不高于|不大于|至多|≤|<=|小于等于")),
    (">=", re.compile(r"不低于|不少于|不小于|至少|≥|>=|大于等于")),
    ("==", re.compile(r"等于|==|(?<![<>!=])=(?!=)")),
    (">", re.compile(r"大于|超过|高于|超出|(?<![<>!=])>(?!=)")),
    ("<", re.compile(r"小于|低于|(?<![<>!=])<(?!=)")),
)
_INFER_RE = re.compile(r"支持|提供|须提供|必须提供|采用|选用|具备|配置|配备|满足|要求|达到|实现|含|包含")
_METRIC_ALIASES = sorted(
    {
        "吞吐量": "throughput", "吞吐": "throughput", "转发性能": "throughput", "包转发率": "throughput",
        "交换容量": "throughput", "背板带宽": "throughput", "带宽": "throughput", "速率": "throughput",
        "速度": "throughput", "功率": "power", "功耗": "power", "电口": "ports", "光口": "ports",
        "端口数": "ports", "端口": "ports", "接口": "ports", "网口": "ports", "接入点": "ap", "ap": "ap",
        "时延": "latency", "延迟": "latency", "延时": "latency", "内存": "memory", "内存容量": "memory",
        "硬盘": "storage", "存储容量": "storage", "存储": "storage", "并发数": "concurrency",
        "并发": "concurrency", "会话": "concurrency", "连接数": "concurrency", "用户数": "users",
        "电源": "power_supply", "风扇": "fan", "槽位": "slots", "插槽": "slots", "模块": "module",
        "频率": "frequency", "主频": "frequency", "尺寸": "dimension", "重量": "weight",
        "高度": "height", "温度": "temp", "湿度": "humidity", "质保": "warranty", "保修": "warranty",
        "寿命": "lifetime", "电池": "battery", "续航": "battery", "冗余": "redundancy",
        "核数": "cores", "线程": "threads", "波长": "wavelength", "距离": "distance", "覆盖": "coverage",
    }.items(),
    key=lambda item: -len(item[0]),
)
_DEVICE_NOUNS = (
    "无线控制器", "交换机", "防火墙", "路由器", "服务器", "控制器", "配线架", "光模块", "机柜",
    "电源", "存储", "终端", "网关", "接入点", "光纤", "模块",
)


def _check_path(raw: str | Path, field: str, *, want_dir: bool = False, exts: frozenset[str] | None = None) -> Path:
    text = str(raw).strip()
    if not text or "\x00" in text or ".." in re.split(r"[\\/]+", text):
        raise InvalidInputError(f"{field} 路径非法或含 .. 段", field=field)
    p = Path(text).expanduser()
    ok = (
        p.is_dir() and not p.is_symlink()
        if want_dir
        else (p.is_file() and not p.is_symlink() and (exts is None or p.suffix.lower() in exts))
    )
    if not ok:
        raise InvalidInputError(f"{field} 不存在或为符号链接或格式不符: {p}", field=field)
    return p.resolve(strict=True)


def _scope_id(value: str, field: str) -> str:
    v = (value or "").strip()
    if not v or v in {".", ".."} or any(ch in v for ch in ("/", "\\", "\x00")):
        raise InvalidInputError(f"{field} 含非法路径字符", field=field)
    return v


def _read_doc(path: Path, label: str) -> list[dict[str, str]]:
    """读取 docx/pdf/txt/md 为带出处片段列表（纯只读）。"""
    sfx = path.suffix.lower()
    if sfx == ".docx":
        from docx import Document

        doc = Document(str(path))
        raw = [(f"段落 {i}", p.text or "") for i, p in enumerate(doc.paragraphs, 1)]
        for ti, tb in enumerate(doc.tables, 1):
            for ri, row in enumerate(tb.rows, 1):
                cells = [(c.text or "").strip() for c in row.cells]
                dedup = [c for i, c in enumerate(cells) if c and (i == 0 or c != cells[i - 1])]
                raw.append((f"表格 {ti} 行 {ri}", " | ".join(dedup)))
    elif sfx == ".pdf":
        from core.services.parsing.pdf_utils import PdfReader

        raw = [(f"第 {pno} 页", pg.extract_text() or "") for pno, pg in enumerate(PdfReader(str(path)).pages, 1)]
    else:
        raw_bytes = path.read_bytes()
        try:
            text = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw_bytes.decode("gb18030")
        raw = [(f"第 {i} 行", ln) for i, ln in enumerate(text.splitlines(), 1)]
    return [{"location": loc, "text": t.strip(), "source": label} for loc, t in raw if t.strip()]


def _scan_vendor_dir(vdir: Path) -> dict[str, Any]:
    segments: list[dict[str, str]] = []
    skipped, unreadable = [], []
    files = [
        p
        for p in sorted(vdir.rglob("*"))
        if p.is_symlink() or (p.is_file() and not any(s.startswith(".") for s in p.relative_to(vdir).parts))
    ]
    for fp in files:
        rel = fp.relative_to(vdir).as_posix()
        if fp.is_symlink() or fp.suffix.lower() not in VENDOR_EXTS:
            skipped.append({"file": rel, "reason": "symlink_or_unsupported"})
            continue
        try:
            segs = _read_doc(fp, fp.name)
        except Exception as exc:
            unreadable.append({"file": rel, "reason": type(exc).__name__})
            continue
        segments.extend(segs)
        if not segs:
            unreadable.append({"file": rel, "reason": "no_extractable_text"})
    details = {"vendor_dir": str(vdir), "skipped_files": skipped, "unreadable_files": unreadable}
    if not files:
        raise InvalidInputError("厂商目录为空", code="EMPTY_VENDOR_DIRECTORY", field="vendor_dir", details=details)
    if not segments:
        raise InvalidInputError("厂商目录无可读文本", code="VENDOR_TEXT_UNAVAILABLE",
                                field="vendor_dir", details=details)
    warns = [f"{len(skipped)} 跳过、{len(unreadable)} 未读文本（见明细）"] if (skipped or unreadable) else []
    return {"segments": segments, "skipped": skipped, "unreadable": unreadable, "warnings": warns}


def _load_lot_data(root: Path, project_id: str, lot_id: str) -> dict[str, Any]:
    project_id, lot_id = _scope_id(project_id, "project_id"), _scope_id(lot_id, "lot_id")
    from core.services.workbench.repository import WorkbenchRepository
    from core.storage.db import ProjectPaths

    root_p = root.expanduser()
    if not root_p.is_dir() or root_p.is_symlink():
        raise InvalidInputError("--root 不存在或符号链接", field="root")
    paths = ProjectPaths.for_project(root_p, project_id)
    if paths.project_db.is_symlink() or not paths.project_db.is_file():
        raise InvalidInputError(f"项目不存在: {project_id}", code="NOT_FOUND", field="project_id")
    actor = ActorContext(operator="vendor-reconcile", approver="vendor-reconcile", actor_type="human",
                         request_id="vendor-reconcile")
    reqs, excluded, b_segs = [], [], []
    try:
        scope = Scope(project_id=project_id, lot_id=lot_id)
        with WorkbenchRepository(root_p).open_readonly(scope, actor) as (_paths, conn, _repo):
            for r in conn.execute(_SQL_REQS, (project_id, lot_id)):
                b = json.loads(str(r["body_json"] or "{}"))
                if b.get("scope_excluded") is True:
                    excluded.append(str(r["req_id"]))
                    continue
                rid, t, q = str(r["req_id"]), str(r["title"] or ""), str(r["source_quote"] or "")
                cp = str(b.get("section_path") or r["chapter_path"] or r["clause_label"] or t or rid)
                item = {"req_id": rid, "title": t, "quote": q, "clause_path": cp}
                item["clause_label"], item["owner_hint"] = str(r["clause_label"] or ""), str(b.get("owner") or "")
                item["seal"] = b.get("requires_vendor_seal")
                reqs.append(item)
            has_dev = conn.execute("SELECT 1 FROM sqlite_master WHERE name='deviation_rows_v11'").fetchone()
            for row in conn.execute(_SQL_DEV, (project_id, lot_id, project_id, lot_id)) if has_dev else []:
                resp = str(row["response_text"] or "").strip()
                if resp:
                    b_segs.append({"location": str(row["row_id"]), "text": resp, "source": f"偏离表 {row['row_id']}"})
    except NotFoundError as exc:
        raise InvalidInputError(f"标包不存在: {lot_id}", code="NOT_FOUND", field="lot_id") from exc
    return {"reqs": reqs, "excluded": excluded, "b_segs": b_segs}


def _features(text: str) -> dict[str, Any]:
    t = unicodedata.normalize("NFKC", str(text or "")).replace("★", " ").replace("▲", " ")
    t = re.sub(r"^\s*(?:\d+(?:\.\d+){0,4}[、.．\s]+|第[一二三四五六七八九十\d]+[章节条款][：:、\s]*)+", "", t)
    models = {m.upper() for m in _MODEL_RE.findall(t) if not m.upper().startswith(_MODEL_STD)}
    t_clean = _MODEL_RE.sub(" ", t)
    unums = [
        (f"{float(n):g}", {"个": "port", "口": "port"}.get(u.lower(), u.lower())) for n, u in _NUM_RE.findall(t_clean)
    ]
    for w in _STOP_CJK:
        t_clean = t_clean.replace(w, " ")
    terms = {e.upper() for e in re.findall(r"[A-Za-z][A-Za-z0-9+]{1,}", t_clean) if not _MODEL_RE.fullmatch(e.upper())}
    runs = re.findall(r"[一-龥]+", t_clean)
    terms |= (
        {r for r in runs if len(r) == 2}
        | {r[i : i + 2] for r in runs for i in range(len(r) - 1)}
        | {r for r in runs if len(r) >= 3}
    )
    return {"models": models, "nums": {v for v, _ in unums}, "unums": unums, "terms": terms}


def _mask_noise(text: str) -> str:
    t = unicodedata.normalize("NFKC", str(text or "")).replace("★", " ").replace("▲", " ")
    for pattern in (_LEADING_CLAUSE_RE, _MODEL_RE, _DOTTED_MASK_RE):
        t = pattern.sub(lambda m: " " * len(m.group(0)), t)
    return t


def _explicit_op(prefix: str) -> str:
    tail = re.split(r"[,，;；。\n]", prefix)[-1]
    for op, pattern in _OP_PATTERNS:
        if pattern.search(tail):
            return op
    return ""


def _metric_key(text: str, start: int, end: int) -> str:
    lo, hi = max(0, start - 16), min(len(text), end + 18)
    window = text[lo:hi]
    best: tuple[int, int, str] | None = None
    for alias, canonical in _METRIC_ALIASES:
        if alias.isascii():
            pat = rf"(?<![A-Za-z]){re.escape(alias)}(?![A-Za-z])"
        else:
            pat = re.escape(alias)
        for match in re.finditer(pat, window, re.I):
            pos = lo + match.start()
            dist = 0 if start <= pos <= end else min(abs(pos - start), abs(pos - end))
            candidate = (dist, -len(alias), canonical)
            if best is None or candidate < best:
                best = candidate
    return best[2] if best else ""


def _claims(text: str) -> list[dict[str, Any]]:
    masked = _mask_noise(text)
    out: list[dict[str, Any]] = []
    for match in _CLAIM_RE.finditer(masked):
        num = match.group("num")
        raw_unit = (match.group("unit") or "").strip()
        unit = raw_unit.casefold()
        has_unit = unit in _KNOWN_UNITS
        quantity = None
        if has_unit:
            try:
                quantity = normalize_quantity(num, raw_unit)
            except ValueError:
                has_unit = False
        prefix = masked[: match.start()]
        explicit = _explicit_op(prefix)
        out.append(
            {
                "value_text": num,
                "unit_raw": raw_unit if has_unit else "",
                "unit": unit if has_unit else "",
                "quantity": quantity,
                "has_unit": has_unit,
                "metric": _metric_key(masked, match.start("num"), match.end("num")),
                "op": explicit,
                "inferred_op": explicit or (">=" if _INFER_RE.search(prefix) else ""),
            }
        )
    return out


def _claim_expr(claim: dict[str, Any]) -> str:
    return f"{claim['value_text']}{claim['unit_raw']}"


def _same_unit(req_claim: dict[str, Any], act_claim: dict[str, Any]) -> bool:
    rq, aq = req_claim.get("quantity"), act_claim.get("quantity")
    if rq is None or aq is None:
        return False
    return bool(rq.family == aq.family and rq.unit == aq.unit)


def _direction_compatible(req_op: str, act_op: str) -> bool:
    if not act_op or act_op == req_op:
        return True
    if req_op == ">=" and act_op == ">":
        return True
    return bool(req_op == "<=" and act_op == "<")


def _value_satisfies(req_expr: str, actual_expr: str, *, vendor: bool) -> tuple[bool, str]:
    if vendor:
        result = evaluate_evidence(
            req_expr,
            [{"metric_key": "claim", "raw_value": actual_expr, "value_scope": "actual_configured"}],
        )
        return bool(result["satisfied"]), str(result.get("code") or "")
    result = compare_metric(req_expr, actual_expr)
    return bool(result["satisfied"]), str(result.get("code") or "")


def _valid_req_claims(req_claims: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    valid, und = [], []
    for rc in req_claims:
        if not rc["has_unit"]:
            und.append(f"要求数值 {rc['value_text']} 缺单位依据（待核）")
            continue
        op = str(rc["inferred_op"] or rc["op"])
        if not op:
            und.append(f"要求数值 {_claim_expr(rc)} 缺比较方向（待核）")
            continue
        if not rc["metric"]:
            und.append(f"要求数值 {_claim_expr(rc)} 缺指标依据（待核）")
            continue
        valid.append({**rc, "effective_op": op})
    return valid, und


def _evaluate_side(
    req_claims: list[dict[str, Any]], act_claims: list[dict[str, Any]], label: str, *, vendor: bool
) -> tuple[list[str], list[str], dict[int, dict[str, Any]]]:
    mism, und, matched = [], [], {}
    for rc in req_claims:
        if not rc["metric"]:
            und.append(f"要求数值 {_claim_expr(rc)} 缺指标依据（待核）")
            continue
        op = str(rc["effective_op"])
        candidates = [ac for ac in act_claims if ac["metric"] == rc["metric"] and ac["has_unit"] and _same_unit(rc, ac)]
        if not candidates:
            same_metric = [ac for ac in act_claims if ac["metric"] == rc["metric"]]
            if same_metric and any(not ac["has_unit"] for ac in same_metric):
                und.append(f"{label}指标 {rc['metric']} 缺单位依据（待核）")
            elif any(ac["has_unit"] and _same_unit(rc, ac) for ac in act_claims):
                und.append(f"{label}缺指标 {rc['metric']} 证据绑定（待核）")
            else:
                und.append(f"{label}未找到指标 {rc['metric']} 的数值证据（待核）")
            continue
        ac = candidates[0]
        if ac["op"] and not _direction_compatible(op, ac["op"]):
            mism.append(f"{label}指标 {rc['metric']} 比较方向与要求相反或不一致（要求 {op}，证据 {ac['op']}）")
            continue
        req_expr = f"{op} {_claim_expr(rc)}"
        actual_expr = _claim_expr(ac)
        ok, code = _value_satisfies(req_expr, actual_expr, vendor=vendor)
        if not ok:
            extra = "（单位不可换算或与要求不兼容）" if code == "CALIBRATION_UNIT_MISMATCH" else ""
            mism.append(f"{label}指标 {rc['metric']} 不满足要求 {req_expr}（实际 {actual_expr}）{extra}".strip())
            continue
        matched[id(rc)] = ac
    return mism, und, matched


def _same_value(left: dict[str, Any], right: dict[str, Any]) -> bool:
    lq, rq = left.get("quantity"), right.get("quantity")
    if lq is None or rq is None or lq.family != rq.family or lq.unit != rq.unit:
        return False
    return abs(lq.value - rq.value) <= max(1e-9, abs(lq.value) * 1e-9)


def _compare_claims(
    req_claims: list[dict[str, Any]], v_claims: list[dict[str, Any]], b_claims: list[dict[str, Any]]
) -> tuple[list[str], list[str]]:
    valid, und = _valid_req_claims(req_claims)
    if not valid:
        return [], und
    mism, v_und, v_matched = _evaluate_side(valid, v_claims, "厂商来料", vendor=True)
    b_mism, b_und, b_matched = _evaluate_side(valid, b_claims, "入稿", vendor=False)
    mism.extend(b_mism)
    und.extend(v_und)
    und.extend(b_und)
    for rc in valid:
        vc, bc = v_matched.get(id(rc)), b_matched.get(id(rc))
        if vc is not None and bc is not None and not _same_value(vc, bc):
            mism.append(f"入稿指标 {rc['metric']} 数值 {_claim_expr(bc)} 与厂商来料 {_claim_expr(vc)} 不一致")
    return list(dict.fromkeys(mism)), list(dict.fromkeys(und))


def _title_terms(title: str) -> set[str]:
    return {term for term in _features(title)["terms"] if len(term) >= 2}


def _device_nouns(text: str) -> set[str]:
    norm = unicodedata.normalize("NFKC", str(text or "")).casefold()
    return {noun for noun in _DEVICE_NOUNS if noun.casefold() in norm}


def _bind_device(req_models: set[str], req_title: str, text: str, cand_models: set[str]) -> tuple[str, str]:
    norm = unicodedata.normalize("NFKC", str(text or "")).casefold()
    model_hit = bool(req_models & cand_models)
    req_nouns, cand_nouns = _device_nouns(req_title), _device_nouns(text)
    # Device category nouns dominate shared modifiers such as 核心/高端/双机:
    # disjoint categories (交换机 vs 防火墙/服务器/路由器/存储) never bind.
    if req_nouns and cand_nouns and req_nouns.isdisjoint(cand_nouns):
        return "mismatch", f"设备不匹配：要求 {sorted(req_nouns)[:3]}，证据 {sorted(cand_nouns)[:3]}"
    if model_hit:
        return "bound", ""
    if req_models and cand_models and req_models.isdisjoint(cand_models):
        return "mismatch", f"设备/型号不匹配：要求 {sorted(req_models)[:3]}，证据 {sorted(cand_models)[:3]}"
    if req_nouns:
        if cand_nouns & req_nouns:
            return "bound", ""
        return "missing", "缺设备绑定依据（未出现匹配型号或设备名，待核）"
    title_hit = any(term.casefold() in norm for term in _title_terms(req_title))
    if title_hit:
        return "bound", ""
    return "missing", "缺设备绑定依据（未出现匹配型号或设备名，待核）"


def _negation_reason(text: str, req_text: str) -> str:
    for match in _NEG_RE.finditer(str(text or "")):
        token = match.group(0)
        if token == "不支持" and "不支持" in req_text:
            continue
        return token
    return ""


def _evaluate_qualitative(rf: dict[str, Any], vf: dict[str, Any], bf: dict[str, Any]) -> list[str]:
    req_terms = {term for term in rf["terms"] if len(term) >= 2}
    if not req_terms:
        return ["条款无可核验指标（待核）"]
    reasons = []
    if not req_terms <= vf["terms"]:
        reasons.append("厂商来料未覆盖条款关键指标词（待核）")
    if not req_terms <= bf["terms"]:
        reasons.append("入稿未覆盖条款关键指标词（待核）")
    return reasons


def _clause_hit(text: str, req_id: str, clause_label: str, id_re: re.Pattern[str]) -> bool:
    if id_re.search(text):
        return True
    label = str(clause_label or "").strip()
    if not label:
        return False
    for num in _CLAUSE_NUM_RE.findall(unicodedata.normalize("NFKC", text)):
        if num == label or label.startswith(num + ".") or num.startswith(label + "."):
            return True
    return False


def _best_match(
    segs: list[dict[str, str]],
    feats: list[dict[str, Any]],
    rf: dict[str, Any],
    req_id: str,
    clause_label: str,
    is_vendor: bool,
) -> tuple[int | None, str]:
    id_re = re.compile(rf"(?<![A-Za-z0-9-]){re.escape(req_id)}(?![A-Za-z0-9-])", re.I)
    scored = []
    for i, sf in enumerate(feats):
        expl = bool(id_re.search(segs[i]["text"]))
        clause = _clause_hit(segs[i]["text"], req_id, clause_label, id_re)
        mh = len(rf["models"] & sf["models"])
        nr = len(rf["nums"] & sf["nums"]) / len(rf["nums"]) if rf["nums"] else 0.0
        ts = len(rf["terms"] & sf["terms"]) / max(1, len(rf["terms"]))
        score = 0.45 * ts + 0.2 * nr + (0.3 if mh else 0) + (0.5 if (expl or clause) else 0)
        scored.append((score, i, expl, clause, mh, nr, ts))
    if not scored:
        return None, ""
    _, idx, expl, clause, mh, nr, ts = max(scored, key=lambda c: c[0])
    ok = (
        expl
        or clause
        or (bool(rf["models"]) and mh > 0 and (ts >= 0.15 or nr >= 0.34))
        or (ts >= 0.38 and (not rf["nums"] or nr > 0 or ts >= 0.5))
        or (not is_vendor and ts >= 0.30 and mh > 0)
        or (bool(rf["nums"]) and nr >= 0.5 and ts >= 0.10)
    )
    if not ok:
        return None, ""
    return idx, segs[idx]["text"]


def _checklist_report(
    cl_path: Path | None, items_out: list[dict[str, Any]], profiles: list[tuple[dict[str, Any], dict[str, Any]]]
) -> dict[str, Any]:
    keys = ("user_must_keep", "ownership_disputes", "missing_from_checklist", "duplicate_in_checklist", "cl_warnings")
    if cl_path is None:
        return {k: [] for k in keys}
    raw_items, item_map = _read_doc(cl_path, cl_path.name), {it["req_id"]: it for it in items_out}
    must_keep, disputes, groups = [], [], {}
    heads = ("序号", "条款", "编号", "项目", "内容", "要求", "状态")
    for raw in raw_items:
        s, loc = raw["text"].strip(), raw["location"]
        if not s or re.match(r"^#{1,6}\s", s) or re.fullmatch(r"[-*_]{3,}", s):
            continue
        if "|" in s and (loc.startswith("表格") or s.count("|") >= 2):
            cells = [c.strip() for c in s.strip("|").split("|") if c.strip()]
            if not cells or all(re.fullmatch(r":?-+:?", c) or c in heads for c in cells):
                continue
            s = " ".join(cells[1:] if cells[0].isdigit() else cells).strip()
        s = re.sub(r"^(?:[-*+]\s+(?:\[[ xX]\]\s*)?|\d+(?:[.)](?=\s)|、)\s*|[（(]\d+[）)]\s*)", "", s).lstrip()
        if not s:
            continue
        mf, ex_ids, matched = _features(s), set(), []
        for r, rf in profiles:
            rid = r["req_id"]
            hit = bool(re.search(rf"(?<![A-Za-z0-9-]){re.escape(rid)}(?![A-Za-z0-9-])", s, re.I))
            ts = len(rf["terms"] & mf["terms"]) / max(1, len(rf["terms"]))
            if hit:
                ex_ids.add(rid)
            if hit or ts >= 0.4 or (bool(rf["models"] & mf["models"]) and ts >= 0.2):
                matched.append(rid)
        reasons, owner = (["投标人签章/出具项，分工分歧"] if _BIDDER_RE.search(s) else []), "bidder"
        for mid in matched:
            st = str((item_map.get(mid) or {}).get("status") or "")
            if st == "received_not_in_bid":
                reasons.append(f"{mid} 已收未入稿归编标人")
            elif st == "in_bid_evidence_mismatch":
                owner = "human_review"
                reasons.append(f"{mid} 入稿不符需核分工")
        iid = f"UC-{len(must_keep) + 1:03d}"
        must_keep.append({"item_id": iid, "text": s, "location": loc, "keep": True, "matched_req_ids": matched})
        groups.setdefault(("EX", sorted(ex_ids)[0]) if ex_ids else ("TXT", s), []).append(iid)
        if reasons:
            disputes.append(
                {"item_id": iid, "text": s, "system_owner": owner, "user_kept": True, "reason": "；".join(reasons)}
            )
    dups = [{"item_ids": ids, "reason": "重复项，原文已保留"} for ids in groups.values() if len(ids) > 1]
    covered = {rid for e in must_keep for rid in e["matched_req_ids"]}
    mr = {
        "not_received": "自拟单未列且未收到来料，可补催原厂",
        "received_not_in_bid": "自拟单未列，材料已收未入稿，归编标人补稿勿催原厂",
        "in_bid_evidence_mismatch": "自拟单未列，入稿与来料不符，需核分工",
        "satisfied": "自拟单未列，三方对照已满足，无需催料",
        "undetermined": "自拟单未列，状态待人工核定，勿盲目催原厂",
    }
    missing = [
        {
            "req_id": it["req_id"],
            "clause_path": it["clause_path"],
            "status": it["status"],
            "owner": it["owner"],
            "reason": mr.get(str(it["status"]), "自拟单未覆盖"),
        }
        for it in items_out
        if it["req_id"] not in covered
    ]
    res = {"user_must_keep": must_keep, "ownership_disputes": disputes, "missing_from_checklist": missing}
    return {**res, "duplicate_in_checklist": dups, "cl_warnings": ([] if must_keep else ["自拟催料单为空"])}


def reconcile_vendor_materials(
    *,
    root: str | Path,
    project_id: str,
    lot_id: str,
    vendor_dir: str | Path | None = None,
    bid_docx: str | Path | None = None,
    user_checklist: str | Path | None = None,
) -> dict[str, Any]:
    """执行三方对照（0-LLM、严格只读，不落盘、不写库；导出由 CLI 层显式 --out 处理）。"""
    vdir = _check_path(vendor_dir, "vendor_dir", want_dir=True) if vendor_dir is not None else None
    bid_path = _check_path(bid_docx, "bid_docx", exts=frozenset({".docx"})) if bid_docx is not None else None
    cl_path = _check_path(user_checklist, "user_checklist", exts=CHECKLIST_EXTS) if user_checklist is not None else None
    data = _load_lot_data(Path(root), project_id, lot_id)
    reqs, skipped, unreadable = data["reqs"], [], []
    if vdir is not None:
        scan = _scan_vendor_dir(vdir)
        v_segs, warnings = scan["segments"], list(scan["warnings"])
        skipped, unreadable = scan["skipped"], scan["unreadable"]
    else:
        v_segs, warnings = [], ["未提供 --vendor-dir，来料缺失，标 undetermined 不误催"]
    if bid_path is not None:
        try:
            b_segs = _read_doc(bid_path, bid_path.name)
        except Exception as exc:
            raise InvalidInputError("投标稿 docx 读取失败", field="bid_docx") from exc
        if not b_segs:
            warnings.append("投标稿未提取到文本")
    else:
        b_segs = data["b_segs"]
        warnings.append("未传 --bid-docx，入稿参考库内偏离表" if b_segs else "未传 --bid-docx 且库内无偏离表")

    v_feats = [_features(s["text"]) for s in v_segs]
    b_feats = [_features(s["text"]) for s in b_segs]
    profiles = [(r, _features(f"{r['title']} {r['quote']}")) for r in reqs]
    items_out = []
    for r, rf in profiles:
        req_text = f"{r['title']} {r['quote']}"
        vi, v_text = _best_match(v_segs, v_feats, rf, r["req_id"], r.get("clause_label", ""), True)
        vs = f"{v_segs[vi]['source']}（{v_segs[vi]['location']}）" if vi is not None else ""
        bl = ""
        if vi is None:
            if vdir is None:
                st, ow, rs, ac = "undetermined", "human_review", "未提供厂商目录无法判断", "补 --vendor-dir 复核"
            elif _BIDDER_RE.search(req_text) or r["owner_hint"] in {"bidder", "business"}:
                st, ow, rs, ac = "undetermined", "bidder", "投标人出具/签章非厂商料", "编标人确认准备"
            else:
                seal = "（需盖章）" if r.get("seal") else ""
                st, ow, rs = "not_received", "vendor", "厂商目录未匹配到材料"
                ac = f"催原厂补证明{seal}（{r['clause_label'] or r['req_id']}）"
        else:
            vf = v_feats[vi]
            expected = rf["models"] or vf["models"]
            v_bind, v_bind_reason = _bind_device(rf["models"], r["title"], v_text, vf["models"])
            if v_bind != "bound":
                if v_bind == "mismatch":
                    st, ow, rs = "in_bid_evidence_mismatch", "human_review", v_bind_reason
                    ac = "核对厂商来料设备/型号（勿直接催厂商）"
                else:
                    st, ow, rs, ac = "undetermined", "human_review", v_bind_reason, "人工复核条款与厂商证据锚点"
            else:
                bi, b_text = _best_match(b_segs, b_feats, rf, r["req_id"], r.get("clause_label", ""), False)
                bl = f"{b_segs[bi]['source']} · {b_segs[bi]['location']}" if bi is not None else ""
                if bi is None and not b_segs and bid_path is None:
                    st, ow, rs, ac = "undetermined", "human_review", "来料找到但无稿核验入稿", "补 --bid-docx 确认"
                elif bi is None:
                    st, ow, rs, ac = "received_not_in_bid", "bidder", "已收未入稿", "交编标人补插（勿催厂商）"
                else:
                    bf = b_feats[bi]
                    b_bind, b_bind_reason = _bind_device(expected, r["title"], b_text, bf["models"])
                    if b_bind != "bound":
                        if b_bind == "mismatch":
                            st, ow, rs = "in_bid_evidence_mismatch", "human_review", b_bind_reason
                            ac = "核对修正入稿（勿直接催厂商）"
                        else:
                            st, ow, rs, ac = "undetermined", "human_review", b_bind_reason, "人工复核入稿证据锚点"
                    else:
                        req_claims = _claims(f"{r['title']} {r['quote']}")
                        v_claims, b_claims = _claims(v_text), _claims(b_text)
                        mism: list[str] = []
                        und: list[str] = []
                        if rf["models"] and vf["models"] and rf["models"].isdisjoint(vf["models"]):
                            mism.append(f"厂商来料型号 {sorted(vf['models'])[:3]} 与要求 {sorted(rf['models'])[:3]} 不符")
                        if expected and bf["models"] and expected.isdisjoint(bf["models"]):
                            mism.append(f"入稿型号 {sorted(bf['models'])[:3]} 与要求 {sorted(expected)[:3]} 不符")
                        if req_claims:
                            c_mism, c_und = _compare_claims(req_claims, v_claims, b_claims)
                            mism.extend(c_mism)
                            und.extend(c_und)
                        else:
                            und.extend(_evaluate_qualitative(rf, vf, bf))
                        v_neg = _negation_reason(v_text, req_text)
                        if v_neg:
                            mism.append(f"厂商来料含否定/不支持表述：{v_neg}")
                        b_neg = _negation_reason(b_text, req_text)
                        if b_neg:
                            mism.append(f"入稿含偏离/占位：{b_neg}")
                        mism, und = list(dict.fromkeys(mism)), list(dict.fromkeys(und))
                        if mism:
                            st, ow, rs = "in_bid_evidence_mismatch", "human_review", "；".join(mism)
                            ac = "核对修正入稿与来料证据（勿直接催厂商）"
                        elif und:
                            st, ow, rs = "undetermined", "human_review", "；".join(und)
                            ac = "人工复核条款、设备、单位与证据锚点"
                        else:
                            st, ow, rs, ac = "satisfied", "bidder", "来料与投标稿匹配", "无需催料"
        row = {"req_id": r["req_id"], "clause_path": r["clause_path"], "status": st, "owner": ow}
        row.update({"reason": rs, "next_action": ac, "vendor_source": vs, "bid_location": bl, "title": r["title"]})
        items_out.append(row)

    cl_res = _checklist_report(cl_path, items_out, profiles)
    warnings.extend(cl_res.pop("cl_warnings"))
    warnings += [f"已跳过 {len(data['excluded'])} 条排除条款"] if data["excluded"] else []
    warnings += [] if reqs else ["当前标段无有效招标要求"]
    by_status = {s: [it for it in items_out if it["status"] == s] for s in STATUSES}
    v_keys = ("req_id", "clause_path", "status", "next_action", "reason")
    v_reqs = [{k: it[k] for k in v_keys} for it in by_status["not_received"]]
    counts = {s: len(by_status[s]) for s in STATUSES}
    counts.update({"total": len(items_out), "vendor_request": len(v_reqs)})
    summary_zh = f"共 {counts['total']} 条：未收到 {counts['not_received']}（催料 {len(v_reqs)}）、漏插 {counts['received_not_in_bid']}、不符 {counts['in_bid_evidence_mismatch']}、满足 {counts['satisfied']}、待判 {counts['undetermined']}"
    anomalies: list[dict[str, Any]] = []
    if not counts["total"]:
        anomalies.append({"code": "NO_TENDER_REQUIREMENTS", "severity": "warning",
                          "evidence": "库内招标要求 total=0，空对照结果不可视为通过"})
    else:
        if counts["undetermined"]:
            anomalies.append({"code": "VENDOR_RECONCILE_UNDETERMINED", "severity": "warning",
                              "auto_fixable": False,
                              "evidence": f"存在 {counts['undetermined']} 条无法判断项，待人工核定"})
        if counts["in_bid_evidence_mismatch"]:
            anomalies.append({"code": "VENDOR_RECONCILE_EVIDENCE_MISMATCH", "severity": "warning",
                              "auto_fixable": False,
                              "evidence": f"存在 {counts['in_bid_evidence_mismatch']} 条入稿与要求/来料不符项"})
    out = {"ok": True, "project_id": _scope_id(project_id, "project_id"), "lot_id": _scope_id(lot_id, "lot_id")}
    out["read_only"], out["llm_calls"] = True, 0
    out["quality_gate"] = "warn" if anomalies else "pass"
    out["anomalies"] = anomalies
    out["next_actions"] = [] if counts["total"] else [
        {"action": "tender_ingest",
         "command": "tw --json tender ingest -p <PRJ> -l <LOT> --file <招标文件> --kind procurement --wait",
         "reason": "库内 0 招标要求，请先执行 tender ingest 拆标并导入要求后再做三方对照"}
    ]
    out["summary_zh"], out["counts"] = summary_zh, counts
    out.update({"items": items_out, "by_status": by_status, "vendor_request_list": v_reqs, **cl_res,
                "warnings": warnings})
    out["skipped_files"], out["unreadable_files"] = skipped, unreadable
    return out


def render_markdown_report(result: dict[str, Any]) -> str:
    """渲染人读 Markdown 报告（仅显式 --out *.md 时由 CLI 写出）。"""

    def cell(val: Any) -> str:
        return str(val if val not in (None, "") else "—").replace("|", "／").replace("\n", " ")

    lines = ["# 三方对照报告（只查不改）", f"- {result['summary_zh']}", "## 厂商催料建议（仅未收到）"]
    lines.extend(
        f"- {cell(v['req_id'])} {cell(v['clause_path'])}：{cell(v['next_action'])}"
        for v in result["vendor_request_list"]
    )
    for status in STATUSES:
        lines.extend(["", f"## {status}"])
        lines.extend(
            f"- {cell(it['req_id'])}｜{it['owner']}｜{cell(it['vendor_source'])}｜{cell(it['bid_location'])}｜{cell(it['next_action'])}"
            for it in result["by_status"][status]
        )
    for title, key, field in (
        ("用户必留项", "user_must_keep", "text"),
        ("归属争议", "ownership_disputes", "reason"),
        ("自拟单未覆盖项", "missing_from_checklist", "reason"),
        ("重复项", "duplicate_in_checklist", "reason"),
    ):
        lines.extend(["", f"## {title}"])
        lines.extend(f"- {cell(r[field])}" for r in result[key])
    return "\n".join(lines) + "\n"


__all__ = ["STATUSES", "reconcile_vendor_materials", "render_markdown_report"]
