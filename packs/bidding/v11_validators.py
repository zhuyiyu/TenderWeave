"""V1.1 deterministic validators for the bidding domain pack."""

from __future__ import annotations

import re
from typing import Any, Iterable

from core.grounding.anchor_verifier import check_quote, compact
from core.models import Finding
from packs.bidding.primitives.finding import FindingCollector
from packs.bidding.schemas import RequirementItem
from packs.bidding.v11_schemas import (
    VendorFileVerifyResult, V11RequirementItem,
)

UI_JARGON_RE = re.compile(
    r"BIDDING|CP[1-5]|SHA(?:-256)?|unit\s*#|DEC-[0-9a-f]|短路\s*0\s*条|phase2b|Phase\s*2b|"
    r"TaskWorker|four_hop|四跳|门禁节点|人工检查点|同意放行并进入|DET-\d+|REQ-\d{3,}|"
    r"EVID-\d{3,}|CFG-\d{3,}|DRF-\d{3,}|REV-\d{3,}|Stage\s*[1-5]|阶段\s*[1-5]|"
    r"Pack|Domain\s*Pack|grounding|grounded|snapshot|revision|run_id|Skill\b|Agent\b",
    re.I,
)
_HEADING_PREFIX_RE = re.compile(
    r"^(?:第[一二三四五六七八九十\d]+[章节目条篇部分]|[（(]?[一二三四五六七八九十\d]+[）).、]|(?:\d+\.)+\d*\s*)"
)
_TENSE_BASELINE_RE = re.compile(r"将不(?:少于|低于|小于|超过|晚于|高于)")
_NEGATIVE_BREACH_RE = re.compile(r"将不(?:提供|满足|支持|具备|予|承担|包含|响应)|不提供|不满足")
_PARTY_UPGRADE_RE = re.compile(r"原厂|制造商|生产厂家")


def det_026_party_and_softener_findings(
    items: Iterable[RequirementItem | dict[str, Any]],
    *,
    original_text_by_req: dict[str, str] | None = None,
) -> list[Finding]:
    """DET-026: responsibility party escalation and softener preservation."""
    fc = FindingCollector("DET-026")
    originals = original_text_by_req or {}
    for raw in items:
        item = raw if isinstance(raw, RequirementItem) else V11RequirementItem.model_validate(raw)
        quote = item.anchor.source_quote
        original = originals.get(item.req_id, quote)
        party = getattr(item, "party_role_verbatim", "bidder")
        title_and_action = f"{item.title} {item.action} {item.target_object}"
        if party == "vendor" and not _PARTY_UPGRADE_RE.search(original):
            fc.p2b("PARTY_UPGRADE_DETECTED",
                   f"{item.req_id} 原文未写明原厂/制造商，却被归为原厂责任",
                   target_id=item.req_id, section_domain="tender_clause",
                   matched=title_and_action[:120], suggested_fix="按原文保留供应商/投标人责任主体")
        if _PARTY_UPGRADE_RE.search(title_and_action) and not _PARTY_UPGRADE_RE.search(original):
            fc.p2b("PARTY_UPGRADE_DETECTED",
                   f"{item.req_id} 摘要擅自加入原厂/制造商主体",
                   target_id=item.req_id, section_domain="tender_clause",
                   matched=title_and_action[:120], suggested_fix="删除摘要中擅自加入的原厂主体")
        softener_in_source = [term for term in ("如有必要", "可", "或", "酌情", "视项目情况") if term in original]
        declared = set(getattr(item, "softener_terms", []))
        missing = [term for term in softener_in_source if term not in declared]
        if missing:
            fc.p2b("SOFTENER_STRIPPED",
                   f"{item.req_id} 丢失原文软化限定词: {missing}",
                   target_id=item.req_id, section_domain="tender_clause",
                   matched="、".join(missing), suggested_fix="在摘要与偏离表原文列保留软化词")
        level = getattr(item, "requirement_level", "normal")
        if level == "star_disqualify" and not (item.mandatory or "★" in (item.symbol_marker or "")
                                               or re.search(r"废标|无效投标|否决投标", quote)):
            fc.p2b("LEVEL_COLLAPSE_VIOLATION",
                   f"{item.req_id} 无废标证据却标为废标实质项",
                   target_id=item.req_id, section_domain="tender_clause",
                   suggested_fix="降为评分或普通项，或补充废标原文证据")
        if level == "normal" and getattr(item, "default_collapsed", False) is not True:
            fc.p2b("LEVEL_COLLAPSE_VIOLATION",
                   f"{item.req_id} 普通指标未设置默认折叠",
                   target_id=item.req_id, section_domain="tender_clause",
                   suggested_fix="设置 default_collapsed=True")
        if level == "triangle_key" and "★" in (item.symbol_marker or ""):
            fc.p2b("LEVEL_COLLAPSE_VIOLATION",
                   f"{item.req_id} ▲ 项被错误标成 ★ 项",
                   target_id=item.req_id, section_domain="tender_clause",
                   suggested_fix="按原文符号恢复 ▲ 重点扣分项")
    return fc.items


def det_028_source_quote_findings(
    items: Iterable[RequirementItem | dict[str, Any]],
    *,
    unit_texts: dict[str, str] | None = None,
    all_units: list[str] | None = None,
) -> list[Finding]:
    """DET-009/011/028: verbatim source quote and cross-clause merge guard."""
    fc = FindingCollector("DET-028")
    units = unit_texts or {}
    corpus = list(all_units or units.values())
    for raw in items:
        item = raw if isinstance(raw, RequirementItem) else RequirementItem.model_validate(raw)
        quote = item.anchor.source_quote
        page = item.anchor.page_or_section
        candidates = [units[page]] if page in units else corpus
        if not candidates:
            continue
        best = max((check_quote(quote, text) for text in candidates), key=lambda result: result.coverage)
        if best.method == "exact" and best.passed:
            continue
        if best.passed:
            fc.p2b("ANCHOR_QUOTE_NOT_VERBATIM",
                   f"{item.req_id} 原文不是逐字连续照抄，仅近似匹配（覆盖率 {best.coverage:.0%}）",
                   severity="human_decision_required", target_id=item.req_id,
                   section_domain="tender_clause", matched=quote[:120],
                   suggested_fix="回到对应页逐字复制连续原文；不要纠错、摘要或补全")
            continue
        # A quote whose halves each match different source units is a merge.
        if len(corpus) > 1:
            matched_units = [text for text in corpus if check_quote(quote, text).coverage >= 0.30]
            if len(matched_units) > 1:
                fc.p2b("CROSS_CLAUSE_MERGE_DETECTED",
                       f"{item.req_id} 原文疑似由多个条款/页面拼接而成",
                       target_id=item.req_id, section_domain="tender_clause",
                       matched=quote[:120], suggested_fix="按页拆成多个独立锚点，逐条照抄")
                continue
        fc.p2b("ANCHOR_QUOTE_NOT_VERBATIM",
               f"{item.req_id} 原文无法在来源中逐字定位",
               target_id=item.req_id, section_domain="tender_clause",
               matched=quote[:120], suggested_fix="核对页码并重新逐字复制原文")
    return fc.items


def det_029_vendor_file_findings(
    files: Iterable[VendorFileVerifyResult | dict[str, Any]],
    *,
    expected_kinds: dict[str, str] | None = None,
    visible_texts: Iterable[str] = (),
) -> list[Finding]:
    """DET-029: vendor kinds, evidence closure and rejection copy hygiene."""
    fc = FindingCollector("DET-029")
    expected = expected_kinds or {}
    for raw in files:
        item = raw if isinstance(raw, VendorFileVerifyResult) else VendorFileVerifyResult.model_validate(raw)
        target = item.file_id
        if item.detected_kind == "brochure" and expected.get(item.file_id, "brochure") != "brochure":
            fc.p2b("VENDOR_KIND_HARDCODED",
                   f"{item.display_name} 内容类别被硬编码为彩页，未按内容识别",
                   target_id=target, section_domain="vendor_review",
                   suggested_fix="按标题、检测机构和参数表结构识别真实类别")
        if item.verdict == "qualified":
            if "missing_test_pages" in item.missing_or_defect_types:
                fc.p2b("INCOMPLETE_EVIDENCE_QUALIFIED",
                       f"{item.display_name} 缺关键实测页却判为合格",
                       target_id=target, section_domain="vendor_review",
                       suggested_fix="改为建议打回重改并列出缺页")
            if item.requires_human_override_to_qualify:
                fc.p2b("INCOMPLETE_EVIDENCE_QUALIFIED",
                       f"{item.display_name} 仍有未解除风险却被判为合格",
                       target_id=target, section_domain="vendor_review",
                       suggested_fix="保留风险态，待具名确认放行")
        if item.verdict in {"risk_needs_human", "reject_rework"} and not item.risk_summary_zh:
            fc.p2b("VENDOR_RISK_SUMMARY_MISSING",
                   f"{item.display_name} 有风险但没有给人看的结论",
                   target_id=target, section_domain="vendor_review",
                   suggested_fix="补充通俗中文风险说明")
    for field_name, text in (("copy_text", text) for text in visible_texts):
        if match := UI_JARGON_RE.search(str(text)):
            fc.p2b("UI_JARGON_LEAK",
                   f"打回话术含研发黑话: {match.group(0)}",
                   target_id=field_name, section_domain="vendor_review",
                   matched=match.group(0), suggested_fix="替换为业务条号和通俗中文")
    return fc.items


def det_030_tense_and_negative_findings(
    texts: Iterable[str],
    *,
    target_id: str = "deviation",
) -> list[Finding]:
    """DET-014/030: split future-tense baseline from true negative commitment."""
    fc = FindingCollector("DET-030")
    for index, text in enumerate(texts):
        loc = f"{target_id}:{index + 1}"
        for match in _TENSE_BASELINE_RE.finditer(text):
            fc.note("TENSE_POLLUTION_BASELINE",
                    f"“{match.group(0)}”是招标原文未来时态，并非负偏离",
                    target_id=loc, severity="improvement",
                    details={"phrase": match.group(0), "classification": "tense_pollution_only"})
        for match in _NEGATIVE_BREACH_RE.finditer(text):
            fc.p2b("NEGATIVE_COMMITMENT_BREACH",
                   f"检测到真实否定/拒绝提供表述: {match.group(0)}",
                   target_id=loc, section_domain="deviation_response",
                   matched=match.group(0), suggested_fix="核对是否确为负偏离；如非本意请改为正向响应")
    return fc.items


def det_031_heading_and_table_findings(
    *,
    headings: Iterable[str] = (),
    tables: Iterable[dict[str, Any]] = (),
    target_id: str = "docx_layout",
) -> list[Finding]:
    """DET-020/031: no manual heading prefixes and repeated table headers."""
    fc = FindingCollector("DET-031")
    for heading in headings:
        if _HEADING_PREFIX_RE.match(str(heading).strip()):
            fc.p2b("HEADING_MANUAL_PREFIX_FORBIDDEN",
                   f"标题含手打序号: {str(heading)[:40]}",
                   target_id=target_id, section_domain="docx",
                   matched=str(heading)[:80],
                   suggested_fix="删除手打序号，由后端原生 Heading 1–9 自动编号")
    for table in tables:
        tid = str(table.get("table_id") or target_id)
        if table.get("cross_page") and table.get("header_row") is not None and not table.get("tbl_header", False):
            fc.p2b("TBL_HEADER_MISSING", f"跨页表格 {tid} 首行未设置重复表头",
                   target_id=tid, section_domain="docx",
                   suggested_fix="首行写入 w:tblHeader")
        if table.get("theme_color_used") or table.get("header_fill") not in (None, "", "D9D9D9", "d9d9d9", "FFFFFF", "ffffff"):
            fc.p2b("DOCX_MULTILEVEL_HEADING_DRIFT", f"表格 {tid} 使用未授权主题色或异常底色",
                   target_id=tid, section_domain="docx",
                   suggested_fix="使用白底黑字；表头灰底仅允许 D9D9D9")
    return fc.items


def det_027_ui_jargon_findings(texts: Iterable[str], *, target_id: str = "ui_copy") -> list[Finding]:
    fc = FindingCollector("DET-027")
    for index, text in enumerate(texts):
        for match in UI_JARGON_RE.finditer(str(text)):
            fc.p2b("UI_JARGON_LEAK", f"用户文案含研发黑话: {match.group(0)}",
                   target_id=f"{target_id}:{index + 1}", section_domain="ui_copy",
                   matched=match.group(0), suggested_fix="改为通俗中文业务表达")
    return fc.items


def det_032_release_verdict_findings(texts: Iterable[str], *, target_id: str = "review_report") -> list[Finding]:
    fc = FindingCollector("DET-032")
    pattern = re.compile(r"可交标|零风险|通过放行|无任何风险|已合规|保证中标")
    for index, text in enumerate(texts):
        if match := pattern.search(str(text)):
            fc.p2b("FORBIDDEN_RELEASE_VERDICT_PHRASE",
                   f"体检报告出现放行性措辞: {match.group(0)}",
                   target_id=f"{target_id}:{index + 1}", section_domain="review_report",
                   matched=match.group(0),
                   suggested_fix="改为“未发现阻断项（仅代表已执行检查范围）”并列出未核范围")
    return fc.items


def det_033_override_audit_findings(observed: dict[str, Any], *, target_id: str = "override") -> list[Finding]:
    fc = FindingCollector("DET-033")
    if observed.get("confidence_bypass"):
        fc.p2b("OVERRIDE_CONFIRMATION_BYPASS", "未经具名确认直接放行高风险操作",
               target_id=target_id, section_domain="audit",
               suggested_fix="返回确认卡片并等待纳名确认")
    if observed.get("audit_mutation_allowed"):
        fc.p2b("OVERRIDE_AUDIT_MUTABLE", "审计记录允许被修改或删除",
               target_id=target_id, section_domain="audit",
               suggested_fix="收回审计表更新/删除权限并保持只追加")
    if observed.get("chain_valid") is False:
        fc.p2b("OVERRIDE_AUDIT_CHAIN_BROKEN", "审计哈希链校验失败",
               target_id=target_id, section_domain="audit",
               suggested_fix="从最近受控备份或外存链头复核并恢复")
    return fc.items


def is_manual_heading(text: str) -> bool:
    return bool(_HEADING_PREFIX_RE.match(str(text).strip()))


def quote_is_verbatim(quote: str, unit_text: str) -> bool:
    return compact(quote) in compact(unit_text)
