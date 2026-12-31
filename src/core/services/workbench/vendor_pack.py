"""REQ-03 traditional five-section vendor pack and six-column tracker."""

from __future__ import annotations

import io
import re
from typing import Any, cast

from core.services.workbench.common import _naturalize_pipe_text
from core.services.workbench.repository import json_load

SECTION_TITLES = (
    "一、制造厂家授权书",
    "二、产品资料与技术支持证明材料",
    "三、原厂承诺函与专项报告",
    "四、招标技术需求原文与点对点确认表",
    "五、配件/备品备件明细表",
)
MATERIAL_LABELS = {
    "brochure": "产品彩页/规格书",
    "test_report": "检测报告",
    "qualification_cert": "资质证书",
    "manufacturer_auth": "制造厂家授权书",
    "service_commitment": "原厂承诺函",
    "bom_config": "配件/备品备件明细",
    "case_study": "业绩/案例证明",
    "staff_cert": "人员证明材料",
    "solution_doc": "技术方案/专项报告",
    "commercial_quote": "报价文件",
    "other": "其他证明材料",
}
_ASSET_TYPE_SETS = {
    "brochure": {"brochure", "datasheet"},
    "test_report": {"test_report"},
    "qualification_cert": {"qualification_cert"},
    "solution_doc": {"generic_solution"},
    "other": {"other_public"},
}
_DIMENSION_CATEGORIES = (
    "彩页/选型",
    "资质能力及扩容单价",
    "物料/BOM",
    "偏离表模板及技术原文",
    "原厂授权",
    "原厂服务/质保与软件授权年限",
    "实施/POC",
    "原厂人员/案例",
    "商务分项报价、维保费率和续订费",
)
_LEVEL_LABELS = {
    "star_disqualify": "实质性条款",
    "triangle_key": "重要条款",
    "scoring": "评分项",
    "normal": "一般条款",
}
_TRACKER_STATUSES = {"已提供", "待提供", "部分提供", "须重开", "须清痕迹"}


def _category_for(row: dict[str, Any]) -> str:
    kind = str(row.get("material_kind") or "")
    text = f"{row.get('title') or ''} {row.get('source_quote') or ''}"
    if kind == "manufacturer_auth":
        return "项目专属授权类"
    if kind in {"brochure", "parameter_table"} or "彩页" in text or "选型" in text:
        return _DIMENSION_CATEGORIES[0]
    if kind in {"test_report", "qualification_cert"} or any(
        token in text for token in ("检测报告", "认证", "软著", "资质")
    ):
        return _DIMENSION_CATEGORIES[1]
    if kind == "bom_config" or "BOM" in text.upper() or "配置清单" in text or "备件" in text:
        return _DIMENSION_CATEGORIES[2]
    if "偏离" in text:
        return _DIMENSION_CATEGORIES[3]
    if kind == "service_commitment" or any(token in text for token in ("维保", "质保", "SLA", "服务承诺", "售后")):
        return _DIMENSION_CATEGORIES[5]
    if any(token in text for token in ("实施", "POC", "方案", "功能")):
        return _DIMENSION_CATEGORIES[6]
    if kind in {"case_study", "staff_cert"} or any(token in text for token in ("人员", "案例", "业绩")):
        return _DIMENSION_CATEGORIES[7]
    if kind == "commercial_quote" or any(token in text for token in ("报价", "续订", "续费", "维保比例")):
        return _DIMENSION_CATEGORIES[8]
    return _DIMENSION_CATEGORIES[3]


def _ph(value: Any, label: str) -> str:
    text = str(value or "").strip()
    return text if text else f"<待填：{label}>"


def _bidder_profile(conn: Any, scope: Any) -> dict[str, str]:
    profile: dict[str, Any] = {}
    extra: dict[str, Any] = {}
    try:
        row = conn.execute(
            "SELECT * FROM project_bidder_profiles WHERE project_id=? AND lot_id=?", (scope.project_id, scope.lot_id)
        ).fetchone()
        if row is not None:
            profile = dict(row)
            extra = json_load(profile.get("extra_json"), {}) or {}
    except Exception:
        profile = {}
        extra = {}
    project_name = ""
    try:
        row = conn.execute("SELECT name FROM projects WHERE project_id=?", (scope.project_id,)).fetchone()
        if row is not None:
            project_name = str(row["name"] or "")
    except Exception:
        project_name = ""
    lot_name = ""
    try:
        row = conn.execute(
            "SELECT name FROM lots WHERE project_id=? AND lot_id=?", (scope.project_id, scope.lot_id)
        ).fetchone()
        if row is not None:
            lot_name = str(row["name"] or "")
    except Exception:
        lot_name = ""

    def _extra(*keys: str) -> str:
        for key in keys:
            value = extra.get(key)
            if value is not None and str(value).strip():
                return str(value).strip()
        return ""

    return {
        "purchaser": _extra("purchaser", "purchaser_name", "tenderer", "buyer", "招标人", "采购人"),
        "project_name": _extra("project_name", "项目名称") or project_name,
        "project_code": _extra("project_code", "tender_code", "项目编号", "招标编号"),
        "lot_no": _extra("lot_no", "lot_name", "package_no", "分包号") or lot_name,
        "bidder_name": str(profile.get("bidder_name") or "").strip() or _extra("bidder_name"),
        "bidder_address": _extra("bidder_address", "registered_address", "address", "营业执照地址"),
        "unified_credit_code": str(profile.get("unified_credit_code") or "").strip(),
        "legal_representative": str(profile.get("legal_representative") or "").strip(),
        "authorized_contact": str(profile.get("authorized_contact") or "").strip(),
        "authorized_phone": str(profile.get("authorized_phone") or "").strip(),
        "bid_deadline_iso": str(profile.get("bid_deadline_iso") or "").strip(),
        "bid_validity": _extra("bid_validity", "bid_validity_days", "投标有效期"),
        "warranty_period": _extra("warranty_period", "warranty", "质保期"),
        "delivery_period": _extra("delivery_period", "delivery", "交货期", "交付期"),
    }


def _infer_kind(row: dict[str, Any]) -> str:
    kind = str(row.get("material_kind") or "").strip()
    if kind:
        return kind
    text = f"{row.get('title') or ''} {row.get('source_quote') or ''}"
    if re.search(r"授权|代理授权|厂家授权|制造商授权", text):
        return "manufacturer_auth"
    if re.search(r"承诺函|质保|售后|服务承诺|驻场|维保", text):
        return "service_commitment"
    if re.search(r"检测报告|CNAS|CMA|测试报告|型式试验", text):
        return "test_report"
    if re.search(r"证书|认证|资质|3C|CCC|信创|入网许可", text):
        return "qualification_cert"
    if re.search(r"彩页|白皮书|规格书|产品手册|技术资料|说明书", text):
        return "brochure"
    if re.search(r"业绩|案例|合同复印件|用户证明", text):
        return "case_study"
    if re.search(r"人员|项目经理|工程师|社保|职称", text):
        return "staff_cert"
    if re.search(r"备件|备品|配件|易损件|耗材", text):
        return "bom_config"
    if re.search(r"方案|架构|设计|专项报告|实施", text):
        return "solution_doc"
    return "brochure"


def _clean_text(value: Any) -> str:
    text = str(value or "")
    if "|" in text:
        text = re.sub(r"\s*\|\s*", "；", text)
        text = re.sub(r"；{2,}", "；", text).strip("； ")
    text = re.sub(r"\b(?:REQ|GAP|ROW|DOC|BND|AST|VID)-[A-Za-z0-9-]+\b", "", text)
    text = re.sub(r"\[(?:normal|star_disqualify|triangle_key|scoring)\]", "", text)
    # T655 observation: AST-* asset ids are stripped above; drop residual empty brackets.
    text = re.sub(r"[（(]\s*[）)]", "", text)
    text = re.sub(r"\s+([，。；：、])", r"\1", text)
    text = re.sub(r"；\s*；+", "；", text)
    return re.sub(r"[ \t]+", " ", text).strip()


def _group_of(row: dict[str, Any]) -> str:
    value = str(row.get("product_group") or "").strip()
    if value:
        return value
    text = f"{row.get('title') or ''} {row.get('source_quote') or ''}"
    match = re.search(
        r"([\u4e00-\u9fffA-Za-z0-9·-]{1,16}(?:交换机|服务器|存储|防火墙|路由器|网关|平台|系统|终端|数据库|机柜|UPS|电源|模块|设备))",
        text,
    )
    return match.group(1) if match else "通用产品"


def _vendor_names(conn: Any, scope: Any) -> dict[str, str]:
    try:
        return {
            str(row["vendor_id"]): str(row["display_name"] or row["vendor_id"])
            for row in conn.execute(
                "SELECT vendor_id,display_name FROM vendor_parties WHERE project_id=? AND lot_id=? AND deleted_at IS NULL",
                (scope.project_id, scope.lot_id),
            )
        }
    except Exception:
        return {}


def _collect_rows(
    conn: Any, scope: Any, *, vendor_id: str | None, scope_filter: str, product_group: str | None,
    allow_fallback: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    from core.services.workbench.vendors import effective_vendor_assignments

    names = _vendor_names(conn, scope)
    rows = effective_vendor_assignments(conn, scope, vendor_id)
    rows = [row for row in rows if str(row.get("state") or "") != "needs_sync"]
    if product_group:
        rows = [row for row in rows if _group_of(row) == product_group]
    if not rows and allow_fallback:
        # Fallback to current technical requirements when assignments are not seeded.
        sql = (
            "SELECT * FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1 "
            "AND requirement_domain!='commercial' ORDER BY COALESCE(source_order,999999),req_id"
        )
        for req in conn.execute(sql, (scope.project_id, scope.lot_id)).fetchall():
            item = dict(req)
            rows.append(
                {
                    "req_id": item["req_id"],
                    "requirement_revision": int(item["revision"]),
                    "owner": "vendor",
                    "vendor_id": vendor_id or next(iter(names), None),
                    "material_kind": item.get("material_kind"),
                    "state": "confirmed",
                    "product_group": item.get("product_group"),
                    "vendor_scope": item.get("vendor_scope"),
                    "clause_label": item.get("clause_label"),
                    "title": item.get("title"),
                    "requirement_level": item.get("requirement_level"),
                    "original_marker": item.get("original_marker"),
                    "score_points": item.get("score_points"),
                    "source_quote": item.get("source_quote") or item.get("title"),
                }
            )
        if scope_filter == "product_group" and product_group:
            rows = [row for row in rows if _group_of(row) == product_group]
    for row in rows:
        row["material_kind"] = _infer_kind(row)
        row["product_group"] = _naturalize_pipe_text(_group_of(row))
        row["title"] = _naturalize_pipe_text(row.get("title"))
        row["source_quote"] = _naturalize_pipe_text(row.get("source_quote"))
    # stable order by product group and clause
    rows.sort(
        key=lambda item: (
            str(item.get("product_group") or ""),
            str(item.get("clause_label") or ""),
            str(item.get("req_id") or ""),
        )
    )
    return rows, names


def _bindings_with_assets(core: Any, conn: Any, scope: Any, *, reusable_only: bool = False) -> list[dict[str, Any]]:
    try:
        sql = "SELECT * FROM project_asset_bindings WHERE project_id=? AND lot_id=?"
        params: list[Any] = [scope.project_id, scope.lot_id]
        if reusable_only:
            sql += " AND reuse_verdict='reusable'"
        bind_rows = [dict(row) for row in conn.execute(sql + " ORDER BY bound_at,binding_id", tuple(params)).fetchall()]
    except Exception:
        return []
    result = []
    try:
        from core.storage.assets_db import AssetPoolRepository

        repo = AssetPoolRepository(core.projects_root)
        if repo.db_path.exists():
            repo.initialize()
            for binding in bind_rows:
                asset = repo.get_asset(str(binding.get("asset_id") or ""))
                if asset is not None:
                    result.append({**binding, "asset": asset})
    except Exception:
        pass
    return result


def _reusable_bindings(core: Any, conn: Any, scope: Any) -> list[dict[str, Any]]:
    return _bindings_with_assets(core, conn, scope, reusable_only=True)


def _is_covered_by_asset(row: dict[str, Any], bindings: list[dict[str, Any]], names: dict[str, str]) -> bool:
    kind = str(row.get("material_kind") or "")
    allowed_types = _ASSET_TYPE_SETS.get(kind, set())
    if not allowed_types:
        return False
    vendor_id = str(row.get("vendor_id") or "")
    vendor_name = names.get(vendor_id, "")
    group = str(row.get("product_group") or "")
    for binding in bindings:
        if str(binding.get("reuse_verdict") or "") != "reusable":
            continue
        asset = binding.get("asset") or {}
        asset_type = str(asset.get("asset_type") or binding.get("asset_type") or "")
        if asset_type not in allowed_types:
            continue
        b_vendor_id = str(binding.get("vendor_id") or "")
        b_vendor_name = str(binding.get("vendor_name") or asset.get("vendor_name") or "")
        if vendor_id and b_vendor_id and b_vendor_id != vendor_id:
            if not vendor_name or b_vendor_name != vendor_name:
                continue
        elif vendor_name and b_vendor_name and b_vendor_name != vendor_name and not b_vendor_id:
            continue
        b_group = str(binding.get("product_group") or "")
        if group and b_group and b_group != group:
            continue
        return True
    return False


def build_pack_model(
    core: Any,
    conn: Any,
    scope: Any,
    *,
    vendor_id: str | None = None,
    mode: str = "request",
    scope_filter: str = "all",
    product_group: str | None = None,
    actor_name: str = "",
) -> dict[str, Any]:
    rows, names = _collect_rows(
        conn, scope, vendor_id=vendor_id, scope_filter=scope_filter, product_group=product_group,
        allow_fallback=vendor_id is None,
    )
    bindings = _reusable_bindings(core, conn, scope)
    all_bindings = _bindings_with_assets(core, conn, scope)
    profile = _bidder_profile(conn, scope)
    auth_rows: list[dict[str, Any]] = []
    product_rows: list[dict[str, Any]] = []
    commitment_rows: list[dict[str, Any]] = []
    parts_rows: list[dict[str, Any]] = []
    deducted = 0
    for row in rows:
        kind = row["material_kind"]
        if kind == "manufacturer_auth":
            auth_rows.append(row)
        elif kind in {"service_commitment", "case_study", "staff_cert", "commercial_quote"}:
            commitment_rows.append(row)
        elif kind == "bom_config":
            parts_rows.append(row)
        else:
            if _is_covered_by_asset(row, bindings, names):
                deducted += 1
                continue
            product_rows.append(row)
    # Also include explicit spare parts keywords in section 5 if not already.
    for row in rows:
        if (
            row["material_kind"] != "bom_config"
            and row not in parts_rows
            and re.search(
                r"备件|备品|配件|易损件|耗材|电源模块|光模块",
                f"{row.get('title') or ''} {row.get('source_quote') or ''}",
            )
        ):
            parts_rows.append(row)
    # Deviation responses keyed by req_id.
    dev_by_req: dict[str, dict[str, Any]] = {}
    try:
        for dev in conn.execute(
            "SELECT c.row_id,c.current_revision,c.domain,c.readiness,r.req_id,d.response_text,d.body_json "
            "FROM deviation_current c JOIN deviation_rows_v11 d ON d.project_id=c.project_id "
            "AND d.lot_id=c.lot_id AND d.row_id=c.row_id AND d.revision=c.current_revision "
            "LEFT JOIN v11_requirements r ON r.project_id=c.project_id AND r.lot_id=c.lot_id "
            "AND r.req_id=d.req_id AND r.is_current=1 "
            "WHERE c.project_id=? AND c.lot_id=? AND c.is_deleted=0",
            (scope.project_id, scope.lot_id),
        ).fetchall():
            if dev["req_id"]:
                body = json_load(dev["body_json"], {}) or {}
                dev_by_req[str(dev["req_id"])] = {
                    "response_text": str(dev["response_text"] or ""),
                    "readiness": str(dev["readiness"] or ""),
                    "note": str(body.get("deviation_note") or ""),
                    "flag": str(body.get("deviation_flag") or ""),
                }
    except Exception:
        pass
    technical_rows = [row for row in rows if row["material_kind"] != "commercial_quote"]
    reusable_assets: list[dict[str, Any]] = []
    caution_assets: list[dict[str, Any]] = []
    for binding in all_bindings:
        asset = binding.get("asset") or {}
        item = {
            "asset_id": str(binding.get("asset_id") or asset.get("asset_id") or ""),
            "title": str(asset.get("title") or binding.get("notes") or binding.get("asset_type") or ""),
            "vendor_name": str(binding.get("vendor_name") or asset.get("vendor_name") or ""),
            "product_model": str(binding.get("product_model") or asset.get("product_model") or ""),
            "product_group": str(binding.get("product_group") or ""),
            "reuse_verdict": str(binding.get("reuse_verdict") or ""),
        }
        if item["reuse_verdict"] == "reusable":
            reusable_assets.append(item)
        elif item["reuse_verdict"] in {"clean_trace_then_reuse", "must_reissue"}:
            caution_assets.append(item)
    return {
        "rows": rows,
        "names": names,
        "auth": auth_rows,
        "product": product_rows,
        "commitment": commitment_rows,
        "parts": parts_rows,
        "deducted": deducted,
        "technical": technical_rows,
        "dev": dev_by_req,
        "mode": mode,
        "scope": scope_filter,
        "vendor_id": vendor_id,
        "product_group": product_group,
        "actor": actor_name,
        "bidder_profile": profile,
        "reusable_assets": reusable_assets,
        "caution_assets": caution_assets,
        "bindings": all_bindings,
    }


def build_pack_docx(model: dict[str, Any], core: Any = None) -> bytes:
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.enum.text import WD_COLOR_INDEX
    from docx.oxml.ns import qn
    from docx.shared import Cm, Pt, RGBColor

    document = Document()
    section = document.sections[0]
    section.page_width, section.page_height = Cm(21), Cm(29.7)
    style = cast(Any, document.styles["Normal"])
    style.font.name = "微软雅黑"
    style.font.size = Pt(10.5)
    style.font.color.rgb = RGBColor(0, 0, 0)
    fonts = style._element.get_or_add_rPr().get_or_add_rFonts()
    fonts.set(qn("w:eastAsia"), "微软雅黑")

    def _style_run(run: Any, *, bold: bool = False, size: float = 10.5, yellow: bool = False) -> None:
        run.font.name = "微软雅黑"
        cast(Any, run)._element.get_or_add_rPr().get_or_add_rFonts().set(qn("w:eastAsia"), "微软雅黑")
        run.font.size = Pt(size)
        run.font.bold = bold
        run.font.color.rgb = RGBColor(0, 0, 0)
        if yellow:
            run.font.highlight_color = WD_COLOR_INDEX.YELLOW

    def heading(text: str) -> None:
        p = document.add_paragraph()
        p.paragraph_format.space_before = Pt(10)
        p.paragraph_format.space_after = Pt(4)
        run = p.add_run(text)
        _style_run(run, bold=True, size=14)

    def para(text: str, *, yellow: bool = False) -> None:
        p = document.add_paragraph()
        p.paragraph_format.space_after = Pt(3)
        run = p.add_run(_clean_text(text))
        _style_run(run, yellow=yellow)

    def table(headers: list[str], data_rows: list[list[Any]], *, highlight_col: int | None = None) -> None:
        tbl = document.add_table(rows=1, cols=len(headers))
        tbl.style = "Table Grid"
        for idx, header in enumerate(headers):
            cell = tbl.rows[0].cells[idx]
            cell.text = ""
            run = cell.paragraphs[0].add_run(header)
            _style_run(run, bold=True, size=10)
        for data in data_rows:
            cells = tbl.add_row().cells
            for idx, value in enumerate(data[: len(headers)]):
                text = _clean_text(value)
                cell = cells[idx]
                cell.text = ""
                p = cell.paragraphs[0]
                p.alignment = WD_ALIGN_PARAGRAPH.LEFT
                run = p.add_run(text)
                yellow = (
                    highlight_col is not None
                    and idx == highlight_col
                    and text in {"待补充", "未提供", "待确认", "缺佐证材料", "待提供"}
                )
                _style_run(run, size=10, yellow=yellow)

    mode = str(model.get("mode") or "request")
    scope = str(model.get("scope") or "all")
    names = model.get("names") or {}
    mode_label = "整改" if mode == "rectify" else "准备"
    # 一、制造厂家授权书
    heading(SECTION_TITLES[0])
    profile = model.get("bidder_profile") or {}
    para(f"致：{_ph(profile.get('purchaser'), '招标人抬头')}")
    para(f"项目名称：{_ph(profile.get('project_name'), '项目名称')}")
    para(f"项目编号：{_ph(profile.get('project_code'), '项目编号')}；分包号：{_ph(profile.get('lot_no'), '分包号')}")
    para(
        f"被授权人/投标人全称：{_ph(profile.get('bidder_name'), '被授权人全称')}；"
        f"营业执照地址：{_ph(profile.get('bidder_address'), '营业执照地址')}"
    )
    para(
        f"统一社会信用代码：{_ph(profile.get('unified_credit_code'), '统一社会信用代码')}；"
        f"法定代表人：{_ph(profile.get('legal_representative'), '法定代表人')}"
    )
    para(
        f"授权代表/联系人：{_ph(profile.get('authorized_contact'), '授权代表')}；"
        f"联系电话：{_ph(profile.get('authorized_phone'), '联系电话')}"
    )
    para(
        f"投标有效期：{_ph(profile.get('bid_validity'), '投标有效期')}；"
        f"质保期：{_ph(profile.get('warranty_period'), '质保期')}；"
        f"交付期：{_ph(profile.get('delivery_period'), '交付期')}",
        yellow=True,
    )
    para("盖章与有效期红线：请由制造厂家加盖公章或鲜章，并确保授权有效期覆盖投标有效期。", yellow=True)
    if model["auth"]:
        para(f"请按以下清单提供制造厂家授权书原件或加盖鲜章的扫描件（{mode_label}模式）：")
        data = []
        for idx, row in enumerate(model["auth"], start=1):
            vendor = names.get(str(row.get("vendor_id") or ""), "相关原厂")
            data.append(
                [
                    str(idx),
                    vendor,
                    row.get("product_group") or "",
                    row.get("title") or "",
                    row.get("source_quote") or row.get("title") or "",
                    "待提供",
                ]
            )
        table(["序号", "制造厂家", "产品分组", "材料名称", "授权要求原文", "状态"], data, highlight_col=5)
    else:
        para("本包暂无制造厂家授权书差量要求。如招标文件另有授权要求，请按原厂授权模板逐项出具并加盖鲜章。")
    # 二、产品资料与技术支持证明材料
    heading(SECTION_TITLES[1])
    para(
        f"以下为产品资料与技术支持证明材料差量清单（{mode_label}模式，已合并原厂分工与回稿概览信息，"
        f"自动扣除已绑定复用公共资产 {int(model.get('deducted') or 0)} 项，仅列尚需提供的差量材料）："
    )
    if model["product"]:
        data = []
        for idx, row in enumerate(model["product"], start=1):
            vendor = names.get(str(row.get("vendor_id") or ""), "相关原厂")
            data.append(
                [
                    str(idx),
                    vendor,
                    row.get("product_group") or "",
                    row.get("title") or "",
                    MATERIAL_LABELS.get(row["material_kind"], "证明材料"),
                    row.get("source_quote") or row.get("title") or "",
                    "待提供",
                ]
            )
        table(["序号", "责任原厂", "产品分组", "材料名称", "材料类别", "对应技术要求", "状态"], data, highlight_col=6)
    else:
        para(
            "本包产品资料与技术支持证明材料差量已全部由公共资产池复用覆盖，无需重复提供；请保持证明材料有效期覆盖投标截止日。"
        )
    if model["deducted"]:
        para(f"说明：已自动扣除 {model['deducted']} 项已绑定且判定为可复用的公共资产，不再重复列入本差量清单。")
    reusable_assets = model.get("reusable_assets") or []
    if reusable_assets:
        items = "；".join(
            f"{item['vendor_name']} {item['product_model']} {item['title']}（{item['asset_id']}）"
            for item in reusable_assets[:20]
        )
        para(f"已复用公共池资产（无需重复提供）：{items}。")
    caution_assets = model.get("caution_assets") or []
    if caution_assets:
        items = "；".join(
            f"{'需清痕迹' if item['reuse_verdict'] == 'clean_trace_then_reuse' else '须重开'}："
            f"{item['vendor_name']} {item['product_model']} {item['title']}（{item['asset_id']}）"
            for item in caution_assets[:20]
        )
        para(f"需清痕迹/须重开项：{items}。", yellow=True)
    # 三、原厂承诺函与专项报告
    heading(SECTION_TITLES[2])
    if model["commitment"]:
        para("请原厂出具以下承诺函或专项报告，承诺内容应覆盖对应条款全文并加盖原厂公章：")
        data = []
        for idx, row in enumerate(model["commitment"], start=1):
            vendor = names.get(str(row.get("vendor_id") or ""), "相关原厂")
            data.append(
                [
                    str(idx),
                    vendor,
                    row.get("product_group") or "",
                    row.get("title") or "",
                    row.get("source_quote") or row.get("title") or "",
                    MATERIAL_LABELS.get(row["material_kind"], "专项报告"),
                    "待提供",
                ]
            )
        table(["序号", "责任原厂", "产品分组", "材料名称", "承诺/报告要求原文", "类型", "状态"], data, highlight_col=6)
    else:
        para("本包暂无独立原厂承诺函与专项报告差量要求；如评审需要，请按第四章确认表逐项补充原厂承诺。")
    # 四、招标技术需求原文与点对点确认表
    heading(SECTION_TITLES[3])
    para("请原厂/投标团队对以下招标技术需求原文逐条点对点确认，说明偏离情况及佐证材料；黄色高亮为尚待补充确认的事项。")
    data = []
    dev = model.get("dev") or {}
    for idx, row in enumerate(model.get("technical") or [], start=1):
        req_id = str(row.get("req_id") or "")
        dev_item = dev.get(req_id) or {}
        response = str(dev_item.get("response_text") or "").strip()
        if not response:
            response = "待确认"
        note = str(dev_item.get("note") or "").strip()
        level = str(row.get("requirement_level") or "normal")
        original_marker = str(row.get("original_marker") or "").strip()
        if original_marker in {"★", "▲", "#"}:
            marker = original_marker
        else:
            marker = _LEVEL_LABELS.get(level, "一般条款")
        clause = f"{row.get('clause_label') or ''} {marker}".strip()
        score_points = row.get("score_points")
        if score_points not in {None, "", 0}:
            clause = f"{clause}（{score_points}分）".strip()
        evidence = MATERIAL_LABELS.get(row["material_kind"], "证明材料")
        data.append(
            [
                str(idx),
                clause,
                row.get("source_quote") or row.get("title") or "",
                row.get("title") or "",
                response,
                note or ("待补充" if not response else ""),
                evidence,
            ]
        )
    if not data:
        data.append(["1", "", "本包暂无技术需求条款，请核对招标文件第四章", "", "待确认", "待补充", "证明材料"])
    table(
        ["序号", "条款位置", "招标技术需求原文", "需求摘要", "点对点确认/投标响应", "偏离说明", "佐证材料"],
        data,
        highlight_col=5,
    )
    # 五、配件/备品备件明细表
    heading(SECTION_TITLES[4])
    if model["parts"]:
        para("请按下表提供配件、备品备件明细及分项报价，并注明是否包含在主机质保范围内：")
        data = []
        for idx, row in enumerate(model["parts"], start=1):
            vendor = names.get(str(row.get("vendor_id") or ""), "相关原厂")
            data.append(
                [
                    str(idx),
                    vendor,
                    row.get("product_group") or "",
                    row.get("title") or "",
                    row.get("source_quote") or row.get("title") or "",
                    "待提供",
                ]
            )
        table(["序号", "适用原厂", "适用设备/产品", "备件名称", "规格/要求", "备注"], data, highlight_col=5)
    else:
        para("本包暂无单独列出的配件/备品备件要求，请按主机配置清单及原厂标准配置执行。")
    _ = scope, model.get("actor")
    try:
        from core.services.workbench.artifacts import _apply_clean_core_properties

        _apply_clean_core_properties(
            document,
            "需厂商提供材料需求清单" if mode == "request" else "原厂材料整改清单",
        )
    except Exception:
        pass
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def build_tracker_xlsx(
    core: Any,
    conn: Any,
    scope: Any,
    *,
    vendor_id: str | None = None,
    scope_filter: str = "all",
    product_group: str | None = None,
) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from core.services.excel_export import safe_write

    # The tracker must keep every requirement row: rows already covered by a
    # bound reusable asset stay listed and are marked "已提供" instead of being
    # deducted out of the pack model's product diff list.
    rows, names = _collect_rows(
        conn, scope, vendor_id=vendor_id, scope_filter=scope_filter, product_group=product_group
    )
    profile = _bidder_profile(conn, scope)
    deadline = str(profile.get("bid_deadline_iso") or "")
    bindings = _bindings_with_assets(core, conn, scope)
    files_by_vendor: dict[str, list[dict[str, Any]]] = {}
    try:
        for frow in conn.execute(
            "SELECT * FROM vendor_files_v11 WHERE project_id=? AND lot_id=? "
            "AND revision=(SELECT MAX(r.revision) FROM vendor_files_v11 r "
            "WHERE r.project_id=vendor_files_v11.project_id AND r.lot_id=vendor_files_v11.lot_id "
            "AND r.file_id=vendor_files_v11.file_id)",
            (scope.project_id, scope.lot_id),
        ).fetchall():
            files_by_vendor.setdefault(str(frow["vendor_id"]), []).append(dict(frow))
    except Exception:
        files_by_vendor = {}
    deadline10 = str(deadline or "")[:10]
    seen_req: set[str] = set()
    unique_rows: list[dict[str, Any]] = []
    for row in rows:
        rid = str(row.get("req_id") or id(row))
        if rid in seen_req:
            continue
        seen_req.add(rid)
        unique_rows.append(row)

    def _trace_note(binding: dict[str, Any]) -> str:
        audit = binding.get("trace_audit_json")
        trace_audit: dict[str, Any] = {}
        if isinstance(audit, str):
            trace_audit = json_load(audit, {}) or {}
        elif isinstance(audit, dict):
            trace_audit = audit
        trace_scan = trace_audit.get("trace_scan") or (binding.get("asset") or {}).get("trace_scan") or {}
        findings = trace_scan.get("trace_findings") or trace_scan.get("traces") or []
        if findings:
            first = findings[0] if isinstance(findings[0], dict) else {}
            spot = {"cover": "封面", "header": "页眉", "footer": "页脚", "body": "正文"}.get(
                str(first.get("spot") or ""), str(first.get("spot") or "正文")
            )
            return (
                f"第{int(first.get('page_no') or 1)}页{spot}检出痕迹"
                f"「{str(first.get('excerpt') or first.get('term') or '')[:40]}」，清理后可复用"
            )
        return "检出第三方痕迹，清理后可复用"

    def _binding_note(binding: dict[str, Any], verdict: str) -> str:
        asset = binding.get("asset") or {}
        asset_id = str(binding.get("asset_id") or asset.get("asset_id") or "")
        if verdict == "reusable":
            return f"已复用公共资产 {asset_id}"
        if verdict == "clean_trace_then_reuse":
            return _trace_note(binding)
        if verdict == "must_reissue":
            valid_until = str(asset.get("valid_until") or "")[:10]
            if valid_until and deadline10 and valid_until < deadline10:
                return f"有效期至 {valid_until}，早于开标日 {deadline10}，须重开"
            if (
                asset.get("asset_type") in {"manufacturer_auth", "project_commitment", "project_specific_declaration"}
                or not asset
            ):
                return "项目专属材料须以当前投标主体重开"
            return "型号不匹配或材料失效，须重开"
        return f"公共池缺失，须补充提供（{asset_id or '待建档'}）"

    def status_for(row: dict[str, Any]) -> tuple[str, str]:
        kind = str(row.get("material_kind") or "")
        allowed_types = _ASSET_TYPE_SETS.get(kind, set())
        row_vendor_id = str(row.get("vendor_id") or "")
        row_vendor_name = names.get(row_vendor_id, "")
        group = str(row.get("product_group") or "")
        matching: list[dict[str, Any]] = []
        if allowed_types:
            for binding in bindings:
                asset = binding.get("asset") or {}
                b_vendor_id = str(binding.get("vendor_id") or "")
                b_vendor_name = str(binding.get("vendor_name") or asset.get("vendor_name") or "")
                if row_vendor_id and b_vendor_id and row_vendor_id != b_vendor_id:
                    if not (row_vendor_name and b_vendor_name and row_vendor_name == b_vendor_name):
                        continue
                elif not row_vendor_id and row_vendor_name and b_vendor_name and row_vendor_name != b_vendor_name:
                    continue
                b_group = str(binding.get("product_group") or "")
                if group and b_group and group != b_group:
                    continue
                asset_type = str(asset.get("asset_type") or binding.get("asset_type") or "")
                if asset_type not in allowed_types:
                    continue
                matching.append(binding)
        if matching:
            priority = {"must_reissue": 0, "clean_trace_then_reuse": 1, "missing_in_pool": 2, "reusable": 3}
            matching.sort(key=lambda item: priority.get(str(item.get("reuse_verdict") or ""), 9))
            chosen = matching[0]
            verdict = str(chosen.get("reuse_verdict") or "missing_in_pool")
            if verdict == "reusable":
                return "已提供", _binding_note(chosen, verdict)
            if verdict == "clean_trace_then_reuse":
                return "须清痕迹", _binding_note(chosen, verdict)
            if verdict == "must_reissue":
                return "须重开", _binding_note(chosen, verdict)
            return "待提供", _binding_note(chosen, verdict)
        req_id = str(row.get("req_id") or "")
        candidates = (
            files_by_vendor.get(row_vendor_id, [])
            if row_vendor_id
            else [item for values in files_by_vendor.values() for item in values]
        )
        kind_aliases = {
            "service_commitment": {"service_commitment", "vendor_service_commitment"},
            "brochure": {"brochure", "parameter_table", "datasheet"},
            "solution_doc": {"solution_doc", "generic_solution", "other"},
        }
        allowed_kinds = kind_aliases.get(kind, {kind})
        matched_files: list[dict[str, Any]] = []
        for frow in candidates:
            req_ids = json_load(frow.get("requirement_ids_json"), []) or []
            if req_id and req_id in [str(item) for item in req_ids]:
                matched_files.append(frow)
                continue
            if (
                kind
                and str(frow.get("material_kind") or "") in allowed_kinds
                and (not row_vendor_id or str(frow.get("vendor_id") or "") == row_vendor_id)
            ):
                matched_files.append(frow)
        if any(str(item.get("state") or "") == "qualified" for item in matched_files):
            return "已提供", f"原厂回传已核验（{str(matched_files[0].get('display_name') or '')}）"
        if matched_files:
            return "部分提供", f"已回传待核验（{str(matched_files[0].get('display_name') or '')}）"
        return "待提供", "请向原厂或投标团队补充提供"

    workbook = Workbook()
    sheet = cast(Any, workbook.active)
    sheet.title = "技术部分材料准备核对表"
    headers = ["序号", "类别", "所需材料", "对应品牌·设备", "提供状态", "备注·缺口"]
    for col, header in enumerate(headers, start=1):
        safe_write(sheet, f"{chr(64 + col)}1", header)
    thin = Side(style="thin", color="000000")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    yellow = PatternFill(fill_type="solid", start_color="FFFFF280", end_color="FFFFF280")
    row_index = 2
    for idx, row in enumerate(unique_rows, start=1):
        status, note = status_for(row)
        assert status in _TRACKER_STATUSES
        vendor = names.get(str(row.get("vendor_id") or ""), "相关原厂")
        binding_device = ""
        for binding in bindings:
            if row.get("product_group") and str(binding.get("product_group") or "") == str(row.get("product_group")):
                binding_device = str(binding.get("product_model") or "")
                if binding_device:
                    vendor = str(binding.get("vendor_name") or vendor)
                    break
        device = binding_device or str(row.get("product_group") or "") or "通用设备"
        brand_device = f"{vendor} · {device}"
        title = str(row.get("title") or MATERIAL_LABELS.get(row.get("material_kind") or "", "材料"))
        quote = str(row.get("source_quote") or "").strip()
        requirement_material = _clean_text(title)
        if quote and quote != title:
            requirement_material = _clean_text(f"{title}：{quote}")
        values = [
            str(idx),
            _category_for(row),
            requirement_material,
            _clean_text(brand_device),
            status,
            str(note).replace("|", "；"),
        ]
        for col, value in enumerate(values, start=1):
            safe_write(sheet, f"{chr(64 + col)}{row_index}", value)
            cell = sheet[f"{chr(64 + col)}{row_index}"]
            cell.border = border
            cell.alignment = Alignment(vertical="center", wrap_text=True)
            cell.font = Font(name="微软雅黑", color="FF000000", size=10)
            if col == 1:
                cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            if status != "已提供":
                cell.fill = yellow
        row_index += 1
    for col in range(1, 7):
        cell = sheet[f"{chr(64 + col)}1"]
        cell.border = border
        cell.font = Font(name="微软雅黑", color="FF000000", size=10, bold=True)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    last_data = max(2, row_index - 1)
    summary_row = last_data + 2
    summary_items = (
        ("总计", f"=COUNTA(A2:A{last_data})"),
        ("已齐全", f'=COUNTIF(E2:E{last_data},"已提供")'),
        ("未齐全", f'=COUNTIF(E2:E{last_data},"<>已提供")'),
        ("齐全率", f'=IF(COUNTA(A2:A{last_data})=0,0,COUNTIF(E2:E{last_data},"已提供")/COUNTA(A2:A{last_data}))'),
    )
    for offset, (label, formula) in enumerate(summary_items):
        label_cell = sheet[f"A{summary_row + offset}"]
        formula_cell = sheet[f"B{summary_row + offset}"]
        safe_write(sheet, f"A{summary_row + offset}", label)
        formula_cell.value = formula
        formula_cell.number_format = "0.0%" if label == "齐全率" else "General"
        for cell in (label_cell, formula_cell):
            cell.font = Font(name="微软雅黑", color="FF000000", size=10, bold=cell is label_cell)
    for letter, width in zip("ABCDEF", (8, 22, 44, 30, 14, 38), strict=False):
        sheet.column_dimensions[letter].width = width
    sheet.freeze_panes = "A2"
    try:
        from core.services.workbench.artifacts import _apply_clean_xlsx_properties

        _apply_clean_xlsx_properties(workbook, sheet.title)
    except Exception:
        pass
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()
