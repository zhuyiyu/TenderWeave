"""Document template, post-render, checklist, and submission-grade DOCX layout rules (DET-016, DET-017, DET-020)."""

from __future__ import annotations

import re
from typing import Any, Iterable

from core.models import Finding
from core.storage.text import strip_invisible_and_ws
from packs.bidding.d18_schemas import TableTemplatePatch
from packs.bidding.primitives.finding import FindingCollector
from packs.bidding.primitives.policy import load_phrase_policy, mask_literals
from packs.bidding.primitives.security import scan_active_content_text
from packs.bidding.primitives.tokens import ANY_REF_TOKEN_RE
from packs.bidding.rules.style_and_register import _BRACKET_RE, _LIST_LINE_RE

DET_016_WHITE_BG_ALLOWLIST = frozenset({"white", "#ffffff", "ffffff", "auto"})
DET_016_HEADER_GREY_ALLOWLIST = frozenset({"white", "#ffffff", "ffffff", "auto", "d9d9d9", "#d9d9d9"})
DET_016_GREY_HEADER_PROFILES = frozenset({
    "vendor_materials_checklist_docx", "bidding_response_docx_submission",
    "deviation_table_xlsx", "quotation_template_xlsx",
})

_DEFAULT_A4_WIDTH_MM, _DEFAULT_A4_HEIGHT_MM, _PAGE_TOLERANCE_MM = 210.0, 297.0, 1.0
_RENDER_LEAK_PATTERNS = (
    re.compile(r"\{\{[^}]{1,64}\}\}"),
    re.compile(r"Update field to see table of contents", re.IGNORECASE),
    re.compile(r"[\u4e00-\u9fff]{0,4}待插入"),
    re.compile(r"\b(?:TODO|TBD)\b", re.IGNORECASE),
    ANY_REF_TOKEN_RE,
    re.compile(r"〔\d+〕|【(?:审校提醒|内部提醒|缺口拦截)"),
)
_CHINESE_NUMERAL_RE = re.compile(r"[零一二三四五六七八九十百千万亿]+")
_ORDINAL_SECTION_RE = re.compile(r"第[零一二三四五六七八九十百千万亿0-9]+[章节条款项节]")
_CHECKLIST_INTERNAL_RE = re.compile(r"REQ-\d{3,}|\[EVID-[A-Z0-9_-]+\]|\[\[REF:[^\]]+\]\]|(?:回执告警|内部报价|投标人报价|成本价|毛利率)")
_ALLOWED_HIGHLIGHT_CATEGORIES = frozenset({
    "core_deliverable_name", "seal_or_signature_req", "hard_deadline_or_sla",
    "bid_validity", "scoring_or_disqualifying_redline",
})


def det_016_template_findings(
    template: TableTemplatePatch | dict[str, Any],
    observed_table: dict[str, Any] | None = None,
    *,
    confirmation_state: str = "confirmed",
    release_mode: str = "formal",
    ooxml_observations: dict[str, Any] | None = None,
    export_profile_id: str | None = None,
    template_allows_grey_header: bool = False,
    layout: str | None = None,
) -> list[Finding]:
    """Deterministic validator DET-016 for table column restoration & OOXML active content."""
    fc = FindingCollector("DET-016")
    tpl = template if isinstance(template, TableTemplatePatch) else TableTemplatePatch.model_validate(template)
    obs_tbl, ooxml = observed_table or {}, ooxml_observations or {}

    if release_mode == "formal" and (confirmation_state != "confirmed" or tpl.uncertain_cells):
        fc.block("TEMPLATE_UNCONFIRMED", f"模板 {tpl.template_id} 未经人工确认或仍有 {len(tpl.uncertain_cells)} 个未校对 uncertain_cells，阻断正式导出", target_id=tpl.template_id, details={"confirmation_state": confirmation_state, "uncertain_count": len(tpl.uncertain_cells)})

    obs_cols = obs_tbl.get("columns")
    if obs_cols is not None:
        if len(obs_cols) != len(tpl.columns):
            fc.block("TEMPLATE_COLUMN_DRIFT", f"模板 {tpl.template_id} 导出列数漂移：期望 {len(tpl.columns)} 列，实际 {len(obs_cols)} 列", target_id=tpl.template_id, details={"expected_count": len(tpl.columns), "actual_count": len(obs_cols)})
        else:
            for idx, (exp_col, act_col) in enumerate(zip(tpl.columns, obs_cols)):
                act_header = str(act_col.get("header_text", "")) if isinstance(act_col, dict) else str(act_col)
                act_idx = act_col.get("col_index", idx) if isinstance(act_col, dict) else idx
                if act_idx != exp_col.col_index:
                    fc.block("TEMPLATE_COLUMN_DRIFT", f"模板 {tpl.template_id} 第 {idx} 列序号漂移: expected={exp_col.col_index}, actual={act_idx}", target_id=tpl.template_id)
                if strip_invisible_and_ws(act_header) != strip_invisible_and_ws(exp_col.header_text):
                    fc.block("TEMPLATE_HEADER_MISMATCH", f"模板 {tpl.template_id} 第 {idx} 列表头不匹配: expected='{exp_col.header_text}', actual='{act_header}'", target_id=tpl.template_id, details={"col_index": idx, "expected": exp_col.header_text, "actual": act_header})
        obs_footnotes = [strip_invisible_and_ws(str(x)) for x in (obs_tbl.get("footnotes") or [])]
        for fn in tpl.fixed_footnotes:
            if strip_invisible_and_ws(fn) not in obs_footnotes:
                fc.block("TEMPLATE_FOOTNOTE_MISSING", f"模板 {tpl.template_id} 丢失必需表下脚注: {fn}", target_id=tpl.template_id)
        grey_policy = (export_profile_id in DET_016_GREY_HEADER_PROFILES or layout == "submission_grade") and template_allows_grey_header is True
        for cell in obs_tbl.get("cells") or []:
            if not isinstance(cell, dict):
                continue
            cell_id = f"{tpl.template_id}:R{cell.get('row', 0)}C{cell.get('col', 0)}"
            fc.extend(scan_active_content_text(str(cell.get("text", "")), cell_id))
            if cell.get("is_merged_subordinate"):
                continue
            bg, fg = str(cell.get("background_color", "")).strip().lower(), str(cell.get("text_color", "")).strip().lower()
            real_header = int(cell.get("row", 0)) == 0 and cell.get("is_header") is True and cell.get("tbl_header") is not False
            allowed_bg = DET_016_HEADER_GREY_ALLOWLIST if (grey_policy and real_header) else DET_016_WHITE_BG_ALLOWLIST
            if bg and bg not in allowed_bg:
                fc.block("TEMPLATE_STYLE_DRIFT", f"{cell_id} 单元格背景色非白底: {bg}", target_id=cell_id)
            if fg and fg not in {"black", "#000000", "000000", "auto"}:
                fc.block("TEMPLATE_STYLE_DRIFT", f"{cell_id} 单元格字色非黑字: {fg}", target_id=cell_id)

    if ooxml.get("has_vba_macro") or any("vbaproject.bin" in str(p).lower() for p in (ooxml.get("package_entries") or [])):
        fc.block("DOCX_ACTIVE_CONTENT_BLOCKED", f"模板/导出包 {tpl.template_id} 检测到 VBA 宏 (vbaProject.bin)，强制拦截", target_id=tpl.template_id)
    if ext_rels := list(ooxml.get("external_relationships") or []):
        fc.block("DOCX_ACTIVE_CONTENT_BLOCKED", f"模板/导出包 {tpl.template_id} 检测到未授权外部关系 (TargetMode=External): {ext_rels}", target_id=tpl.template_id, details={"external_relationships": ext_rels})
    if mal_fields := list(ooxml.get("malicious_field_codes") or []):
        fc.block("DOCX_ACTIVE_CONTENT_BLOCKED", f"模板/导出包 {tpl.template_id} 检测到高危 Word 域码: {mal_fields}", target_id=tpl.template_id, details={"malicious_field_codes": mal_fields})
    return fc.items


def det_017_post_render_findings(
    *,
    rendered_paragraphs: Iterable[dict[str, Any] | str] = (),
    rendered_tables: Iterable[dict[str, Any]] = (),
    rendered_headers_footers: Iterable[str] = (),
    page_sections: Iterable[dict[str, Any]] = (),
    declared_item_count: int | None = None,
    observed_item_indices: Iterable[int] | None = None,
    four_hop_records: Iterable[dict[str, Any]] = (),
    release_mode: str = "formal",
    target_id: str = "docx_export",
    policy: dict[str, Any] | None = None,
) -> list[Finding]:
    """Deterministic validator DET-017 for post-render `.docx` audit & four-hop checks."""
    numeral_wl = (policy or load_phrase_policy()).get("chinese_numeral_whitelist") or []
    fc = FindingCollector("DET-017")

    def _scan_leaks(text: str, loc: str) -> None:
        if release_mode == "formal" and (leaks := [m.group(0) for pat in _RENDER_LEAK_PATTERNS for m in pat.finditer(text)]):
            fc.block("RENDER_PLACEHOLDER_LEAK", f"成稿渲染产物 {loc} 残留占位符/未展开引用或内部审校标记: {leaks}", target_id=loc, details={"leaks": leaks})

    for idx, para in enumerate(rendered_paragraphs):
        text, loc, reg = (str(para.get("text", "")), str(para.get("id", f"{target_id}:P{idx}")), str(para.get("writing_register", "technical_prose"))) if isinstance(para, dict) else (str(para), f"{target_id}:P{idx}", "technical_prose")
        _scan_leaks(text, loc)
        if reg == "verbatim_source":
            continue
        cleaned = mask_literals(_ORDINAL_SECTION_RE.sub(lambda m: " " * len(m.group(0)), text), numeral_wl)
        if num_hits := [m.group(0) for m in _CHINESE_NUMERAL_RE.finditer(cleaned)]:
            fc.note("STYLE_CHINESE_NUMERAL_HINT", f"{loc} 存在非白名单中文数字，请人工判读是否改用阿拉伯数字: {num_hits}", target_id=loc, details={"hits": num_hits, "writing_register": reg})
        if reg == "technical_prose":
            has_bracket, has_bullet = bool(_BRACKET_RE.search(text)), bool(_LIST_LINE_RE.search(text))
            if has_bracket or has_bullet:
                fc.note("STYLE_PROSE_BRACKET_OR_BULLET_HINT", f"{loc} 技术方案自然段存在残留括号或行首分点符号，建议改为纯自然段", target_id=loc, severity="improvement", details={"has_bracket": has_bracket, "has_bullet": has_bullet})

    for t_idx, tbl in enumerate(rendered_tables):
        t_id = str(tbl.get("table_id", f"{target_id}:T{t_idx}"))
        for r_idx, row in enumerate(tbl.get("rows") or []):
            cells = row if isinstance(row, list) else list(row.values()) if isinstance(row, dict) else [row]
            for c_idx, cell in enumerate(cells):
                _scan_leaks(str(cell), f"{t_id}:R{r_idx}C{c_idx}")

    for h_idx, hf in enumerate(rendered_headers_footers):
        _scan_leaks(str(hf), f"{target_id}:HF{h_idx}")

    for s_idx, sec in enumerate(page_sections):
        w, h = float(sec.get("width_mm", 0.0)), float(sec.get("height_mm", 0.0))
        ew, eh = float(sec.get("expected_width_mm", _DEFAULT_A4_WIDTH_MM)), float(sec.get("expected_height_mm", _DEFAULT_A4_HEIGHT_MM))
        ok = (abs(w - ew) <= _PAGE_TOLERANCE_MM and abs(h - eh) <= _PAGE_TOLERANCE_MM) or (abs(w - eh) <= _PAGE_TOLERANCE_MM and abs(h - ew) <= _PAGE_TOLERANCE_MM)
        if not ok:
            fc.block("RENDER_PAGE_SIZE_DRIFT", f"第 {s_idx + 1} 节页面尺寸漂移: 实际 {w:.1f}mm×{h:.1f}mm，期望 A4 ({ew:.0f}mm×{eh:.0f}mm ±1mm)", target_id=f"{target_id}:section_{s_idx + 1}", details={"width_mm": w, "height_mm": h, "expected_width_mm": ew, "expected_height_mm": eh})

    if declared_item_count is not None and observed_item_indices is not None:
        obs_list = [int(x) for x in observed_item_indices]
        expected_set, obs_set = set(range(1, int(declared_item_count) + 1)), set(obs_list)
        if len(obs_list) != len(obs_set) or obs_set != expected_set:
            missing, extra = sorted(expected_set - obs_set), sorted(obs_set - expected_set)
            dups = sorted({x for x in obs_list if obs_list.count(x) > 1})
            fc.block("RENDER_ENUM_COUNT_MISMATCH", f"声明条数 N={declared_item_count} 与实际枚举不一致: missing={missing}, extra={extra}, duplicates={dups}", target_id=target_id, details={"declared": declared_item_count, "missing": missing, "extra": extra, "duplicates": dups})

    for rec in four_hop_records:
        rec_id = str(rec.get("row_id") or rec.get("req_id") or target_id)
        claimed_grounded = str(rec.get("grounding_status", "")) == "grounded" or str(rec.get("claimed_compliance", "")) == "compliant"
        hop_broken = any(str(v) in {"missing", "mismatch"} for v in (rec.get("hop_statuses") or {}).values())
        if (bool(rec.get("brochure_capability_only", False)) or not bool(rec.get("bom_included", False)) or not bool(rec.get("evidence_complete", False)) or hop_broken) and claimed_grounded:
            if bool(rec.get("is_mandatory", True)):
                fc.block("REVIEW_STAR_FOUR_HOP_GAP", f"★ 条款 {rec_id} 四跳证据链不完整（仅彩页能力或缺少本次实配 BOM/完整证明），严禁标为 grounded/compliant", target_id=rec_id, details=rec)
            else:
                fc.note("REVIEW_STAR_FOUR_HOP_GAP", f"一般条款 {rec_id} 四跳证据链待补全，需人工复核", target_id=rec_id, details=rec)
    return fc.items


def det_020_checklist_and_docx_layout_findings(
    observed: dict[str, Any],
    *,
    target_id: str = "vendor_materials_checklist_docx",
    policy: dict[str, Any] | None = None,
) -> list[Finding]:
    """DET-020: Traditional vendor materials checklist anti-AI-packaging & submission DOCX layout."""
    pol = policy or load_phrase_policy()
    fc = FindingCollector("DET-020")
    loc = {"section_id": target_id}

    def _p2b(code: str, msg: str, fix: str, domain: str = "checklist", *, severity: str = "blocker", matched: str = "") -> None:
        fc.p2b(code, msg, severity=severity, target_id=target_id, location=loc, matched=matched, suggested_fix=fix, section_domain=domain)

    first_style, first_text = str(observed.get("first_paragraph_style") or ""), str(observed.get("first_paragraph_text") or "")
    if first_style and (first_style.lower().replace(" ", "") != "heading1" or (first_text and not first_text.startswith("一、") and not observed.get("first_paragraph_has_numPr"))):
        _p2b("CHECKLIST_AI_PACKAGING_DETECTED", "清单首个正文段落必须是 Heading 1 且以“一、”开头", "删除封面/概况表，首段直接进入条目并采用原生中文多级编号", matched=first_text)
    if observed.get("section_break_before_first") or observed.get("manual_page_break_before_first"):
        _p2b("CHECKLIST_AI_PACKAGING_DETECTED", "清单首段前存在分节符或手工分页符", "移除封面与前置分节/分页")
    first_headers = [str(x) for x in (observed.get("first_table_headers") or [])]
    if observed.get("has_cover") or observed.get("summary_table_before_first") or any(re.search(r"项目概况|统计汇总|生成时间", h) for h in first_headers):
        _p2b("CHECKLIST_AI_PACKAGING_DETECTED", "清单禁止封面、首页概况/统计表或生成时间标记", "删除封面与概况表，仅保留材料清单正文")
    if observed.get("notice_box") or observed.get("paragraph_shading_or_border"):
        _p2b("CHECKLIST_AI_PACKAGING_DETECTED", "清单禁止灰底提示框、段落底纹或段落边框", "移除提示框和装饰性底纹")
    hf_text = " ".join(str(x) for x in (observed.get("headers_footers") or []))
    if re.search(r"GAW|Generated\s+by|\bAI\b", hf_text, re.IGNORECASE):
        _p2b("CHECKLIST_AI_PACKAGING_DETECTED", "清单页眉/页脚不得出现系统标识或 AI 生成标记", "仅保留必要的中性页眉页脚", matched=hf_text)

    generated = str(observed.get("generated_text") or observed.get("full_text") or "")
    for quote in sorted((str(x) for x in (observed.get("tender_quote_texts") or []) if x), key=len, reverse=True):
        generated = generated.replace(quote, " " * len(quote))
    for pattern, label in pol.get("checklist_forbidden_meta_labels", ()):
        if match := pattern.search(generated):
            _p2b("CHECKLIST_META_LABEL_LEAK", f"清单系统生成文本出现禁用 AI 元标签: {label}", "删除元标签与编标建议，仅保留材料要求", matched=match.group(0))
    if internal := _CHECKLIST_INTERNAL_RE.search(generated):
        _p2b("CHECKLIST_INTERNAL_OR_QUOTE_LEAK", f"清单正文泄露内部 ID、证据 ID、引用令牌或报价字段: {internal.group(0)}", "移除内部标识和报价字段，只保留可交付给厂商的正文", matched=internal.group(0))
    if forbidden := next((lbl for pat, lbl in pol.get("phase2b_forbidden_terms", ()) if pat.search(generated)), None):
        _p2b("CHECKLIST_AI_PACKAGING_DETECTED", f"清单正文出现生成性禁词: {forbidden}", "删除禁词并保留招标原文", matched=forbidden)

    if (fidelity := observed.get("fidelity_ratio")) is not None and float(fidelity) < 0.80:
        _p2b("CHECKLIST_VERBATIM_FIDELITY_LOW", f"清单招标原文保真率 {float(fidelity):.0%} 低于 80%", "以冻结片段谱系逐字保留必留要素，不以重复引用补足")
    for hl in observed.get("highlights") or []:
        item = hl if isinstance(hl, dict) else {"category": hl}
        cat, color = str(item.get("category") or ""), str(item.get("color") or "yellow").lower()
        if color != "yellow" or cat not in _ALLOWED_HIGHLIGHT_CATEGORIES:
            _p2b("CHECKLIST_HIGHLIGHT_POLICY_VIOLATION", f"清单高亮仅允许黄色五类白名单，实际 color={color}, category={cat or 'missing'}", "改用黄色高亮或移除高亮；禁止红字/底纹模拟")
            break
    if observed.get("red_text_or_cell_shading_used_as_highlight"):
        _p2b("CHECKLIST_HIGHLIGHT_POLICY_VIOLATION", "清单使用红字或单元格/段落底纹模拟高亮", "仅使用 w:highlight=yellow 标注五类核心要素")
    if (ratio := observed.get("highlight_ratio")) is not None and float(ratio) > 0.15:
        _p2b("CHECKLIST_HIGHLIGHT_RATIO_EXCEEDED", f"清单黄色高亮覆盖率 {float(ratio):.1%} 超过 15%", "收窄高亮至核心交付物、签章、硬期限、投标有效期、废标红线", severity="improvement")

    fonts = [str(x) for x in (observed.get("fonts") or [])]
    if any(font not in {"微软雅黑", "Microsoft YaHei"} for font in fonts):
        _p2b("CHECKLIST_TYPOGRAPHY_VIOLATION", "清单字体必须统一为微软雅黑", "显式写入 ascii/hAnsi/eastAsia/cs 微软雅黑", matched=",".join(fonts))
    if int(observed.get("theme_color_count") or 0) > 0:
        _p2b("CHECKLIST_TYPOGRAPHY_VIOLATION", "清单仍含 themeColor/themeShade/themeTint 主题色", "移除全部主题色属性并写显式 000000")
    if str(observed.get("text_color") or "000000").lower() not in {"000000", "#000000"}:
        _p2b("CHECKLIST_TYPOGRAPHY_VIOLATION", "清单正文必须为纯黑 000000", "统一设置为纯黑字")
    if observed.get("included_count") == 0:
        _p2b("CHECKLIST_EMPTY_SCOPE_OR_ALERT_IN_BODY", "清单没有已确认入选条目，禁止导出空清单", "返回 NO_VENDOR_ITEMS，并在回执而非正文说明排除原因")
    if observed.get("alerts_in_body"):
        _p2b("CHECKLIST_EMPTY_SCOPE_OR_ALERT_IN_BODY", "回执告警/排除原因被写入清单正文", "将告警与排除 ID 仅写入独立 JSON 回执")

    for heading in observed.get("heading_levels") or []:
        txt = str(heading.get("text") or "")
        if int(heading.get("level", 1)) > 0 and re.match(
            r"^(?:\d+(?:\.\d+)*[ .、]|第[一二三四五六七八九十\d]+[章节目])", txt
        ):
            _p2b("DOCX_MULTILEVEL_HEADING_DRIFT", f"标题含手拼序号前缀: {txt[:40]}", "移除手拼前缀，改用 Heading 1–9 原生 numPr", "docx", matched=txt)
    if observed.get("is_submission_grade") and not observed.get("has_heading_numbering"):
        _p2b("DOCX_MULTILEVEL_HEADING_DRIFT", "交标级 DOCX 缺 Heading 1–9 原生多级编号", "写入 numbering.xml 并让 Heading 1–9 共用 numId", "docx")
    if int(observed.get("theme_color_count") or 0) > 0 or observed.get("rpr_order_violation"):
        _p2b("DOCX_OOXML_RPR_OR_THEME_VIOLATION", "DOCX 仍含主题色或 rPr 子元素次序违规", "清理 themeColor/主题字体并按 CT_RPr 次序写入", "docx")
    required_fields = {"PAGE", "NUMPAGES", "TOC"}
    if observed.get("is_submission_grade") and not required_fields <= set(observed.get("fields") or []):
        _p2b("DOCX_FIELD_MISSING", f"交标级 DOCX 缺域: {sorted(required_fields - set(observed.get('fields') or []))}", "写入 PAGE/NUMPAGES 页脚与 TOC 目录域", "docx")
    if observed.get("manual_page_breaks") or observed.get("image_overflow"):
        _p2b("DOCX_MANUAL_PAGE_BREAK_OR_IMAGE_OVERFLOW", "DOCX 存在手工分页符或图片越界/裁切", "改用 page_break_before 并按版心等比缩放图片", "docx")
    for width in observed.get("image_widths_cm") or []:
        if float(width) < 15.5 or float(width) > 16.0:
            _p2b("DOCX_MANUAL_PAGE_BREAK_OR_IMAGE_OVERFLOW", f"图片宽度 {width}cm 超出 15.5–16.0cm 版心", "按 15.6cm × 22.0cm 双边等比缩放", "docx")
            break
    return fc.items
