"""Assembly QA rules: material ownership, vendor reconciliation, external/whole-bid QA, Excel/OCR gate (DET-019, DET-023..025)."""

from __future__ import annotations

import re
from typing import Any, Iterable

from core.models import Finding
from packs.bidding.primitives.finding import FindingCollector
from packs.bidding.schemas import RequirementItem

_VENDOR_ESCALATION_RE = re.compile(r"(?:供应商|乙方|投标人|中标人)")
_VENDOR_MARKER_RE = re.compile(r"(?:原厂|制造商|生产厂商|厂家|原厂授权|OEM)", re.IGNORECASE)
_BIDDER_OWN_MATERIAL_RE = re.compile(
    r"(?:社保|社会保险缴纳|营业执照|企业资质|业绩合同|类似业绩|财务报表|审计报告|信用中国|失信被执行人|重大违法记录|纳税证明)"
)
_QUOTE_HIDDEN_ITEM_RE = re.compile(
    r"(?:质保期?满后.{0,12}维保|维保(?:费)?比例|规则库.{0,8}续订|特征库.{0,8}续订|质保期?后.{0,8}备品?备件)"
)
_WEAKENING_RE = re.compile(r"(?:约|左右|大约|接近|尽量|酌情|视情况)")
_FORBIDDEN_VERDICT_RE = re.compile(r"已合规|无风险|合稿合格|可交标|授权函有效|总体满足")


def _as_requirement_item(raw: RequirementItem | dict[str, Any]) -> RequirementItem:
    if isinstance(raw, RequirementItem):
        return raw
    cleaned = {k: v for k, v in raw.items() if k not in {"material_owner_confirmation_state", "confirmation_state", "reviewed_by"}}
    return RequirementItem.model_validate(cleaned)


def det_019_vendor_owner_findings(
    items: Iterable[RequirementItem | dict[str, Any]],
    *,
    confirmation_states: dict[str, str] | None = None,
    context_texts: dict[str, str] | None = None,
    release_mode: str = "review_draft",
) -> list[Finding]:
    """DET-019: material ownership boundaries, own-material and quote-stage checks."""
    fc = FindingCollector("DET-019")
    contexts = context_texts or {}
    for raw in items:
        self_state = str(raw.get("material_owner_confirmation_state") or raw.get("confirmation_state") or "") if isinstance(raw, dict) else ""
        raw_reviewed_by = raw.get("reviewed_by") if isinstance(raw, dict) else None
        item = _as_requirement_item(raw)
        target = item.req_id
        anchor_text = item.anchor.source_quote or ""
        text = " ".join(filter(None, [anchor_text, item.title, item.action, item.target_object, contexts.get(item.req_id, "")]))
        loc = {
            "doc_id": item.anchor.source_doc_id, "section_id": item.req_id, "section_path": item.anchor.page_or_section,
            "paragraph_id": None, "page_no": None, "table_cell": None,
            "char_start": item.anchor.char_start, "char_end": item.anchor.char_end,
        }
        owner = item.material_owner

        if self_state == "confirmed" and not raw_reviewed_by and item.verification_status != "verified_by_human":
            fc.p2b("AI_OWNER_SELF_APPROVAL_DENIED", f"{target} 的备料归属由 AI 输出自标 confirmed；必须由服务端受信审核投影具名确认", target_id=target, location=loc, matched=anchor_text, suggested_fix="撤销自标确认，保持 proposed 并提交人工复核")
        if owner == "vendor" and _VENDOR_ESCALATION_RE.search(text) and not _VENDOR_MARKER_RE.search(text):
            fc.p2b("VENDOR_OWNER_ESCALATION_FORBIDDEN", f"{target} 原文主体为供应商/投标人且无原厂、制造商等修饰，禁止升格为 vendor", target_id=target, location=loc, matched=anchor_text, suggested_fix="改为 bidder 或 shared，并保持原文主体不变")
        own_mat = _BIDDER_OWN_MATERIAL_RE.search(text)
        if own_mat is not None and owner in {"vendor", "shared"} and not _VENDOR_MARKER_RE.search(text[max(0, own_mat.start() - 12):own_mat.start()]):
            fc.p2b("BIDDER_OWN_MATERIAL_MISASSIGNED", f"{target} 属于投标人自有资料，禁止分派给 vendor/shared", target_id=target, location=loc, matched=anchor_text, suggested_fix="改为 bidder 或 commercial_team")
        if item.deliverable_kind in {"manufacturer_auth", "vendor_service_commitment"} and owner is not None and owner not in {"vendor", "shared"}:
            fc.p2b("DELIVERABLE_OWNER_MISMATCH", f"{target} 的原厂函件类交付物必须归属 vendor 或 shared", target_id=target, location=loc, matched=anchor_text, suggested_fix="修正交付物种类或归属主体")
        if item.is_quote_stage_vendor_item and owner not in {"vendor", "shared"}:
            fc.p2b("QUOTE_STAGE_ITEM_LEAK_OR_AUTOFILL", f"{target} 标记为报价阶段原厂配合项，归属必须为 vendor/shared 且不得自动填价", target_id=target, location=loc, matched=anchor_text, suggested_fix="修正归属并保持单价为空，交人工填写")
        elif not item.is_quote_stage_vendor_item and _QUOTE_HIDDEN_ITEM_RE.search(text):
            fc.p2b("QUOTE_STAGE_VENDOR_ITEM_SUSPECTED_OMISSION", f"{target} 疑似报价阶段原厂配合项但未标记 is_quote_stage_vendor_item", severity="human_decision_required", target_id=target, location=loc, matched=anchor_text, suggested_fix="核对商务前附表/分项报价表并标记 quotation_support")
        if owner in {"vendor", "shared"} and len(anchor_text.strip()) < 6:
            fc.p2b("VENDOR_OWNER_MISSING_ANCHOR", f"{target} 的 vendor/shared 归属缺少可定位招标原文锚点", target_id=target, location=loc, matched=anchor_text, suggested_fix="补充逐字原文锚点后再确认归属")
    return fc.items


def det_023_vendor_reconciliation_findings(
    observed: dict[str, Any],
    *,
    target_id: str = "vendor_reconciliation",
) -> list[Finding]:
    """DET-023 vendor batch intake reconciliation (offline, deterministic)."""
    fc = FindingCollector("DET-023")
    loc = {"section_id": target_id}
    dom = "vendor_reconciliation"
    for row in observed.get("rows") or []:
        rid = str(row.get("row_id") or row.get("req_id") or "ROW")
        baseline = str(row.get("baseline_source_quote") or row.get("source_quote") or "")
        tender = str(row.get("tender_verbatim") or row.get("tender_text") or "")
        response = str(row.get("vendor_response_text") or row.get("response_text") or "")
        row_loc = {**loc, "table_cell": row.get("table_cell")}
        if baseline and tender.strip() != baseline.strip():
            fc.p2b("VENDOR_DEVIATION_REQUIREMENT_TAMPERED", f"{rid} 厂商回稿要求列相对招标基线被改动", target_id=rid, section_domain=dom, location=row_loc, matched=tender, suggested_fix="恢复要求列逐字基线，厂商只能填写应答列")
        if not response.strip() or (_WEAKENING_RE.search(response) and re.search(r"(?:不低于|不少于|不小于|必须|应|须)", baseline)):
            fc.p2b("VENDOR_DEVIATION_MISSING_OR_SOFTENED", f"{rid} 厂商应答缺失或相对招标要求软化", target_id=rid, section_domain=dom, location=row_loc, matched=response, suggested_fix="要求厂商补全应答并保持约束词/数值等价")
        if row.get("statement_kind") in {"vendor_statement", "brochure"} and row.get("state") == "confirmed":
            fc.p2b("VENDOR_STATEMENT_MISCLASSIFIED_AS_CONFIRMED", f"{rid} 厂商陈述/彩页被误升格为已核事实", target_id=rid, section_domain=dom, location=row_loc, suggested_fix="厂商陈述仅登记为待核，已核必须绑定四跳证明")
    for item in observed.get("brochures") or []:
        if item.get("generic_series_support") and item.get("bom_model_support") is False:
            fc.p2b("BROCHURE_GENERIC_VS_BOM_CONFLICT", f"彩页系列通用支持与实际 BOM/SKU 不匹配: {item.get('model', '')}", severity="human_decision_required", target_id=str(item.get("model") or "brochure"), section_domain=dom, location=loc, suggested_fix="要求厂商按实际型号/许可重新出具彩页或配置说明")
    for auth in observed.get("authorizations") or []:
        missing = [k for k in ("authorizer", "authorized_party", "project_id", "lot_id", "model", "valid_until") if not auth.get(k)]
        if missing:
            fc.p2b("MANUFACTURER_AUTH_DEFECT", f"原厂授权函缺字段: {missing}", target_id=str(auth.get("file_id") or "authorization"), section_domain=dom, location=loc, suggested_fix="补全授权方/被授权方/项目/型号/有效期并人工核验签章位")
        elif not auth.get("signature_present"):
            fc.p2b("MANUFACTURER_AUTH_UNREADABLE", "原厂授权函签章位不可识别，需人工核验", severity="human_decision_required", target_id=str(auth.get("file_id") or "authorization"), section_domain=dom, location=loc, suggested_fix="人工核验签章/授权有效期，不得自动判定有效")
    for cmt in observed.get("service_commitments") or []:
        bt, vt = str(cmt.get("baseline_trigger") or ""), str(cmt.get("vendor_trigger") or "")
        if bt and vt and bt != vt:
            fc.p2b("VENDOR_SERVICE_COMMITMENT_DRIFT", f"售后承诺起算事件/期限与招标不一致: {vt}", severity="human_decision_required", target_id=str(cmt.get("file_id") or "commitment"), section_domain=dom, location=loc, suggested_fix="保留双方原值并人工核对起算事件、维保期、响应与备件承诺")
    previous, current = set(observed.get("previous_confirmed_req_ids") or []), set(observed.get("current_confirmed_req_ids") or [])
    if previous - current:
        fc.p2b("VENDOR_BATCH_CONFIRMATION_REGRESSION", f"追加批次导致先前已确认条目回退: {sorted(previous - current)}", target_id=target_id, section_domain=dom, location=loc, suggested_fix="批次只追加，不覆盖既有已核回执或证据边")
    return fc.items


def det_024_external_and_whole_bid_qa_findings(
    observed: dict[str, Any],
    *,
    target_id: str = "external_review",
) -> list[Finding]:
    """DET-024 external technical review / whole-bid assembly QA."""
    fc = FindingCollector("DET-024")
    loc = {"section_id": target_id}
    rkind = str(observed.get("review_kind") or "external_review")
    if observed.get("ledger_ready") is False and observed.get("standalone_quick") is not True:
        fc.p2b("LEDGER_NOT_READY", "当前项目尚未完成招标拆解，请先上传招标文件或切至临时直检模式", target_id=target_id, section_domain="external_review", location=loc, suggested_fix="请先在招标与补遗工作区完成条款确认，再发起只读检查")
    for bucket in observed.get("coverage") or []:
        if bucket.get("heading_only_count") and int(bucket.get("heading_only_count")) > 0:
            fc.p2b("COVERAGE_HEADING_ONLY_INVALID", f"{bucket.get('category')} 存在仅标题无实质响应的覆盖计数", target_id=str(bucket.get("category") or target_id), section_domain=rkind, location=loc, suggested_fix="将仅有标题的响应移出覆盖分子并计为缺漏/待核")
    for conflict in observed.get("cross_doc_conflicts") or []:
        fc.p2b("CROSS_DOC_CONSISTENCY_CONFLICT", f"商技/三方交叉不一致: {conflict.get('field', '')}", target_id=str(conflict.get("field") or target_id), section_domain="whole_bid_assembly", location=loc, suggested_fix="按招标基线修正并重新生成/总检")
    for gate in observed.get("threshold_gates") or []:
        gid = str(gate.get("req_id") or target_id)
        if not gate.get("response_present"):
            fc.p2b("THRESHOLD_GATE_MISSING_RESPONSE", f"资格/废标门槛缺响应: {gate.get('req_id', '')}", target_id=gid, section_domain=rkind, location=loc, suggested_fix="补写实质响应并绑定证明位置")
        elif not gate.get("evidence_location"):
            fc.p2b("THRESHOLD_GATE_MISSING_EVIDENCE_LOC", f"资格/废标门槛缺证明位置: {gate.get('req_id', '')}", severity="human_decision_required", target_id=gid, section_domain=rkind, location=loc, suggested_fix="补充可回跳的证明位置并人工核验")
    for defect in observed.get("cleanliness_defects") or []:
        fc.p2b("ASSEMBLY_CLEANLINESS_DEFECT", f"全本装订洁净度缺陷: {defect.get('kind', '')}", target_id=str(defect.get("location") or target_id), section_domain="whole_bid_assembly", location=loc, suggested_fix="清理目录/待填写/修订/空白页并核对签章位")
    if observed.get("embedded_scans_ocr_disabled"):
        fc.p2b("EMBEDDED_SCAN_UNVERIFIED_BACKCHECK", "内嵌扫描页在 OCR 关闭时被标记为未验证范围", severity="human_decision_required", target_id=target_id, section_domain="whole_bid_assembly", location=loc, suggested_fix="在报告中列明未验证页范围，禁止宣称已一致")
    text = str(observed.get("report_text") or observed.get("summary") or "")
    if _FORBIDDEN_VERDICT_RE.search(text):
        fc.p2b("FORBIDDEN_RELEASE_VERDICT_PHRASE", "审查报告出现放行性措辞", target_id=target_id, section_domain="review_report", location=loc, matched=text, suggested_fix="改为“未发现阻断项（仅代表已执行检查范围）”并列出未验证范围")
    for ignored in observed.get("ignored_blockers") or []:
        reason = str(ignored.get("reason") or "").strip()
        if len(reason) < 4 or not ignored.get("decided_by") or not ignored.get("decided_at"):
            fc.p2b("BLOCKER_IGNORED_WITHOUT_REASON", f"blocker {ignored.get('finding_id', '')} 被无理由/无效理由忽略", target_id=str(ignored.get("finding_id") or target_id), section_domain="review_report", location=loc, suggested_fix="单条忽略必须写 ≥4 字理由并记录具名操作人与 UTC 时间")
    return fc.items


def det_025_excel_and_ocr_gate_findings(
    observed: dict[str, Any],
    *,
    target_id: str = "excel_or_ocr_export",
) -> list[Finding]:
    """DET-025: Excel formula whitelist/injection and OCR unverified gate."""
    fc = FindingCollector("DET-025")
    loc = {"section_id": target_id}
    if dict(observed.get("expected_formula_cells") or {}) != dict(observed.get("formula_cells") or {}):
        fc.p2b("EXCEL_FORMULA_INJECTION_OR_UNAUTHORIZED_F", "实际公式坐标/表达式与受信白名单不完全一致", target_id=target_id, location=loc, suggested_fix="仅由服务端生成精确公式坐标，拒绝共享/数组/动态公式", section_domain="xlsx")
    if observed.get("unauthorized_formula") or observed.get("formula_injection"):
        fc.p2b("EXCEL_FORMULA_INJECTION_OR_UNAUTHORIZED_F", "Excel 存在未授权公式或文本公式注入", target_id=target_id, location=loc, suggested_fix="危险文本使用 quotePrefix/字符串类型并核验 <f> 节点", section_domain="xlsx")
    if observed.get("unsafe_workbook_features"):
        fc.p2b("EXCEL_UNSAFE_WORKBOOK_FEATURE", f"工作簿含宏/外链/连接/隐藏页签等不安全特性: {observed.get('unsafe_workbook_features')}", target_id=target_id, location=loc, suggested_fix="删除不安全工作簿特性后重新导出", section_domain="xlsx")
    if observed.get("mode") == "strict" and observed.get("ai_or_ungrounded_text"):
        fc.p2b("EXCEL_STRICT_MODE_AI_OR_UNGROUNDED_LEAK", "strict 偏离表混入 AI 文本或未闭环应答", target_id=target_id, location=loc, suggested_fix="strict 仅保留真实原文、已具名确认且四跳闭环的应答", section_domain="xlsx")
    if observed.get("mode") == "working" and not observed.get("working_banner"):
        fc.p2b("EXCEL_WORKING_MODE_BANNER_MISSING", "working 工作稿缺“工作稿，不可交标”页眉/文件名标识", target_id=target_id, location=loc, suggested_fix="显式写入工作稿标识", section_domain="xlsx")
    if observed.get("subclause_integrity_error"):
        fc.p2b("EXCEL_SUBCLAUSE_EXPAND_INTEGRITY_ERROR", "子条款展开缺行/多行或 parent_req_id 映射丢失", target_id=target_id, location=loc, suggested_fix="保留原序、符号与父 REQ 映射；边界不明标 expand_needs_manual", section_domain="xlsx")
    if observed.get("quotation_autofill") or observed.get("quotation_formula_missing"):
        fc.p2b("QUOTATION_ZERO_RISK_OR_AUTOFILL_DETECTED", "报价模板自动预填价格或缺少防零元动态公式", target_id=target_id, location=loc, suggested_fix="价格列留空，仅由服务端写 IF(OR(...))/IF(COUNT(...)) 白名单公式", section_domain="xlsx")
    if observed.get("ocr_disabled_outbound"):
        fc.p2b("OCR_DISABLED_OUTBOUND_VIOLATION", "OCR 关闭态发生外部网络请求", target_id=target_id, location=loc, suggested_fix="disabled 模式零出站，不得调用任何外部端点", section_domain="ocr")
    for unit in observed.get("ocr_units") or []:
        if not isinstance(unit, dict):
            continue
        if unit.get("extraction_method") == "ocr_vision" and not unit.get("ocr_unverified"):
            fc.p2b("OCR_UNVERIFIED_GATE_VIOLATION", "OCR 视觉切片未保持 ocr_unverified=True", target_id=target_id, location=loc, suggested_fix="OCR 未核属性永久为真，逐条人工确认后才可闭环", section_domain="ocr")
        if unit.get("review_state") == "human_confirmed_ocr" and not unit.get("reviewed_by"):
            fc.p2b("OCR_UNVERIFIED_GATE_VIOLATION", "OCR 切片标记人工确认但缺具名 reviewed_by", target_id=target_id, location=loc, suggested_fix="绑定具名审核人与时间，禁止一键全部确认", section_domain="ocr")
    return fc.items
