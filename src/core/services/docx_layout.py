"""Deterministic Word layout helpers for Phase 2b submission-grade exports."""

from __future__ import annotations

from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, RGBColor
from typing import Any

FONT_NAME = "微软雅黑"
_HEADING_STYLES = {"Normal", *(f"Heading {level}" for level in range(1, 10))}


def _clean_rpr(rpr) -> None:
    if rpr is None:
        return
    for tag in ("w:i", "w:iCs"):
        for node in list(rpr.findall(qn(tag))):
            rpr.remove(node)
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
    if color is None:
        color = OxmlElement("w:color")
        rpr.append(color)
    for attr in ("w:themeColor", "w:themeShade", "w:themeTint"):
        if color.get(qn(attr)) is not None:
            del color.attrib[qn(attr)]
    color.set(qn("w:val"), "000000")


def clean_styles(document) -> None:
    for style in document.styles:
        if str(getattr(style, "name", "")) not in _HEADING_STYLES:
            continue
        style.font.name = FONT_NAME
        style.font.italic = False
        style.font.color.rgb = RGBColor(0, 0, 0)
        _clean_rpr(style.element.get_or_add_rPr())


def clean_run(run) -> None:
    run.font.name = FONT_NAME
    run.font.italic = False
    run.font.color.rgb = RGBColor(0, 0, 0)
    _clean_rpr(run._element.get_or_add_rPr())


def clean_document_runs(document) -> None:
    for paragraph in document.paragraphs:
        for run in paragraph.runs:
            clean_run(run)
    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                for paragraph in cell.paragraphs:
                    for run in paragraph.runs:
                        clean_run(run)


def apply_a4(document) -> None:
    for section in document.sections:
        section.page_width = Cm(21.0)
        section.page_height = Cm(29.7)
        section.left_margin = Cm(2.5)
        section.right_margin = Cm(2.5)
        section.top_margin = Cm(2.54)
        section.bottom_margin = Cm(2.54)


def configure_heading_numbering(document) -> int:
    """Install Heading 1-9 native multilevel numbering.

    ``w:abstractNum`` is inserted before the first ``w:num`` as required by
    ECMA-376 and the document layout conventions.
    """
    try:
        numbering = document.part.numbering_part.element
    except (KeyError, AttributeError, ValueError):
        # A third-party DOCX may legitimately omit numbering.xml.  Do not
        # crash the export; callers fall back to the controlled template or
        # can install numbering before rendering.
        return 0
    abstract_ids = [int(node.get(qn("w:abstractNumId"), "0")) for node in numbering.findall(qn("w:abstractNum"))]
    num_ids = [int(node.get(qn("w:numId"), "0")) for node in numbering.findall(qn("w:num"))]
    abstract_id = max(abstract_ids + [-1]) + 1
    num_id = max(num_ids + [0]) + 1
    abstract = OxmlElement("w:abstractNum")
    abstract.set(qn("w:abstractNumId"), str(abstract_id))
    multi = OxmlElement("w:multiLevelType")
    multi.set(qn("w:val"), "multilevel")
    abstract.append(multi)
    heading_styles = tuple(f"Heading{level}" for level in range(1, 10))
    for level, style_id in enumerate(heading_styles):
        lvl = OxmlElement("w:lvl")
        lvl.set(qn("w:ilvl"), str(level))
        start = OxmlElement("w:start")
        start.set(qn("w:val"), "1")
        lvl.append(start)
        num_fmt = OxmlElement("w:numFmt")
        num_fmt.set(qn("w:val"), "decimal")
        lvl.append(num_fmt)
        p_style = OxmlElement("w:pStyle")
        p_style.set(qn("w:val"), style_id)
        lvl.append(p_style)
        suffix = OxmlElement("w:suff")
        suffix.set(qn("w:val"), "space")
        lvl.append(suffix)
        lvl_text = OxmlElement("w:lvlText")
        lvl_text.set(qn("w:val"), ".".join(f"%{index + 1}" for index in range(level + 1)))
        lvl.append(lvl_text)
        lvl_jc = OxmlElement("w:lvlJc")
        lvl_jc.set(qn("w:val"), "left")
        lvl.append(lvl_jc)
        p_pr = OxmlElement("w:pPr")
        ind = OxmlElement("w:ind")
        ind.set(qn("w:left"), str(level * 420))
        ind.set(qn("w:hanging"), "420")
        p_pr.append(ind)
        lvl.append(p_pr)
        abstract.append(lvl)
    first_num = numbering.find(qn("w:num"))
    if first_num is not None:
        first_num.addprevious(abstract)
    else:
        numbering.append(abstract)
    num = OxmlElement("w:num")
    num.set(qn("w:numId"), str(num_id))
    abstract_ref = OxmlElement("w:abstractNumId")
    abstract_ref.set(qn("w:val"), str(abstract_id))
    num.append(abstract_ref)
    numbering.append(num)

    for level, style_name in enumerate(tuple(f"Heading {level}" for level in range(1, 10))):
        try:
            style = document.styles[style_name]
        except KeyError:
            continue
        p_pr = style.element.find(qn("w:pPr"))
        if p_pr is None:
            p_pr = OxmlElement("w:pPr")
            style.element.append(p_pr)
        num_pr = p_pr.find(qn("w:numPr"))
        if num_pr is None:
            num_pr = OxmlElement("w:numPr")
        insert_ppr_numpr(p_pr, num_pr)
        ilvl = OxmlElement("w:ilvl")
        ilvl.set(qn("w:val"), str(level))
        num_pr.append(ilvl)
        num_id_node = OxmlElement("w:numId")
        num_id_node.set(qn("w:val"), str(num_id))
        num_pr.append(num_id_node)
    return num_id


_PPR_BEFORE_NUMPR = {"w:pStyle", "w:keepNext", "w:keepLines", "w:pageBreakBefore",
                     "w:framePr", "w:widowControl"}
_SETTINGS_AFTER_UPDATE_FIELDS = {
    "w:hdrShapeDefaults", "w:footnotePr", "w:endnotePr", "w:compat", "w:docVars",
    "w:rsids", "w:mathPr", "w:attachedSchema", "w:themeFontLang",
    "w:clrSchemeMapping", "w:doNotIncludeSubdocsInStats",
    "w:doNotAutoCompressPictures", "w:forceUpgrade", "w:captions",
    "w:readModeInkLockDown", "w:smartTagType", "w:schemaLibrary",
    "w:shapeDefaults", "w:doNotEmbedSmartTags", "w:decimalSymbol",
    "w:listSeparator", "w:docId", "w:defaultImageDpi",
}


def insert_ppr_numpr(p_pr: Any, num_pr: Any) -> None:
    existing = p_pr.find(qn("w:numPr"))
    if existing is not None:
        p_pr.remove(existing)
    insert_at = 0
    for index, child in enumerate(list(p_pr)):
        if child.tag in {qn(tag) for tag in _PPR_BEFORE_NUMPR}:
            insert_at = index + 1
    p_pr.insert(insert_at, num_pr)


def ensure_update_fields_setting(settings: Any) -> None:
    existing = settings.find(qn("w:updateFields"))
    if existing is not None:
        settings.remove(existing)
    update = OxmlElement("w:updateFields")
    update.set(qn("w:val"), "true")
    insert_at = len(list(settings))
    for index, child in enumerate(list(settings)):
        if child.tag in {qn(tag) for tag in _SETTINGS_AFTER_UPDATE_FIELDS}:
            insert_at = index
            break
    settings.insert(insert_at, update)


def _field_run(paragraph, instruction: str, *, placeholder: str = "1") -> None:
    begin = OxmlElement("w:fldChar")
    begin.set(qn("w:fldCharType"), "begin")
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = instruction
    separate = OxmlElement("w:fldChar")
    separate.set(qn("w:fldCharType"), "separate")
    text = OxmlElement("w:t")
    text.text = placeholder
    end = OxmlElement("w:fldChar")
    end.set(qn("w:fldCharType"), "end")
    run = paragraph.add_run()
    run._r.append(begin)
    run._r.append(instr)
    run._r.append(separate)
    run._r.append(text)
    run._r.append(end)
    clean_run(run)


def add_page_fields(document) -> None:
    for section in document.sections:
        footer = section.footer
        paragraph = footer.paragraphs[0] if footer.paragraphs else footer.add_paragraph()
        paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _field_run(paragraph, "PAGE")
        paragraph.add_run(" / ")
        _field_run(paragraph, "NUMPAGES")


def add_toc_field(document, title: str = "目录") -> None:
    heading = document.add_heading(title, level=1)
    clean_run(heading.runs[0]) if heading.runs else None
    paragraph = document.add_paragraph()
    _field_run(paragraph, ' TOC \\o "1-3" \\h \\z \\u ', placeholder="更新域以生成目录")
    settings = document.settings.element
    ensure_update_fields_setting(settings)


_CT_TBLPR_ORDER = (
    "tblStyle", "tblpPr", "tblOverlap", "bidiVisual", "tblStyleRowBandSize",
    "tblStyleColBandSize", "tblW", "jc", "tblCellSpacing", "tblInd", "tblBorders",
    "shd", "tblLayout", "tblCellMar", "tblLook", "tblCaption", "tblDescription",
    "tblPrChange",
)


def _reorder_tbl_pr(tbl_pr: Any) -> None:
    children = list(tbl_pr)
    for child in children:
        tbl_pr.remove(child)
    order = {name: index for index, name in enumerate(_CT_TBLPR_ORDER)}
    def sort_key(item: tuple[int, Any]) -> tuple[int, int]:
        index, child = item
        local = str(child.tag).rsplit("}", 1)[-1]
        return (order.get(local, len(order)), index)
    for _index, child in sorted(enumerate(children), key=sort_key):
        tbl_pr.append(child)


def decorate_table(table, *, grey_header: bool = False) -> None:
    tbl_pr = table._tbl.tblPr
    for tag in ("w:tblBorders", "w:tblW", "w:tblLayout"):
        for existing in list(tbl_pr.findall(qn(tag))):
            tbl_pr.remove(existing)
    borders = OxmlElement("w:tblBorders")
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        node = OxmlElement(f"w:{edge}")
        node.set(qn("w:val"), "single")
        node.set(qn("w:sz"), "4")
        node.set(qn("w:space"), "0")
        node.set(qn("w:color"), "000000")
        borders.append(node)
    tbl_pr.append(borders)
    width = OxmlElement("w:tblW")
    width.set(qn("w:type"), "dxa")
    width.set(qn("w:w"), "9072")
    tbl_pr.append(width)
    layout = OxmlElement("w:tblLayout")
    layout.set(qn("w:type"), "fixed")
    tbl_pr.append(layout)
    _reorder_tbl_pr(tbl_pr)
    for row_index, row in enumerate(table.rows):
        tr_pr = row._tr.get_or_add_trPr()
        if tr_pr.find(qn("w:cantSplit")) is None:
            tr_pr.append(OxmlElement("w:cantSplit"))
        if row_index == 0 and tr_pr.find(qn("w:tblHeader")) is None:
            tr_pr.append(OxmlElement("w:tblHeader"))
        for cell in row.cells:
            tc_pr = cell._tc.get_or_add_tcPr()
            shd = tc_pr.find(qn("w:shd"))
            if shd is not None:
                tc_pr.remove(shd)
            if grey_header and row_index == 0:
                shd = OxmlElement("w:shd")
                shd.set(qn("w:val"), "clear")
                shd.set(qn("w:fill"), "D9D9D9")
                tc_pr.append(shd)
            for paragraph in cell.paragraphs:
                for run in paragraph.runs:
                    clean_run(run)
