"""Read-only XLSX deviation main-sheet structure recognition (deviation verify slice B).

Contract (branch gaw-deviation-sheet-v2): header cells match by normalized whole-cell alias
set or exact active-template headers only (no substring matching, no custom-column guessing);
sheet names are hints only (★技术偏离表 stays a main, ★▲佐证核对清单 is excluded
structurally, one sheet is never both); bounded whole-workbook scan with hard blocks on
header-only mains, conflicting key columns and two candidate mains. Pure functions only:
no filesystem, no database, no writes; failures are explicit blocking anomalies.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from typing import Any

MAX_HEADER_SCAN_ROWS = 8
MAX_SCAN_COLUMNS = 32
DATA_SCAN_ROWS_AFTER_HEADER = 24
_ANOMALY_CODE = "OFFICE_SCHEMA_ERROR"


def normalize_header_text(value: Any) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value if value is not None else ""))).casefold()


# Standard main-table headers shared with verify.py _standard_main_template (single source).
STANDARD_TENDER_SPEC_HEADERS: frozenset[str] = frozenset(
    {
        f"{p}{s}"
        for p in ("招标文件", "采购文件", "招标")
        for s in ("技术要求", "技术需求", "技术规格", "技术参数", "要求", "参数", "规格")
    }
    | {"技术参数及要求", "技术规格及要求"}
)
STANDARD_BID_SPEC_HEADERS: frozenset[str] = frozenset(
    {
        f"{p}{s}"
        for p in ("投标人", "投标方", "供应商")
        for s in ("应答", "响应", "技术应答", "技术响应", "应答内容", "响应内容")
    }
    | {"技术应答", "投标文件应答", "投标文件响应"}
)

# Whole-cell aliases aligned with exporter.py / deviation_template.py / risk.py / importer.py names.
_ROLE_ALIASES: dict[str, str] = {
    "seq": "序号 项次 编号",
    "clause_label": "条款号 条款编号 条目号 招标文件条目号 招标条款路径 招标条款路径与标记 条目 章节 位置",
    "tender_spec": "招标要求 招标规格 招标技术要求 技术要求 技术规格 招标参数 采购要求 采购需求 招标条款 需求 指标 招标原文 要求规格 技术参数要求 招标技术规格 招标技术需求 采购规格 技术需求 要求参数 "
    + " ".join(sorted(STANDARD_TENDER_SPEC_HEADERS)),
    "bid_spec": "我方应答 投标规格 投标应答 应答内容 应答 响应内容 响应情况 投标响应情况 应答情况 投标情况 响应答复 技术响应 投标响应 投标参数 响应规格 原厂应答 厂商应答 我方响应 当前应答 投标响应规格 应答规格 响应参数 投标应答内容 "
    + " ".join(sorted(STANDARD_BID_SPEC_HEADERS)),
    "bid_section_ref": "投标文件章节及条款号",
    "deviation_verdict": "偏离情况 偏离结论 是否偏离 偏离与否 响应偏离 偏离响应 响应及偏离 响应/偏离 偏离/响应 响应 偏离",
    "deviation_note": "偏离说明 偏离原因 偏差说明 备注 备注信息 备注及说明 补充说明 偏离备注 差异 说明 响应/偏离说明 备注说明",
    "evidence_ref": "页码 佐证 证据 证明 依据 材料",
    "group_title": "分组 设备名称 产品名称 货物名称 品目 子系统 分项名称",
}
_HEADER_ALIASES: dict[str, str] = {
    normalize_header_text(alias): role for role, joined in _ROLE_ALIASES.items() for alias in joined.split()
}
# ★▲佐证核对清单 evidence-page signature; instruction/example/sentence cells are never headers
# nor custom columns, while aliases/template-declared columns (偏离说明/响应/偏离说明/备注说明…) stay valid.
_CHECKLIST_SIG_TEXT = "重要标记 招标要求摘要 所需佐证材料 当前核验状态 对应依据/缺口说明"
_EVIDENCE_CHECKLIST_SIGNATURE = frozenset(_CHECKLIST_SIG_TEXT.split())
_REJECTED_PHRASES = (
    "示例",
    "步骤",
    "注意",
    "操作说明",
    "填写说明",
    "填表说明",
    "请复制",
    "请逐项",
    "请填写",
    "请按",
    "请在此",
    "请如实",
)
_PUNCT_RE = re.compile(r"[。;；]")
_DIGIT_RE = re.compile(r"^[0-9]+$")

_ACT_TEMPLATE = ("human", "检查模板设置后重试", "模板查询异常必须显式阻断")
_ACT_READ = ("human", "确认文件未损坏后重新导出", "工作簿读取异常必须阻断")
_ACT_SCAN = ("human", "确认工作表可读后重新导出", "工作表扫描异常必须显式阻断")
_ACT_DUAL = ("human", "仅保留一张偏离主表后重新核验", "双主表必须硬阻断，绝不降级")
_ACT_EXTRA = ("human", "清理多余偏离表样式工作表后重新核验", "疑似第二主表且结构无效")
_ACT_MISSING = ("agent", "按活动模板补齐缺失列后重新导出核验", "活动模板必备列必须全部满足")
_ACT_NOMAIN = ("human", "上传系统导出的偏离表后重新核验", "工作簿缺少结构合法的偏离主表")


def is_rejected_header_text(norm: str) -> bool:
    if not norm:
        return False
    return bool(_DIGIT_RE.fullmatch(norm) or _PUNCT_RE.search(norm)) or any(p in norm for p in _REJECTED_PHRASES)


def _action(actor: str, command: str, reason: str) -> dict[str, Any]:
    return {"actor": actor, "command": command, "reason": reason}


def header_role_for(value: Any) -> str | None:
    """Shared normalized header-to-role mapping for structure recognition and edited-file import."""
    return _HEADER_ALIASES.get(normalize_header_text(value))


def _blocking(evidence: str, target_id: str | None = None) -> dict[str, Any]:
    item: dict[str, Any] = {
        "code": _ANOMALY_CODE,
        "severity": "blocking",
        "auto_fixable": False,
        "user_message": "偏离表的工作表结构或表头不符合当前确认的表种要求，本次核验未通过；请按提示调整表头、补齐数据行或主表后重新上传核验。",
    }
    item.update(target_id=target_id, evidence=evidence)
    return item


def _result(
    ok: bool,
    main: Any,
    evidence_sheets: Any,
    anomalies: Any,
    actions: Any,
    *,
    mains: Any = None,
) -> dict[str, Any]:
    sheet, row = (main["sheet"], main["header_row"]) if main else (None, None)
    cols = dict(main["roles"]) if main else {}
    item = dict(ok=ok, main_sheet=sheet, main_header_row=row, main_columns=cols)
    main_list = list(mains) if mains is not None else ([main] if main else [])
    item["main_sheets"] = [
        {
            "sheet": m["sheet"],
            "domain": m.get("domain"),
            "header_row": m["header_row"],
            "columns": dict(m["roles"]),
            "row_norms": list(m.get("row_norms") or []),
        }
        for m in main_list
    ]
    item.update(evidence_sheets=list(evidence_sheets or []), anomalies=list(anomalies), actions=list(actions))
    return item


def _fail(msg: str, act: Any, tid: str | None = None, sheets: Any = None) -> dict[str, Any]:
    return _result(False, None, sheets, [_blocking(msg, tid)], [_action(*act)])


def standard_main_template() -> dict[str, Any]:
    """Standard main-sheet template shared with verify.py export gate."""
    return {
        "columns": [{"header": h, "role": "tender_spec"} for h in sorted(STANDARD_TENDER_SPEC_HEADERS)]
        + [{"header": h, "role": "bid_spec"} for h in sorted(STANDARD_BID_SPEC_HEADERS)]
    }


def _template_header_map(template: Mapping[str, Any]) -> tuple[dict[str, str], list[tuple[str, str, str]]]:
    mapping: dict[str, str] = {}
    required: list[tuple[str, str, str]] = []
    columns = template.get("columns") if isinstance(template, Mapping) else None
    for column in columns if isinstance(columns, list) else []:
        if not isinstance(column, Mapping):
            continue
        header = str(column.get("header") or column.get("title") or "").strip()
        norm = normalize_header_text(header)
        if not header or not norm or is_rejected_header_text(norm):
            continue
        role = str(column.get("role") or "").strip()
        custom = not role or role == "custom"
        mapping.setdefault(norm, f"text::{norm}" if custom else _HEADER_ALIASES.get(norm, role))
        required.append((header, "text", norm) if custom else (header, "role", role))
    return mapping, required


def _normalized_row_cells(row: Any) -> list[tuple[int, str]]:
    norms = [(col, normalize_header_text(v)) for col, v in enumerate(row or [], start=1)][:MAX_SCAN_COLUMNS]
    return [(col, norm) for col, norm in norms if norm]


def _bounded_rows(ws: Any, max_row: int) -> Any:
    return ws.iter_rows(min_row=1, max_row=max_row, max_col=MAX_SCAN_COLUMNS, values_only=True)


def _map_header_roles(cells: list[tuple[int, str]], template_map: Mapping[str, str]) -> dict[str, list[int]]:
    cols_by_role: dict[str, list[int]] = {}
    for col_no, norm in cells:
        role = _HEADER_ALIASES.get(norm)
        if role is None:
            if is_rejected_header_text(norm):
                continue
            role = template_map.get(norm)
        if role:
            cols_by_role.setdefault(role, []).append(col_no)
    return cols_by_role


def _has_key_data_row(ws: Any, header_row: int, header_norm: dict[int, str], tender_col: int, bid_col: int) -> bool:
    for row_index, row in enumerate(_bounded_rows(ws, header_row + DATA_SCAN_ROWS_AFTER_HEADER), start=1):
        if row_index <= header_row:
            continue
        cells = _normalized_row_cells(row)
        if not cells or all(header_norm.get(col) == norm for col, norm in cells):
            continue
        values = list(row)
        for col in (tender_col, bid_col):
            value = values[col - 1] if col <= len(values) else None
            if value is not None and str(value).strip():
                return True
    return False


_TECH_DOMAIN_WORDS = (
    "技术", "参数", "性能", "配置", "规格", "指标", "型号", "端口", "交换", "带宽", "吞吐",
    "设备", "硬件", "软件", "功能", "兼容", "检测", "服务器", "存储", "防火墙", "路由", "时延",
)
_COMMERCIAL_DOMAIN_WORDS = (
    "商务", "付款", "支付", "合同", "报价", "价格", "发票", "税", "保证金", "履约", "交货",
    "工期", "质保", "培训", "验收", "知识产权", "保密", "违约", "争议", "资格", "资质",
    "认证", "财务", "信用", "联合体", "投标人须知",
)


def _title_domain_hint(title: str) -> str | None:
    norm = normalize_header_text(title)
    has_tech = "技术" in norm
    has_biz = "商务" in norm or "资格" in norm or "资信" in norm
    if has_tech and not has_biz:
        return "technical"
    if has_biz and not has_tech:
        return "commercial"
    return None


def _infer_main_domain(title: str, ws: Any, header_row: int, roles: Mapping[str, Any]) -> str | None:
    hint = _title_domain_hint(title)
    if hint is not None:
        return hint
    tender_col = int(roles.get("tender_spec") or 0)
    if tender_col < 1:
        return None
    tech = biz = 0
    for row_index, row in enumerate(_bounded_rows(ws, header_row + 60), start=1):
        if row_index <= header_row:
            continue
        value = row[tender_col - 1] if tender_col <= len(row) else None
        text = normalize_header_text(value)
        if not text:
            continue
        tech += sum(1 for word in _TECH_DOMAIN_WORDS if word in text)
        biz += sum(1 for word in _COMMERCIAL_DOMAIN_WORDS if word in text)
    if tech > biz:
        return "technical"
    if biz > tech:
        return "commercial"
    return None


def _evaluate_sheet(ws: Any, template_map: Mapping[str, str]) -> dict[str, Any]:
    title = str(getattr(ws, "title", "") or "")
    header: tuple[int, dict[str, list[int]], dict[int, str], list[str]] | None = None
    conflict: dict[str, Any] | None = None
    evidence = False
    for row_index, row in enumerate(_bounded_rows(ws, MAX_HEADER_SCAN_ROWS), start=1):
        cells = _normalized_row_cells(row)
        if not cells:
            continue
        cols_by_role = _map_header_roles(cells, template_map)
        signature = sum(1 for _col, norm in cells if norm in _EVIDENCE_CHECKLIST_SIGNATURE)
        is_main_row = "tender_spec" in cols_by_role and "bid_spec" in cols_by_role
        if signature >= 2 and not is_main_row:
            evidence = True
            break
        duplicated = [role for role in ("tender_spec", "bid_spec") if len(cols_by_role.get(role, ())) > 1]
        if duplicated:
            conflict = {"row": row_index, "roles": duplicated, "cols": cols_by_role}
            break
        if is_main_row:
            header = (row_index, cols_by_role, {col: norm for col, norm in cells}, [norm for _c, norm in cells])
            break
    if header is not None:
        header_row, cols_by_role, header_norm, row_norms = header
        roles = {role: cols[0] for role, cols in cols_by_role.items()}
        if _has_key_data_row(ws, header_row, header_norm, roles["tender_spec"], roles["bid_spec"]):
            return {
                "sheet": title,
                "kind": "main",
                "domain": _infer_main_domain(title, ws, header_row, roles),
                "header_row": header_row,
                "roles": roles,
                "row_norms": row_norms,
            }
        reason = f"第 {header_row} 行表头下方无含招标要求/投标应答内容的数据行（仅表头或空白样式行）"
        return {"sheet": title, "kind": "blocked", "reason": reason}
    if conflict is not None:
        parts = []
        for role in conflict["roles"]:
            label = "招标要求列" if role == "tender_spec" else "投标应答列"
            cols_text = "、".join(f"第{col}列" for col in conflict["cols"][role])
            parts.append(f"{label}重复（{cols_text}）")
        return {"sheet": title, "kind": "blocked", "reason": f"第 {conflict['row']} 行表头{'；'.join(parts)}"}
    if evidence:
        return {"sheet": title, "kind": "evidence"}
    return {"sheet": title, "kind": "none"}


def _missing_template_requirements(required: list[tuple[str, str, str]], main: dict[str, Any]) -> list[str]:
    roles, row_norms = set(main["roles"]), set(main["row_norms"])
    missing = []
    for label, kind, key in required:
        if (kind == "role" and key not in roles) or (kind == "text" and key not in row_norms):
            missing.append(label)
    return missing


def _blocked_followup(item: dict[str, Any]) -> dict[str, Any]:
    if "数据行" in str(item.get("reason") or ""):
        return _action("agent", "在偏离主表填写数据或重新导出后上传核验", "仅表头空主表不能作为有效主表")
    return _action("human", "删除重复/冲突的表头列后重新核验", "关键表头列冲突必须显式修复")


def recognize_main_sheet(workbook: Any, *, template: Any = None, template_loader: Any = None) -> dict[str, Any]:
    template_map: dict[str, str] = {}
    required: list[tuple[str, str, str]] = []
    try:
        loaded = template_loader() if template_loader is not None else None
    except Exception as exc:
        return _fail(f"查询偏离表模板规格失败：{type(exc).__name__}；已阻断核验", _ACT_TEMPLATE)
    active = loaded if isinstance(loaded, Mapping) else template
    if not isinstance(active, Mapping):
        active = standard_main_template()
    template_map, required = _template_header_map(active)
    try:
        sheets = list(workbook.worksheets)
    except Exception as exc:
        return _fail(f"读取工作簿工作表失败：{type(exc).__name__}", _ACT_READ)
    evaluated: list[dict[str, Any]] = []
    for ws in sheets:
        title = str(getattr(ws, "title", "") or "")
        try:
            evaluated.append(_evaluate_sheet(ws, template_map))
        except Exception as exc:
            return _fail(f"扫描工作表「{title}」失败：{type(exc).__name__}；已中止识别", _ACT_SCAN, title or None)
    mains = [item for item in evaluated if item["kind"] == "main"]
    blocked = [item for item in evaluated if item["kind"] == "blocked"]
    evidence_sheets = [item["sheet"] for item in evaluated if item["kind"] == "evidence"]
    if len(mains) >= 2:
        known = {item.get("domain") for item in mains if item.get("domain") in {"technical", "commercial"}}
        missing_domains = [d for d in ("technical", "commercial") if d not in known]
        if len(mains) == 2 and len(missing_domains) == 1:
            for item in mains:
                if not item.get("domain"):
                    item["domain"] = missing_domains[0]
                    break
        elif len(mains) == 2 and not known:
            # 仅当表名与列内容都无法判别时才按常见顺序兜底；表种提示优先，交换表顺序仍按表种绑定。
            mains[0]["domain"] = "technical"
            mains[1]["domain"] = "commercial"
        domains = [item.get("domain") for item in mains]
        if len(mains) > 2 or len(set(domains)) != len(mains) or set(domains) != {"technical", "commercial"}:
            names = "、".join(f"「{item['sheet']}」({item.get('domain') or '未知'})" for item in mains)
            return _fail(
                f"同一工作簿识别到 {len(mains)} 张候选偏离主表：{names}；同一表种只允许一张，技术+商务双主表除外",
                _ACT_DUAL,
                None,
                evidence_sheets,
            )
    if mains:
        if blocked:
            extra = blocked[0]
            names = "、".join(f"「{item['sheet']}」" for item in mains)
            extra_msg = f"除偏离主表{names}外，「{extra['sheet']}」也呈偏离表表头但结构无效：{extra['reason']}"
            return _fail(extra_msg, _ACT_EXTRA, str(extra["sheet"]), evidence_sheets)
        missing_by: list[tuple[dict[str, Any], list[str]]] = []
        for item in mains:
            missing = _missing_template_requirements(required, item)
            if missing:
                missing_by.append((item, missing))
        if missing_by:
            main_missing, missing = missing_by[0]
            missing_msg = (
                f"活动模板必备列缺失：{'、'.join(missing)}"
                f"（主表「{main_missing['sheet']}」第 {main_missing['header_row']} 行表头）"
            )
            return _fail(missing_msg, _ACT_MISSING, str(main_missing["sheet"]), evidence_sheets)
        primary = next((item for item in mains if item.get("domain") == "technical"), mains[0])
        warnings: list[dict[str, Any]] = []
        std_headers = {"序号", "招标要求", "我方应答", "投标响应", "招标规格", "投标规格", "偏离情况", "偏离说明"}
        for m in mains:
            nonstd = [
                norm for norm in m.get("row_norms") or []
                if _HEADER_ALIASES.get(norm) in {"tender_spec", "bid_spec", "deviation_note"} and norm not in std_headers
            ]
            custom_name = m["sheet"] not in {"技术偏离表", "商务偏离表", "偏离表", "偏离表（工作稿）"}
            if nonstd or custom_name:
                warnings.append({
                    "code": "DEVIATION_HEADER_ALIAS_MAPPED",
                    "severity": "warning",
                    "sheet": m["sheet"],
                    "user_message": f"已按表头别名自动映射，请核对列对应关系（工作表「{m['sheet']}」已按内容识别表种与列）；若发现串列请改用标准表头。",
                })
        result = _result(True, primary, evidence_sheets, [], [], mains=mains)
        result["warnings"] = warnings
        return result
    if blocked:
        blocked_anomalies = [
            _blocking(f"工作表「{item['sheet']}」表头无效：{item['reason']}", str(item["sheet"])) for item in blocked
        ]
        followups = [_blocked_followup(item) for item in blocked]
        return _result(False, None, evidence_sheets, blocked_anomalies, followups)
    evidence_text = "未在工作簿中识别到结构合法的偏离主表"
    if evidence_sheets:
        evidence_text += f"（已按结构排除佐证清单页：{'、'.join(f'「{name}」' for name in evidence_sheets)}）"
    evidence_text += "；合法主表需在同一行唯一识别招标要求与投标应答列，且表头下方至少一行关键列有内容"
    return _fail(evidence_text, _ACT_NOMAIN, None, evidence_sheets)


_EXCEL_ERROR_TEXTS = frozenset({"#REF!", "#VALUE!", "#N/A", "#DIV/0!", "#NAME?", "#NUM!", "#NULL!"})
_VERDICT_ONLY_BARE = frozenset(
    [
        "无偏离",
        "无偏差",
        "正偏离",
        "负偏离",
        "部分偏离",
        "实质性偏离",
        "正偏差",
        "负偏差",
        "完全符合",
        "完全满足",
        "完全响应",
        "满足",
        "满足要求",
        "符合",
        "符合要求",
        "响应",
        "响应要求",
        "是",
        "ok",
        "yes",
    ]
)
_SEQ_NUMBER_RE = re.compile(r"^(?:第)?\d+(?:\.\d+)*[.、)）]?$")
_LABEL_HEADER_ROLES = frozenset({"tender_spec", "bid_spec", "clause_label", "seq", "deviation_verdict"})


def cell_text(value: Any) -> str:
    """Plain text of a cell value (incl. openpyxl CellRichText / TextBlock) with normalized spaces."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        raw = "".join(str(part.text) if getattr(part, "text", None) is not None else str(part) for part in value)
    elif hasattr(value, "text") and not isinstance(value, (str, bytes)):
        raw = str(value.text if value.text is not None else "")
    else:
        raw = str(value)
    return re.sub(r"\s+", " ", raw).strip()


def is_header_label_text(text: str) -> bool:
    return _HEADER_ALIASES.get(normalize_header_text(text)) in _LABEL_HEADER_ROLES


def _is_excel_error(text: str) -> bool:
    return re.sub(r"\s+", "", text).upper() in _EXCEL_ERROR_TEXTS


def _is_merged_continuation(ranges: list[Any], row_idx: int, col_idx: int) -> bool:
    return any(
        int(r.min_row) <= row_idx <= int(r.max_row)
        and int(r.min_col) <= col_idx <= int(r.max_col)
        and (row_idx, col_idx) != (int(r.min_row), int(r.min_col))
        for r in ranges
    )


def _is_valid_bid_cell_text(text: str, header_norms: set[str], is_response_ok: Any) -> bool:
    if not text or text.startswith("=") or _is_excel_error(text):
        return False
    if normalize_header_text(text) in header_norms or is_header_label_text(text):
        return False
    if _SEQ_NUMBER_RE.fullmatch(re.sub(r"\s+", "", text).strip("()（）[]【】").rstrip(".。")):
        return False
    tokens = [seg for seg in re.split(r"[\W_]+", unicodedata.normalize("NFKC", text).casefold()) if seg]
    if not tokens or all(seg in _VERDICT_ONLY_BARE for seg in tokens):
        return False
    return True if is_response_ok is None else bool(is_response_ok(text))


def collect_main_row_validity(
    ws: Any, *, header_row: int, tender_col: int, bid_col: int, is_response_ok: Any = None
) -> dict[str, Any]:
    """Read-only row audit below main-sheet header: non-empty tender anchor + substantive bid response."""
    audit: dict[str, Any] = dict(
        data_row_count=0, valid_row_count=0, missing_anchor_count=0, weak_response_count=0, invalid_samples=[]
    )
    if header_row < 1 or tender_col < 1 or bid_col < 1:
        return audit
    header_iter = ws.iter_rows(min_row=header_row, max_row=header_row, max_col=MAX_SCAN_COLUMNS, values_only=True)
    header_row_vals = next(iter(header_iter), ())
    header_by_col = {c: n for c, v in enumerate(header_row_vals, 1) if (n := normalize_header_text(v))}
    header_norms = set(header_by_col.values())
    ranges = list(getattr(getattr(ws, "merged_cells", None), "ranges", ()) or ())
    data_iter = ws.iter_rows(min_row=header_row + 1, max_col=MAX_SCAN_COLUMNS, values_only=True)
    for row_idx, row in enumerate(data_iter, header_row + 1):
        texts = [cell_text(v) for v in row]
        cells = [(col, norm) for col, val in enumerate(texts, 1) if (norm := normalize_header_text(val))]
        cont = _is_merged_continuation(ranges, row_idx, tender_col) or _is_merged_continuation(ranges, row_idx, bid_col)
        if not cells or cont or all(header_by_col.get(col) == norm for col, norm in cells):
            continue
        tender_text = texts[tender_col - 1] if tender_col <= len(texts) else ""
        bid_text = texts[bid_col - 1] if bid_col <= len(texts) else ""
        if (not tender_text or is_header_label_text(tender_text)) and (
            normalize_header_text(bid_text) in header_norms or is_header_label_text(bid_text)
        ):
            continue
        anchor_ok = bool(tender_text) and not tender_text.startswith("=") and not _is_excel_error(tender_text)
        response_ok = _is_valid_bid_cell_text(bid_text, header_norms, is_response_ok)
        audit["data_row_count"] += 1
        if anchor_ok and response_ok:
            audit["valid_row_count"] += 1
            continue
        audit["missing_anchor_count"] += 0 if anchor_ok else 1
        audit["weak_response_count"] += 0 if response_ok else 1
        if len(audit["invalid_samples"]) < 5:
            audit["invalid_samples"].append(f"第{row_idx}行招标='{tender_text[:24]}'/应答='{bid_text[:24]}'")
    return audit
