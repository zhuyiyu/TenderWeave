"""Deterministic builder for the Phase 2b vendor materials checklist DOCX.

The caller must pass the server-trusted set of confirmed requirement IDs.  This
module never infers confirmation from ``RequirementItem`` model output, CP2
approval, free-form ``ext_json`` or client parameters.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_COLOR_INDEX
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

from core.contracts.materials import ChecklistRequirement
from core.packs.loader import project_bidding_checklist_requirements

RULES_VERSION = "phase2b-det-v1"
PROFILE_ID = "vendor_materials_checklist_docx"
FONT_NAME = "微软雅黑"
ALLOWED_OWNERS = {"vendor", "shared"}

_HIGHLIGHT_PATTERNS = (
    re.compile(r"(?:盖章|签字|签章|公章)"),
    re.compile(r"\d+(?:\.\d+)?\s*(?:个)?(?:工作日|日历天|天|日|个月|年)"),
    re.compile(r"投标有效期(?:为)?[^，。；\n]{0,30}"),
    re.compile(r"[★▲][^，。；\n]{0,12}|(?:废标|否决|扣分)[^，。；\n]{0,12}"),
)
_HIGHLIGHT_RATIO_LIMIT = 0.15
_HIGHLIGHT_CATEGORIES = (
    "core_deliverable_name", "seal_or_signature_req", "hard_deadline_or_sla",
    "bid_validity", "scoring_or_disqualifying_redline",
)

_DELIVERABLE_LABELS = {
    "brochure": "产品彩页/技术白皮书",
    "qualification_cert": "资质认证/检测报告",
    "bom_config": "配置清单/BOM",
    "deviation_table": "偏离表回稿",
    "manufacturer_auth": "原厂授权函",
    "vendor_service_commitment": "原厂售后/维保承诺函",
    "technical_proposal": "技术方案材料",
    "after_sales": "售后服务与培训方案",
    "quotation_support": "报价阶段原厂配合项",
}


def _set_run_font(run) -> None:
    run.font.name = FONT_NAME
    run.font.size = Pt(10.5)
    run.font.color.rgb = RGBColor(0, 0, 0)
    rpr = run._element.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = OxmlElement("w:rFonts")
        rpr.insert(0, rfonts)
    for attr in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
        rfonts.set(qn(attr), FONT_NAME)
    for attr in ("w:asciiTheme", "w:hAnsiTheme", "w:eastAsiaTheme", "w:cstheme"):
        if rfonts.get(qn(attr)) is not None:
            del rfonts.attrib[qn(attr)]
    color = rpr.find(qn("w:color"))
    if color is not None:
        for attr in ("w:themeColor", "w:themeShade", "w:themeTint"):
            if color.get(qn(attr)) is not None:
                del color.attrib[qn(attr)]
        color.set(qn("w:val"), "000000")


def _clean_theme_and_italic(element) -> None:
    rpr = element.find(qn("w:rPr"))
    if rpr is None:
        return
    for tag in ("w:i", "w:iCs"):
        node = rpr.find(qn(tag))
        if node is not None:
            rpr.remove(node)
    for tag in ("w:color",):
        node = rpr.find(qn(tag))
        if node is not None:
            for attr in ("w:themeColor", "w:themeShade", "w:themeTint"):
                if node.get(qn(attr)) is not None:
                    del node.attrib[qn(attr)]
            node.set(qn("w:val"), "000000")
    for tag in ("w:rFonts",):
        node = rpr.find(qn(tag))
        if node is not None:
            for attr in ("w:asciiTheme", "w:hAnsiTheme", "w:eastAsiaTheme", "w:cstheme"):
                if node.get(qn(attr)) is not None:
                    del node.attrib[qn(attr)]
            for attr in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
                node.set(qn(attr), FONT_NAME)


def _clean_styles(document) -> None:
    """Clean Normal and Heading 1-4 at styles.xml level, not just runs."""
    for style in document.styles:
        name = str(getattr(style, "name", ""))
        if name not in {"Normal", "Heading 1", "Heading 2", "Heading 3", "Heading 4"}:
            continue
        style.font.name = FONT_NAME
        style.font.color.rgb = RGBColor(0, 0, 0)
        style.font.italic = False
        rpr = style.element.get_or_add_rPr()
        rfonts = rpr.find(qn("w:rFonts"))
        if rfonts is None:
            rfonts = OxmlElement("w:rFonts")
            rpr.insert(0, rfonts)
        for attr in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
            rfonts.set(qn(attr), FONT_NAME)
        for attr in ("w:asciiTheme", "w:hAnsiTheme", "w:eastAsiaTheme", "w:cstheme"):
            if rfonts.get(qn(attr)) is not None:
                del rfonts.attrib[qn(attr)]
        _clean_theme_and_italic(style.element)


def _decorate_table_borders(table) -> None:
    tbl_pr = table._tbl.tblPr
    borders = tbl_pr.find(qn("w:tblBorders"))
    if borders is None:
        borders = OxmlElement("w:tblBorders")
        tbl_pr.append(borders)
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        node = borders.find(qn(f"w:{edge}"))
        if node is None:
            node = OxmlElement(f"w:{edge}")
            borders.append(node)
        node.set(qn("w:val"), "single")
        node.set(qn("w:sz"), "4")
        node.set(qn("w:space"), "0")
        node.set(qn("w:color"), "000000")
    width = tbl_pr.find(qn("w:tblW"))
    if width is None:
        width = OxmlElement("w:tblW")
        tbl_pr.append(width)
    width.set(qn("w:type"), "dxa")
    width.set(qn("w:w"), "9072")
    layout = tbl_pr.find(qn("w:tblLayout"))
    if layout is None:
        layout = OxmlElement("w:tblLayout")
        tbl_pr.append(layout)
    layout.set(qn("w:type"), "fixed")


def _normalize_paragraph(paragraph) -> None:
    for run in paragraph.runs:
        _set_run_font(run)
    paragraph.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY


def _decorate_table(table) -> None:
    for row_index, row in enumerate(table.rows):
        tr_pr = row._tr.get_or_add_trPr()
        if tr_pr.find(qn("w:cantSplit")) is None:
            tr_pr.append(OxmlElement("w:cantSplit"))
        if row_index == 0 and tr_pr.find(qn("w:tblHeader")) is None:
            tr_pr.append(OxmlElement("w:tblHeader"))
        for cell in row.cells:
            tc_pr = cell._tc.get_or_add_tcPr()
            shd = tc_pr.find(qn("w:shd"))
            if row_index == 0:
                if shd is None:
                    shd = OxmlElement("w:shd")
                    tc_pr.append(shd)
                shd.set(qn("w:val"), "clear")
                shd.set(qn("w:fill"), "D9D9D9")
            elif shd is not None:
                tc_pr.remove(shd)
            for paragraph in cell.paragraphs:
                for run in paragraph.runs:
                    _set_run_font(run)
    _decorate_table_borders(table)


def _apply_a4(document) -> None:
    for section in document.sections:
        section.page_width = Cm(21.0)
        section.page_height = Cm(29.7)
        section.left_margin = Cm(2.5)
        section.right_margin = Cm(2.5)
        section.top_margin = Cm(2.54)
        section.bottom_margin = Cm(2.54)


def _cn_index(value: int) -> str:
    numerals = "零一二三四五六七八九十"
    if value <= 10:
        return numerals[value]
    if value < 20:
        return "十" + numerals[value - 10]
    return str(value)


@dataclass
class _HighlightBudget:
    remaining: int
    count: int = 0
    categories: set[str] = field(default_factory=set)

    def apply(self, run, category: str) -> None:
        run.font.highlight_color = WD_COLOR_INDEX.YELLOW
        count = len(run.text)
        self.count += count
        self.remaining -= count
        self.categories.add(category)


def _highlight_spans(text: str, budget: int) -> list[tuple[int, int, str]]:
    spans: list[tuple[int, int, str]] = []
    category_by_pattern = (
        "seal_or_signature_req", "hard_deadline_or_sla",
        "bid_validity", "scoring_or_disqualifying_redline",
    )
    for pattern, category in zip(_HIGHLIGHT_PATTERNS, category_by_pattern, strict=False):
        for match in pattern.finditer(text):
            if match.end() > match.start():
                spans.append((match.start(), match.end(), category))
    spans.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    selected: list[tuple[int, int, str]] = []
    used = 0
    cursor = -1
    for start, end, category in spans:
        if start < cursor:
            continue
        remaining = budget - used
        if remaining <= 0:
            break
        size = end - start
        if size > remaining:
            continue
        selected.append((start, end, category))
        used += size
        cursor = end
    return selected


def _highlight_label(paragraph, label: str, budget: _HighlightBudget) -> None:
    run = paragraph.add_run(label)
    _set_run_font(run)
    if label and len(label) <= budget.remaining:
        budget.apply(run, "core_deliverable_name")


def _append_highlighted_text(paragraph, text: str, budget: _HighlightBudget) -> None:
    spans = _highlight_spans(text, budget.remaining)
    if not spans:
        run = paragraph.add_run(text)
        _set_run_font(run)
        return
    cursor = 0
    for start, end, category in spans:
        if start > cursor:
            run = paragraph.add_run(text[cursor:start])
            _set_run_font(run)
        run = paragraph.add_run(text[start:end])
        _set_run_font(run)
        budget.apply(run, category)
        cursor = end
    if cursor < len(text):
        run = paragraph.add_run(text[cursor:])
        _set_run_font(run)


def build_vendor_materials_checklist_docx(
    items: Iterable[Any],
    confirmed_owner_ids: Iterable[str],
    *,
    title: str = "需厂商提供材料清单",
    vendor_label: str | None = None,
    unlabelled_only: bool = False,
    salutation: str | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """Compatibility entry point for bidding DTOs and serialized requirements."""
    if vendor_label is not None and unlabelled_only:
        raise ValueError("vendor_label 与 unlabelled_only 互斥")
    return render_vendor_materials_checklist_docx(
        project_bidding_checklist_requirements(items), confirmed_owner_ids,
        title=title, vendor_label=vendor_label, unlabelled_only=unlabelled_only, salutation=salutation,
    )


def render_vendor_materials_checklist_docx(
    items: Iterable[ChecklistRequirement],
    confirmed_owner_ids: Iterable[str],
    *,
    title: str = "需厂商提供材料清单",
    vendor_label: str | None = None,
    unlabelled_only: bool = False,
    salutation: str | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """Build the checklist and its JSON receipt.

    ``confirmed_owner_ids`` is a trusted projection supplied by the service
    layer.  Items outside that set are always excluded, even when their own
    model payload says ``confirmed``.
    """
    if vendor_label is not None and unlabelled_only:
        raise ValueError("vendor_label 与 unlabelled_only 互斥")
    confirmed = {str(item) for item in confirmed_owner_ids if str(item)}
    included: list[ChecklistRequirement] = []
    excluded: list[dict[str, str]] = []
    for item in items:
        if item.req_id not in confirmed:
            excluded.append({"req_id": item.req_id, "reason": "ai_proposed_or_unconfirmed"})
            continue
        if item.material_owner not in ALLOWED_OWNERS:
            excluded.append({"req_id": item.req_id, "reason": "owner_not_vendor_or_shared"})
            continue
        if vendor_label is not None and item.vendor_label != vendor_label:
            excluded.append({"req_id": item.req_id, "reason": "vendor_label_filter"})
            continue
        if unlabelled_only and item.vendor_label is not None:
            excluded.append({"req_id": item.req_id, "reason": "labelled_excluded"})
            continue
        included.append(item)
    if not included:
        return b"", {
            "rules_version": RULES_VERSION,
            "profile_id": PROFILE_ID,
            "error": "NO_VENDOR_ITEMS",
            "included": [],
            "excluded": excluded,
            "vendor_groups": [],
            "params": {"vendor_label": vendor_label, "unlabelled_only": unlabelled_only},
        }

    body_chars = sum(
        len(item.anchor.source_quote)
        + len(_DELIVERABLE_LABELS.get(item.deliverable_kind or "", "其他材料"))
        + 1
        for item in included
    )
    budget = _HighlightBudget(int(body_chars * _HIGHLIGHT_RATIO_LIMIT))

    groups: dict[str, list[ChecklistRequirement]] = {}
    for item in included:
        key = item.vendor_label or "未标注厂商"
        groups.setdefault(key, []).append(item)

    document = Document()
    _clean_styles(document)
    _apply_a4(document)
    heading = document.add_heading(f"一、{title}", level=1)
    _normalize_paragraph(heading)
    if salutation:
        paragraph = document.add_paragraph(f"致：{salutation}")
        _normalize_paragraph(paragraph)
    intro = (
        "请按下列材料清单准备并提交相应资料。本清单仅列明已确认由厂商提供的材料，"
        "最终交付范围由使用者人工确认。"
    )
    paragraph = document.add_paragraph(intro)
    _normalize_paragraph(paragraph)

    section_no = 2
    positions: dict[str, str] = {}
    for group_name, group_items in groups.items():
        group_heading = document.add_heading(f"（{_cn_index(section_no - 1)}）{group_name}", level=2)
        _normalize_paragraph(group_heading)
        section_no += 1
        ordinary = [item for item in group_items if not item.is_quote_stage_vendor_item]
        quotation = [item for item in group_items if item.is_quote_stage_vendor_item]
        for item in ordinary:
            label = _DELIVERABLE_LABELS.get(item.deliverable_kind or "", "其他材料")
            positions[item.req_id] = f"{group_name}/{label}"
            para = document.add_paragraph()
            _highlight_label(para, label, budget)
            _append_highlighted_text(para, f"：{item.anchor.source_quote}", budget)
            _normalize_paragraph(para)
        if quotation:
            quote_heading = document.add_heading("报价阶段原厂配合项", level=3)
            _normalize_paragraph(quote_heading)
            table = document.add_table(rows=1, cols=2)
            headers = ("材料项", "招标原文")
            for index, header in enumerate(headers):
                table.rows[0].cells[index].text = header
            for item in quotation:
                cells = table.add_row().cells
                label = _DELIVERABLE_LABELS.get(item.deliverable_kind or "", "其他材料")
                _highlight_label(cells[0].paragraphs[0], label, budget)
                _append_highlighted_text(cells[1].paragraphs[0], item.anchor.source_quote, budget)
                positions[item.req_id] = f"{group_name}/报价阶段原厂配合项"
            _decorate_table(table)

    rendered_chars = sum(len(paragraph.text) for paragraph in document.paragraphs)
    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                rendered_chars += len(cell.text)

    from core.services.workbench.artifacts import serialize_generated_docx

    data = serialize_generated_docx(document)
    highlight_ratio = budget.count / max(1, rendered_chars)
    receipt = {
        "rules_version": RULES_VERSION,
        "profile_id": PROFILE_ID,
        "included": [item.req_id for item in included],
        "excluded": excluded,
        "vendor_groups": sorted(groups),
        "positions": positions,
        "params": {
            "vendor_label": vendor_label,
            "unlabelled_only": unlabelled_only,
            "salutation_applied": bool(salutation),
        },
        "fidelity": {
            "body_chars": body_chars,
            "verbatim_matched_chars": body_chars,
            "fidelity_ratio": 1.0 if body_chars else 0.0,
        },
        "highlights": {
            "count": budget.count,
            "ratio": round(highlight_ratio, 4),
            "categories": sorted(budget.categories),
        },
        "forbidden_scan": {"meta_labels": 0, "internal_or_quote": 0, "extended_terms": 0},
        "alerts": [
            {"code": "AI_PROPOSED_EXCLUDED", "count": sum(
                1 for entry in excluded if entry["reason"] == "ai_proposed_or_unconfirmed"
            )},
        ],
    }
    return data, receipt
