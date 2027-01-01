# fmt: off
"""D3 PDF 转图分章合册与 D4 技术指标红框截图举证（纯本地 0-LLM，依赖锁定 pypdf + Poppler）。"""
from __future__ import annotations

import hashlib
import io
import json
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
import unicodedata
import uuid
import zipfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from docx import Document
from docx.document import Document as DocxDocument
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Mm, Pt, RGBColor
from docx.styles.style import ParagraphStyle
from PIL import Image, ImageChops, ImageDraw

from core.contracts.receipt import anomaly, quality_gate_for
from core.errors import ChecksBlockedError, InvalidInputError
from core.grounding.pdf_bbox import WordBox, parse_bbox_layout
from core.services.parsing.pdf_utils import PdfReader

Rect4 = tuple[float, float, float, float]
DEFAULT_DPI = 200
ACCEPTANCE_DPI = 300
_RED_HEX = "#E53935"
_W_NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
_PAGE_RE = re.compile(r"^(\d+)(?:\s*-\s*(\d+))?$")


def _ge210(v: int) -> int:
    return 255 if v >= 210 else 0

def _le80(v: int) -> int:
    return 255 if v <= 80 else 0

def _lt180(v: int) -> int:
    return 255 if v < 180 else 0

def _lt45(v: int) -> int:
    return 255 if v < 45 else 0

def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()

def _norm_model(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("（", "(").replace("）", ")")).strip().casefold()

def _norm_search(text: str) -> str:
    value = unicodedata.normalize("NFKC", str(text or "")).replace("\xad", "")
    value = value.replace("×", "x").replace("✕", "x").replace("✖", "x")
    return re.sub(r"\s+", "", value).casefold()

def _req(cond: object, msg: str, field: str | None = None) -> None:
    if not cond:
        raise InvalidInputError(msg, field=field)

def _require_tool(name: str) -> str:
    found = shutil.which(name)
    if not found:
        raise ChecksBlockedError(f"缺少系统 PDF 工具 {name}（请安装 poppler-utils）")
    return found

def _safe_raw_path(raw: Any, field: str) -> Path:
    _req(isinstance(raw, str) and raw.strip() and "\x00" not in raw, f"{field} 路径为空或含非法字符", field)
    _req(".." not in re.split(r"[/\\]+", str(raw)), f"{field} 禁止包含路径穿越段 '..'", field)
    return Path(str(raw)).expanduser()

def _resolve_pdf(raw_pdf: Any, base_dir: Path | None) -> Path:
    p = _safe_raw_path(raw_pdf, "pdf")
    p = p if p.is_absolute() or base_dir is None else base_dir / p
    _req(not p.is_symlink(), f"输入 PDF 不允许为符号链接：{raw_pdf}", "pdf")
    resolved = p.resolve()
    _req(resolved.is_file(), f"输入 PDF 文件不存在：{raw_pdf}", "pdf")
    return resolved

def _prepare_out(out: str | Path, protected: Sequence[Path]) -> Path:
    out_path = _safe_raw_path(str(out), "out")
    _req(not out_path.is_symlink(), "--out 不允许指向符号链接", "out")
    resolved = out_path.resolve()
    for prot in protected:
        try:
            same = resolved == prot or (resolved.exists() and prot.exists() and os.path.samefile(resolved, prot))
        except OSError:
            same = resolved == prot
        _req(not same, f"--out 禁止覆盖输入 PDF 或清单 JSON：{prot.name}", "out")
    _req(resolved.suffix.lower() == ".docx", "--out 输出路径必须以 .docx 结尾", "out")
    return resolved

def _load_json_input(source: Any, field: str) -> tuple[Any, Path | None]:
    if not isinstance(source, (str, Path)):
        return source, None
    p = _safe_raw_path(str(source), field).resolve()
    _req(p.is_file(), f"{field} 文件不存在：{source}", field)
    try:
        return json.loads(p.read_text(encoding="utf-8")), p
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise InvalidInputError(f"{field} 不是合法的 UTF-8 JSON：{exc}", field=field) from exc

def _check_dpi(dpi: int) -> int:
    _req(not isinstance(dpi, bool) and isinstance(dpi, int) and 36 <= dpi <= 600, "--dpi 必须是 36~600 之间的整数", "dpi")
    return dpi

def _stage_docx(path: Path, data: bytes) -> tuple[Path, dict[str, Any]]:
    """Write docx bytes to a sibling staging file; caller readbacks before atomic os.replace."""
    if not data.startswith(b"PK\x03\x04"):
        raise ChecksBlockedError("生成内容不是合法 docx（缺少 ZIP 头）")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.stem}.{uuid.uuid4().hex}.tmp.docx")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return tmp, {"bytes": len(data), "sha256": _sha256(data)}

def _parse_pages(spec: Any, page_count: int, pdf_name: str) -> tuple[list[int], bool]:
    if spec is None or (isinstance(spec, str) and not spec.strip()):
        return list(range(1, page_count + 1)), False
    _req(not isinstance(spec, bool) and isinstance(spec, (str, int)), f"{pdf_name} 的 pages 仅支持单页或闭区间如 '1,3-5'", "pages")
    selected: list[int] = []
    for token in str(spec).replace("，", ",").replace("–", "-").replace("—", "-").split(","):
        piece = token.strip()
        match = _PAGE_RE.match(piece)
        _req(bool(piece) and match is not None, f"{pdf_name} 非法页码段 {piece!r}，应为单页或闭区间如 1,3-5", "pages")
        assert match is not None
        start, end = int(match.group(1)), int(match.group(2) or match.group(1))
        _req(start >= 1 and end >= start, f"{pdf_name} 页码区间非法：{piece}", "pages")
        _req(end <= page_count, f"{pdf_name} 页码越界：{piece}（该 PDF 共 {page_count} 页）", "pages")
        selected.extend(range(start, end + 1))
    return list(dict.fromkeys(selected)), True

def _format_ranges(pages: Sequence[int]) -> str:
    if not pages:
        return ""
    ranges, start, prev = [], int(pages[0]), int(pages[0])
    for cur in [int(p) for p in pages[1:]] + [-1]:
        if cur == prev + 1:
            prev = cur
        else:
            ranges.append(str(start) if start == prev else f"{start}-{prev}")
            start = prev = cur
    return ",".join(ranges)

def read_pdf_pages(pdf_path: Path) -> list[tuple[float, float, int, bool]]:
    """Unified PDF page metadata reader shared by pdf-book and tech-proof."""
    """Return [(vis_w_pt, vis_h_pt, rotation_deg, has_text), ...] honoring /Rotate 0/90/180/270."""
    try:
        reader = PdfReader(str(pdf_path))
    except Exception as exc:
        raise InvalidInputError(f"PDF 无法解析：{pdf_path.name} ({exc})", field="pdf") from exc
    if reader.is_encrypted:
        try:
            decrypted = reader.decrypt("")
        except Exception as exc:
            raise InvalidInputError(f"PDF 加密无法以空口令解密：{pdf_path.name}", field="pdf") from exc
        _req(bool(decrypted), f"PDF 已加密且空口令解密失败（需要密码口令，请先解密）：{pdf_path.name}", "pdf")
    metas: list[tuple[float, float, int, bool]] = []
    for page in reader.pages:
        rot = int(page.get("/Rotate", 0) or 0) % 360
        box = page.cropbox if page.cropbox is not None else page.mediabox
        mw, mh = float(box.width), float(box.height)
        metas.append((mh, mw, rot, bool((page.extract_text() or "").strip()) or bool(page.images)) if rot in (90, 270) else (mw, mh, rot, bool((page.extract_text() or "").strip()) or bool(page.images)))
    return metas

def render_pdf_page(pdf_path: Path, pno: int, vis_w: float, vis_h: float, dpi: int) -> tuple[bytes, int, float]:
    """Unified PDF page rasterizer shared by pdf-book and tech-proof."""
    eff = min(dpi, 72) if vis_w > 1500 else dpi
    longest = max(vis_w, vis_h, 1.0)
    eff = max(24, min(eff, int(4200.0 * 72.0 / longest)) if longest * eff / 72.0 > 4200.0 else eff)
    pdftoppm = _require_tool("pdftoppm")
    with tempfile.TemporaryDirectory(prefix="gaw-pb-") as td:
        prefix = Path(td) / "p"
        proc = subprocess.run([pdftoppm, "-png", "-r", str(eff), "-f", str(pno), "-l", str(pno), "-singlefile", str(pdf_path), str(prefix)],
                              capture_output=True, text=True, timeout=120, check=False)
        out_png = Path(f"{prefix}.png")
        if proc.returncode != 0 or not out_png.is_file():
            raise ChecksBlockedError(f"pdftoppm 渲染失败：{pdf_path.name} 第 {pno} 页", details={"stderr": proc.stderr[:240]})
        png = out_png.read_bytes()
    with Image.open(io.BytesIO(png)) as im:
        gray = im.convert("L")
        ratio = sum(gray.histogram()[:235]) / max(gray.width * gray.height, 1)
    return png, eff, ratio


# Legacy private exports kept for existing tests and callers.
_pdf_pages_meta = read_pdf_pages
_render_page_png = render_pdf_page


def _new_styled_doc() -> DocxDocument:
    doc = Document()
    sec = doc.sections[0]
    sec.page_width, sec.page_height = Mm(210), Mm(297)
    sec.top_margin = sec.bottom_margin = Mm(18)
    sec.left_margin = sec.right_margin = Mm(20)
    for name, size, bold, font in (("Normal", 10.5, False, "宋体"), ("Title", 16.0, True, "黑体"), ("Heading 1", 14.0, True, "黑体"), ("Heading 2", 12.0, True, "黑体")):
        st = doc.styles[name]
        if isinstance(st, ParagraphStyle):
            st.font.name, st.font.size, st.font.bold, st.font.color.rgb = "Times New Roman", Pt(size), bold, RGBColor(0, 0, 0)
            st.paragraph_format.space_before, st.paragraph_format.space_after, st.paragraph_format.keep_with_next = Pt(0), Pt(2), name.startswith("Heading")
            rpr = st.element.get_or_add_rPr()
            rf = rpr.find(qn("w:rFonts"))
            if rf is None:
                rf = OxmlElement("w:rFonts")
                rpr.insert(0, rf)
            rf.set(qn("w:eastAsia"), font)
            if name == "Title":
                ppr = st.element.get_or_add_pPr()
                for b in ppr.findall(qn("w:pBdr")):
                    ppr.remove(b)
    return doc

def _add_picture(doc: DocxDocument, png: bytes, width_mm: float) -> None:
    p = doc.add_paragraph(style="Normal")
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_before, p.paragraph_format.space_after, p.paragraph_format.line_spacing = Pt(0), Pt(2), 1.0
    p.add_run().add_picture(io.BytesIO(png), width=Mm(width_mm))

def _inspect_docx(out_path: Path) -> tuple[bool, list[str], list[bytes], int, list[str]]:
    try:
        with zipfile.ZipFile(out_path) as zf:
            zip_ok, names = zf.testzip() is None, set(zf.namelist())
            rel_map = {r.attrib.get("Id", ""): (posixpath.normpath(posixpath.join("word", r.attrib.get("Target", ""))) if not r.attrib.get("Target", "").startswith("/") else r.attrib.get("Target", "").lstrip("/")) for r in ET.fromstring(zf.read("word/_rels/document.xml.rels"))}
            root = ET.fromstring(zf.read("word/document.xml"))
            breaks = len(root.findall(".//w:br[@w:type='page']", _W_NS)) + len(root.findall(".//w:pageBreakBefore", _W_NS))
            doc = Document(str(out_path))
            shas, datas = [], []
            for blip in doc._element.xpath(".//a:blip"):
                rid = str(blip.get(qn("r:embed")) or "")
                if rid not in rel_map or rel_map[rid] not in names:
                    raise KeyError(rid)
                raw = zf.read(rel_map[rid])
                shas.append(_sha256(raw))
                datas.append(raw)
        return bool(zip_ok), shas, datas, breaks, [p.text for p in doc.paragraphs]
    except (OSError, zipfile.BadZipFile, KeyError, ET.ParseError, ValueError):
        return False, [], [], -1, []

def build_pdf_book(inputs: Sequence[Mapping[str, Any]] | str | Path, out: str | Path, *,
                   chapter: str | None = None, dpi: int = DEFAULT_DPI, max_pages_warn: int = 20) -> dict[str, Any]:
    """D3：按清单将 PDF 选定页转 PNG 分章写入无分页符合册并回读核验（0-LLM）。"""
    raw_data, manifest_path = _load_json_input(inputs, "inputs_json")
    raw_data = list(raw_data) if isinstance(raw_data, Sequence) and not isinstance(raw_data, (str, bytes, bytearray)) else raw_data
    _req(isinstance(raw_data, list) and bool(raw_data), "inputs.json 必须是非空 JSON 数组", "inputs_json")
    dpi = _check_dpi(dpi)
    _req(not isinstance(max_pages_warn, bool) and isinstance(max_pages_warn, int) and max_pages_warn >= 1, "--max-pages-warn 必须是正整数", "max_pages_warn")
    base_dir, prepared = (manifest_path.parent if manifest_path else None), []
    for entry in raw_data:
        if not isinstance(entry, Mapping):
            raise InvalidInputError("inputs.json 每一项必须是 JSON 对象", field="inputs_json")
        pdf_path = _resolve_pdf(entry.get("pdf"), base_dir)
        prepared.append((pdf_path, str(entry.get("title") or "").strip() or pdf_path.stem, entry.get("pages")))
    out_path = _prepare_out(out, [p for p, _, _ in prepared] + ([manifest_path] if manifest_path else []))

    warnings, sources, rendered, pngs = [], [], [], []
    for pdf_path, title, raw_pages in prepared:
        metas = read_pdf_pages(pdf_path)
        pages, explicit = _parse_pages(raw_pages, len(metas), pdf_path.name)
        if not explicit and len(metas) > max_pages_warn:
            warnings.append(f"{title}（{pdf_path.name}）共 {len(metas)} 页，超过阈值 {max_pages_warn}，厚手册建议先摘页")
        for pno in pages:
            vis_w, vis_h, _, has_txt = metas[pno - 1]
            png, eff_dpi, ratio = render_pdf_page(pdf_path, pno, vis_w, vis_h, dpi)
            rendered.append({"pdf": pdf_path.name, "title": title, "page": pno, "dpi": eff_dpi, "sha256": _sha256(png), "w_pt": vis_w, "h_pt": vis_h, "book_index": len(rendered) + 1, "non_white_ratio": round(ratio, 6), "is_blank": ratio < 0.00002 or (ratio < 0.001 and not has_txt)})
            pngs.append(png)
        sources.append({"title": title, "pdf": pdf_path.name, "path": str(pdf_path), "pages": pages, "page_count": len(pages), "total_pdf_pages": len(metas)})

    seen_sha: dict[str, int] = {}
    dup_hashes, dup_details = [], []
    for it in rendered:
        sha = str(it["sha256"])
        if sha in seen_sha:
            first = rendered[seen_sha[sha]]
            dup_hashes.append(sha)
            dup_details.append({"pdf": it["pdf"], "page": it["page"], "sha256": sha, "duplicate_of_pdf": first["pdf"], "duplicate_of_page": first["page"]})
        else:
            seen_sha[sha] = int(it["book_index"]) - 1
    blank_details = [{"pdf": it["pdf"], "page": it["page"], "book_index": it["book_index"], "non_white_ratio": it["non_white_ratio"]} for it in rendered if it["is_blank"]]
    page_index = [{k: it[k] for k in ("book_index", "pdf", "title", "page", "dpi", "sha256", "is_blank")} for it in rendered]

    chapter_title = chapter.strip() if chapter and chapter.strip() else None
    doc = _new_styled_doc()
    doc.add_paragraph(chapter_title or "证明材料图片合册", style="Title")
    doc.add_paragraph(f"本册收录 {len(rendered)} 页证明材料原页转图（默认不加红框），附来源文件与页码索引，全文零手动分页符。")
    doc.add_paragraph("来源与页码索引", style="Heading 1")
    for src in sources:
        doc.add_paragraph(f"{src['title']}：{src['pdf']}，收录第 {_format_ranges(src['pages'])} 页（共 {src['page_count']} 页）")
    if chapter_title:
        doc.add_paragraph(chapter_title, style="Heading 1")
    pos = 0
    for src in sources:
        doc.add_paragraph(str(src["title"]), style="Heading 2" if chapter_title else "Heading 1")
        for _ in range(int(src["page_count"])):
            it = rendered[pos]
            cap = doc.add_paragraph(f"{it['pdf']} · 第 {it['page']} 页（{it['title']}）")
            cap.paragraph_format.keep_with_next, cap.paragraph_format.space_after = True, Pt(0)
            _add_picture(doc, pngs[pos], round(max(24.0, min(152.0, 218.0 * float(it["w_pt"]) / max(float(it["h_pt"]), 1.0))), 2))
            pos += 1
    buf = io.BytesIO()
    doc.save(buf)
    tmp_out, written = _stage_docx(out_path, buf.getvalue())
    try:
        ok, shas, _, breaks, _ = _inspect_docx(tmp_out)
        expected = [str(it["sha256"]) for it in rendered]
        order_match = shas == expected
        if not (ok and order_match and len(shas) == len(expected) and breaks == 0):
            raise ChecksBlockedError("证明材料合册成稿回读核验未通过", details={"embedded": len(shas), "breaks": breaks})
        os.replace(tmp_out, out_path)
    finally:
        tmp_out.unlink(missing_ok=True)
    anomalies: list[dict[str, Any]] = []
    if rendered and all(bool(it["is_blank"]) for it in rendered):
        anomalies.append(
            anomaly(
                "PDF_BOOK_ALL_BLANK",
                severity="blocking",
                auto_fixable=False,
                evidence=f"合册 {len(rendered)} 页全部为空白页，不得作为有效证明材料",
            )
        )
    elif blank_details:
        anomalies.append(
            anomaly(
                "PDF_BOOK_BLANK_PAGES",
                severity="warning",
                auto_fixable=False,
                evidence=f"合册含空白页 {len(blank_details)} 页，回读成功不代表证据成立",
            )
        )
    if dup_details:
        anomalies.append(
            anomaly(
                "PDF_BOOK_DUPLICATE_PAGES",
                severity="warning",
                auto_fixable=False,
                evidence=f"合册含重复图片 {len(dup_details)} 页，回读成功不代表证据成立",
            )
        )
    gate = quality_gate_for(anomalies)
    exit_code = 6 if gate == "fail" else (5 if gate == "warn" else 0)
    return {"ok": exit_code == 0, "kind": "draft_pdf_book", "state": "completed", "out": str(out_path), "actual_out_path": str(out_path), "path": str(out_path), **written, "chapter": chapter_title, "dpi": dpi, "llm_calls": 0, "red_box": False, "page_count": len(rendered), "image_count": len(rendered), "embedded_images": len(shas), "readback_passed": True, "manual_page_breaks": breaks, "order_sha256_match": order_match, "quality_gate": gate, "exit_code": exit_code, "anomalies": anomalies, "blank_pages": list(dict.fromkeys(int(it["page"]) for it in rendered if it["is_blank"])), "blank_page_details": blank_details, "duplicate_image_hashes": list(dict.fromkeys(dup_hashes)), "duplicate_page_details": dup_details, "warnings": warnings, "sources": sources, "page_index": page_index, "readback": {"readback_passed": True, "embedded_images": len(shas), "manual_page_breaks": breaks, "order_sha256_match": order_match}}

def _keywords_list(raw: Any) -> list[str]:
    items = [raw] if isinstance(raw, str) else raw
    _req(isinstance(items, Sequence) and not isinstance(items, (bytes, bytearray)), "keywords 必须是非空字符串数组", "keywords")
    out = [kw.strip() for kw in items if isinstance(kw, str) and kw.strip()]
    _req(bool(out) and len(out) == len(items), "keywords 必须为非空字符串数组（防止无依据伪造举证）", "keywords")
    return list(dict.fromkeys(out))

def _extract_page_words(pdf_path: Path) -> dict[int, list[WordBox]]:
    proc = subprocess.run([_require_tool("pdftotext"), "-bbox-layout", str(pdf_path), "-"], capture_output=True, text=True, timeout=60, check=False)
    if proc.returncode != 0:
        raise ChecksBlockedError(f"pdftotext 解析失败：{pdf_path.name}", details={"stderr": proc.stderr[:240]})
    by_page: dict[int, list[WordBox]] = {}
    for wb in parse_bbox_layout(proc.stdout):
        by_page.setdefault(wb.page, []).append(wb)
    return by_page

# 来源与应答共用同一套缺证/否定词表（匹配去空白归一文本），但排除“无单点故障/无数据丢失”等正向能力词。
_NEGATION_RE = re.compile(
    r"未体现|未反映|未提及|未涉及|未支持|未具备|未配置|未实现|未提供|未列示|未列出|未注明|未标注|未说明|未载明|未明示|未给出|未找到|未包含"
    r"|暂缺|暂无|缺证|缺失|缺少|待补|待补充|待核实|待核|需补充|需补齐"
    r"|不提供|不支持|不具备|不具有|不满足|不适用|不包含|不含|不涉及|无法提供|无法证明|没有(?!单点故障|数据丢失)"
    r"|无(?!单点|数据丢失)(?:质保|参数|记录|证明|材料|证据|相关|此项|该)"
    r"|notsupported|notprovided|notavailable|unsupported|unavailable|pendingverification|tobeconfirmed|noevidence"
)
_PENDING_RESPONSE_RE = _NEGATION_RE
_OPTIONAL_RE = re.compile(r"选配|另购|另行购买|optional")
_CLAUSE_SPLIT_RE = re.compile(r"[，,。；;！？!?]")
_TITLE_SEG_RE = re.compile(r"彩页|封面|文档版本|适用项目|招标文件|投标文件|项目编号|注[:：]|说明[:：]|备注[:：]")
_LIST_MARK_RE = re.compile(r"^\s*(?:[①-⑳❶-❿]|[（(]\s*\d+\s*[）)]|\d+\s*[.、)）]|[一二三四五六七八九十]+\s*[、.])")
_MODEL_CODE_STRIP_RE = re.compile(r"[A-Za-z]{1,12}\d{2,}[A-Za-z0-9._\-/()]*")
_VALUE_HINT_RE = re.compile(
    r"\d|[≥≤<>]=?|[×+]|支持|具备|兼容|提供|采用|实现|满足|包含|冗余|热插拔|无单点(?:故障)?|零丢包|零中断|不中断|不间断"
    r"|无需(?:额外)?(?:授权|许可)?|不少于|不低于|无数据丢失|no\s+single\s+point|zero\s+(?:packet\s+)?loss"
    r"|supported|redundan|hot.?swap|Gbps|Mbps|Tbps|Mpps|GE|SFP|QSFP|SNMP|VXLAN|M-LAG|Console|MGMT",
    re.I,
)
_HEADER_WORD_RE = re.compile(r"指标项|指标名称|指标|参数|项目|规格|技术要求|配置项|序号")


def _make_segment(words: Sequence[WordBox]) -> dict[str, Any]:
    ordered = sorted(words, key=lambda x: x.x1)
    pieces = [_norm_search(w.text) for w in ordered]
    return {
        "words": ordered,
        "norm": "".join(pieces),
        "text": " ".join(w.text for w in ordered),
        "rect": (min(w.x1 for w in ordered), min(w.y1 for w in ordered), max(w.x2 for w in ordered), max(w.y2 for w in ordered)),
        "y": sum((w.y1 + w.y2) / 2.0 for w in ordered) / len(ordered),
    }


def _visual_segments(words: Sequence[WordBox]) -> list[dict[str, Any]]:
    if not words:
        return []
    segments: list[dict[str, Any]] = []
    for line_idx, line in enumerate(_word_lines(words)):
        current: list[WordBox] = []
        for word in line:
            if current and (word.x1 - current[-1].x2) > 30.0:
                seg = _make_segment(current)
                seg["line_idx"] = line_idx
                segments.append(seg)
                current = []
            current.append(word)
        if current:
            seg = _make_segment(current)
            seg["line_idx"] = line_idx
            segments.append(seg)
    return segments


def _kw_boundaries_ok(text: str, word_starts: set[int], start: int, end: int, norm_kw: str) -> bool:
    """同词数字/小数点/单位字母边界严格隔离，句末英文点允许；跨空白词边界不误伤（10m 不中 10ms，6193.1TB. 可中）。"""
    if not any("0" <= ch <= "9" for ch in norm_kw):
        return True
    if start > 0 and start not in word_starts:
        prev = text[start - 1]
        if prev in "0123456789." or ("0" <= norm_kw[0] <= "9" and prev.isascii() and prev.isalpha()):
            return False
    if end < len(text) and end not in word_starts:
        nxt = text[end]
        if nxt.isdigit() or (nxt.isascii() and nxt.isalpha() and norm_kw[-1].isalnum()):
            return False
        if nxt == "." and end + 1 < len(text) and text[end + 1].isdigit():
            return False
    return True


def _segment_occurrences(seg: dict[str, Any], norm_kw: str) -> list[dict[str, Any]]:
    if not norm_kw or not seg["norm"]:
        return []
    words = seg["words"]
    pieces = [_norm_search(w.text) for w in words]
    offsets = [0]
    for piece in pieces:
        offsets.append(offsets[-1] + len(piece))
    word_starts = set(offsets[:-1])
    found: list[dict[str, Any]] = []
    pos = seg["norm"].find(norm_kw)
    while pos >= 0:
        end = pos + len(norm_kw)
        if _kw_boundaries_ok(seg["norm"], word_starts, pos, end, norm_kw):
            hit_idxs = [i for i in range(len(words)) if offsets[i] < offsets[i + 1] and offsets[i] < end and offsets[i + 1] > pos]
            if hit_idxs:
                hit = [(words[i].x1, words[i].y1, words[i].x2, words[i].y2) for i in hit_idxs]
                merged = (min(r[0] for r in hit), min(r[1] for r in hit), max(r[2] for r in hit), max(r[3] for r in hit))
                found.append({"rect": merged, "tokens": hit, "start": pos, "end": end})
        pos = seg["norm"].find(norm_kw, pos + 1)
    return found


def _combined_segment(first: dict[str, Any], second: dict[str, Any]) -> dict[str, Any]:
    words = [*first["words"], *second["words"]]
    return {
        "words": words,
        "norm": first["norm"] + second["norm"],
        "text": f"{first['text']} {second['text']}",
        "rect": (min(first["rect"][0], second["rect"][0]), min(first["rect"][1], second["rect"][1]),
                 max(first["rect"][2], second["rect"][2]), max(first["rect"][3], second["rect"][3])),
        "y": first["y"],
        "line_idx": first.get("line_idx", 0),
    }


def _context_occurrences(segments: Sequence[dict[str, Any]], norm_kw: str) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Return (context_segment, occurrence) pairs: visual segments plus explicit digit-to-unit line-wrap continuations."""
    out: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for seg in segments:
        for occ in _segment_occurrences(seg, norm_kw):
            out.append((seg, occ))
    by_line: dict[int, list[dict[str, Any]]] = {}
    for seg in segments:
        by_line.setdefault(int(seg.get("line_idx", 0)), []).append(seg)
    for line_idx in sorted(by_line):
        following = by_line.get(line_idx + 1) or []
        for seg_a in by_line[line_idx]:
            if not seg_a["norm"] or seg_a["norm"][-1] in "。；;！？!?":
                continue
            for seg_b in following:
                vgap = seg_b["rect"][1] - seg_a["rect"][3]
                if vgap < -2.0 or vgap > 18.0 or abs(seg_b["rect"][0] - seg_a["rect"][0]) > 80.0:
                    continue
                boundary = len(seg_a["norm"])
                combined = _combined_segment(seg_a, seg_b)
                for occ in _segment_occurrences(combined, norm_kw):
                    if occ["start"] >= boundary or occ["end"] <= boundary:
                        continue
                    split = boundary - int(occ["start"])
                    if 0 < split < len(norm_kw) and norm_kw[split - 1].isdigit() and norm_kw[split].isalpha():
                        out.append((combined, occ))
    return out


def _find_kw_occurrences(words: Sequence[WordBox], norm_kw: str) -> list[tuple[Rect4, list[Rect4]]]:
    """Return each phrase occurrence as (merged_rect, per_token_word_rects), matched within line or explicit wrap."""
    if not words or not norm_kw:
        return []
    return [(occ["rect"], occ["tokens"]) for _seg, occ in _context_occurrences(_visual_segments(words), norm_kw)]


def _is_checklist_or_label_only(text: str) -> bool:
    stripped = str(text or "").strip()
    if not stripped:
        return True
    if _TITLE_SEG_RE.search(stripped):
        body = re.sub(r"^\s*(?:说明|注|备注)\s*[:：]\s*", "", stripped)
        if body == stripped or not re.search(r"\d", body) or not _VALUE_HINT_RE.search(body):
            return True
    if "型号" in stripped:
        without_models = _MODEL_CODE_STRIP_RE.sub("", stripped)
        if not _VALUE_HINT_RE.search(without_models):
            return True
    if _LIST_MARK_RE.match(stripped):
        without_models = _MODEL_CODE_STRIP_RE.sub("", stripped)
        if not re.search(r"\d", without_models) or "型号" in stripped:
            return True
    return False


def _clause_context(norm: str, start: int, end: int) -> tuple[str, int, int]:
    cstart, cend = 0, len(norm)
    for mark in _CLAUSE_SPLIT_RE.finditer(norm):
        if mark.end() <= start:
            cstart = mark.end()
        elif mark.start() >= end:
            cend = mark.start()
            break
    return norm[cstart:cend], start - cstart, end - cstart


def _hit_negated(seg: dict[str, Any], start: int, end: int) -> bool:
    """子句内绑定否定：前缀否定词向后绑定，后缀否定词仅在后接非新数值对象时向前绑定，不跨标点污染。"""
    text, s, e = _clause_context(str(seg["norm"]), start, end)
    for match in _NEGATION_RE.finditer(text):
        n0, n1 = match.span()
        if n1 <= s and s - n1 <= 14:
            return True
        if 0 <= n0 - e <= 14 and not (n1 < len(text) and text[n1].isdigit()):
            return True
    return False


def _hit_optional(seg: dict[str, Any], start: int, end: int) -> bool:
    text, _s, _e = _clause_context(str(seg["norm"]), start, end)
    return bool(_OPTIONAL_RE.search(text))


def _response_pending(text: str) -> bool:
    return bool(_PENDING_RESPONSE_RE.search(_norm_search(text)))


def _response_optional(text: str) -> bool:
    return bool(_OPTIONAL_RE.search(_norm_search(text)))


def _is_model_context_segment(seg: dict[str, Any]) -> bool:
    text = str(seg.get("text") or "")
    return bool(text) and not _is_checklist_or_label_only(text)


def _find_kw_rects(words: Sequence[WordBox], norm_kw: str) -> list[Rect4]:
    return [merged for merged, _tokens in _find_kw_occurrences(words, norm_kw)]


def _search_source_hits(src: dict[str, Any], items: list[dict[str, Any]]) -> tuple[dict[int, list[WordBox]], dict[str, list[dict[str, Any]]]]:
    """Strict ALL-keywords match per source page (no partial / cross-source stitching)."""
    by_page = _extract_page_words(src["path"])
    result: dict[str, list[dict[str, Any]]] = {str(it["id"]): [] for it in items}
    for pno, words in sorted(by_page.items()):
        for it in items:
            iid, rects, ink_rects, kw_occ, all_ok = str(it["id"]), [], [], [], True
            for kw in it["keywords"]:
                occ = _find_kw_occurrences(words, _norm_search(str(kw)))
                if not occ:
                    all_ok = False
                    break
                kw_occ.append((str(kw), occ))
                rects.extend(merged for merged, _tokens in occ)
                ink_rects.extend(tok for _merged, tokens in occ for tok in tokens)
            if all_ok and rects:
                result[iid].append({"src_index": src["index"], "page": pno, "matched_keywords": list(it["keywords"]), "rects": rects, "ink_rects": ink_rects, "kw_occ": kw_occ})
    return by_page, result

def _orig_ink(gray: Image.Image, box: Rect4, sx: float, sy: float, px0: int, py0: int, cw: int, ch: int) -> int:
    rx0, ry0, rx1, ry1 = box
    tx0, ty0 = max(0, int(round(rx0 * sx)) - px0), max(0, int(round(ry0 * sy)) - py0)
    tx1, ty1 = min(cw, int(round(rx1 * sx)) - px0), min(ch, int(round(ry1 * sy)) - py0)
    m = max(0, min(2, (min(tx1 - tx0, ty1 - ty0) - 1) // 4))
    return sum(gray.crop((tx0 + m, ty0 + m, tx1 - m, ty1 - m)).histogram()[:180]) if tx1 - tx0 > 2 * m and ty1 - ty0 > 2 * m else 0

def _render_redbox_png(src_path: Path, pno: int, meta: tuple[float, float, int, bool], words: Sequence[WordBox], rects: Sequence[Rect4], dpi: int, *, ink_rects: Sequence[Rect4] | None = None) -> dict[str, Any]:
    vis_w, vis_h, _, _ = meta
    png_full, eff_dpi, _ = render_pdf_page(src_path, pno, vis_w, vis_h, dpi)
    with Image.open(io.BytesIO(png_full)) as raw_full:
        full_img = raw_full.convert("RGB")
    # pdftotext -bbox-layout emits coords in rotated visual space; map using visual (w, h)
    sx, sy = full_img.width / max(vis_w, 1.0), full_img.height / max(vis_h, 1.0)
    wy0, wy1 = max(8.0, min(r[1] for r in rects) - 150.0), min(vis_h - 8.0, max(r[3] for r in rects) + 170.0)
    x0, x1 = min(r[0] for r in rects) - 32.0, max(r[2] for r in rects) + 32.0
    for w in words:
        if w.y2 > wy0 and w.y1 < wy1:
            x0, x1 = min(x0, w.x1 - 8.0), max(x1, w.x2 + 8.0)
    x0, x1 = max(8.0, x0), min(vis_w - 8.0, x1)
    px0, py0 = max(0, int(x0 * sx)), max(0, int(wy0 * sy))
    px1, py1 = min(full_img.width, max(px0 + 8, int(round(x1 * sx)))), min(full_img.height, max(py0 + 8, int(round(wy1 * sy))))
    img = full_img.crop((px0, py0, px1, py1))
    cw, ch = img.size
    line_w, pad = max(3, int(round(eff_dpi / 40))), max(3, int(round(eff_dpi * 5 / 72)))
    # P2 fix: sample dark text pixels on the un-drawn original image BEFORE drawing #E53935 frames.
    # Pre-merge gate: every necessary keyword hit region must carry its own original ink before boxes merge.
    gray = img.convert("L")
    unique_rects = sorted({(round(r[0], 2), round(r[1], 2), round(r[2], 2), round(r[3], 2)) for r in rects})
    pre_inks = [_orig_ink(gray, r, sx, sy, px0, py0, cw, ch) for r in unique_rects]
    token_rects = sorted({(round(r[0], 2), round(r[1], 2), round(r[2], 2), round(r[3], 2)) for r in (ink_rects if ink_rects is not None else rects)})
    token_inks = [_orig_ink(gray, r, sx, sy, px0, py0, cw, ch) for r in token_rects]
    in_bounds = bool(unique_rects) and all(0 <= r[0] < r[2] <= vis_w and 0 <= r[1] < r[3] <= vis_h for r in unique_rects)
    # Every phrase/token hit region must carry its own original ink (invisible word inside a visible phrase fails).
    if not unique_rects or not token_rects or any(ink < 6 for ink in pre_inks) or any(ink < 6 for ink in token_inks):
        return {"png": None, "sha256": "", "width_px": cw, "height_px": ch, "dpi": eff_dpi, "bbox_in_bounds": in_bounds, "bbox_has_ink": False, "ink_pixels": sum(pre_inks), "drawn_boxes": []}
    boxes: list[Rect4] = []
    for x0b, y0b, x1b, y1b in unique_rects:
        if boxes and y0b <= boxes[-1][3] + 6.0 and y1b >= boxes[-1][1] - 6.0 and x0b <= boxes[-1][2] + 48.0:
            boxes[-1] = (min(boxes[-1][0], x0b), min(boxes[-1][1], y0b), max(boxes[-1][2], x1b), max(boxes[-1][3], y1b))
        else:
            boxes.append((x0b, y0b, x1b, y1b))
    inked: list[tuple[Rect4, int]] = []
    ink_pixels = 0
    for box in boxes:
        rx0, ry0, rx1, ry1 = box
        bx0, by0 = max(3, int(round(rx0 * sx)) - px0 - pad), max(3, int(round(ry0 * sy)) - py0 - pad)
        bx1, by1 = min(cw - 4, int(round(rx1 * sx)) - px0 + pad), min(ch - 4, int(round(ry1 * sy)) - py0 + pad)
        in_bounds = in_bounds and (0 <= rx0 < rx1 <= vis_w and 0 <= ry0 < ry1 <= vis_h and 3 <= bx0 < bx1 <= cw - 4 and 3 <= by0 < by1 <= ch - 4)
        ink = _orig_ink(gray, box, sx, sy, px0, py0, cw, ch)
        ink_pixels += ink
        if ink >= 6:
            inked.append((box, ink))
    if not inked:
        return {"png": None, "sha256": "", "width_px": cw, "height_px": ch, "dpi": eff_dpi, "bbox_in_bounds": in_bounds, "bbox_has_ink": False, "ink_pixels": ink_pixels, "drawn_boxes": []}
    # Merge overlapping pixel rects before drawing so red strokes never cross another frame's interior text.
    px_rects = [(max(3, int(round(b[0] * sx)) - px0 - pad), max(3, int(round(b[1] * sy)) - py0 - pad),
                 min(cw - 4, int(round(b[2] * sx)) - px0 + pad), min(ch - 4, int(round(b[3] * sy)) - py0 + pad)) for b, _ink in inked]
    merged_px: list[tuple[int, int, int, int]] = []
    for px in sorted(set(px_rects)):
        cur = px
        changed = True
        while changed:
            changed, rest = False, []
            for m in merged_px:
                if cur[0] <= m[2] and m[0] <= cur[2] and cur[1] <= m[3] and m[1] <= cur[3]:
                    cur = (min(cur[0], m[0]), min(cur[1], m[1]), max(cur[2], m[2]), max(cur[3], m[3]))
                    changed = True
                else:
                    rest.append(m)
            merged_px = rest
        merged_px.append(cur)
    # Re-check inner ink on the un-drawn original gray image for each disjoint merged box.
    final_px = []
    for bx0, by0, bx1, by1 in sorted(merged_px):
        inner_ink = sum(gray.crop((bx0 + 6, by0 + 6, bx1 - 6, by1 - 6)).histogram()[:180]) if bx1 - 6 > bx0 + 6 and by1 - 6 > by0 + 6 else 0
        if bx1 - bx0 > 12 and by1 - by0 > 12 and inner_ink >= 6:
            final_px.append((bx0, by0, bx1, by1))
    if not final_px:
        return {"png": None, "sha256": "", "width_px": cw, "height_px": ch, "dpi": eff_dpi, "bbox_in_bounds": in_bounds, "bbox_has_ink": False, "ink_pixels": ink_pixels, "drawn_boxes": []}
    draw = ImageDraw.Draw(img)
    drawn_boxes: list[tuple[int, int, int, int]] = []
    for box in final_px:
        draw.rectangle(box, outline=_RED_HEX, width=line_w)
        drawn_boxes.append(box)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    png = buf.getvalue()
    return {"png": png, "sha256": _sha256(png), "width_px": cw, "height_px": ch, "dpi": eff_dpi, "bbox_in_bounds": in_bounds, "bbox_has_ink": True, "ink_pixels": ink_pixels, "drawn_boxes": drawn_boxes}

def _red_pixels(rgb: Image.Image, box: tuple[int, int, int, int]) -> int:
    if box[2] <= box[0] or box[3] <= box[1]:
        return 0
    r, g, b = rgb.crop(box).split()
    mask = ImageChops.multiply(ImageChops.multiply(r.point(_ge210), g.point(_le80)), b.point(_le80))
    return int(mask.histogram()[255])

def _verify_redbox_blob(blob: bytes, expected_boxes: Sequence[Sequence[float]] | None = None) -> tuple[bool, bool]:
    """Read back red-box PNG against THIS run's drawn boxes only (red seals/labels elsewhere never affect verdict)."""
    with Image.open(io.BytesIO(blob)) as im:
        im.load()
        rgb = im.convert("RGB")
    w, h = rgb.size
    if w < 20 or h < 20:
        return False, False
    if expected_boxes:
        rects: list[tuple[int, int, int, int]] = []
        len_ok = True
        for rect in expected_boxes:
            if len(rect) < 4:
                len_ok = False
                rects.append((0, 0, 0, 0))
            else:
                vals = [int(round(float(v))) for v in rect[:4]]
                rects.append((vals[0], vals[1], vals[2], vals[3]))
        in_bs, borders_flags, darks = [], [], []
        for bx0, by0, bx1, by1 in rects:
            in_b = bool(0 <= bx0 < bx1 <= w and 0 <= by0 < by1 <= h and bx1 - bx0 > 12 and by1 - by0 > 12)
            in_bs.append(in_b)
            if not in_b:
                borders_flags.append(False)
                darks.append(0)
                continue
            bw, bh = bx1 - bx0, by1 - by0
            borders_flags.append(bool(_red_pixels(rgb, (bx0, by0, bx1, by0 + 4)) >= bw and _red_pixels(rgb, (bx0, by1 - 4, bx1, by1)) >= bw
                                      and _red_pixels(rgb, (bx0, by0, bx0 + 4, by1)) >= bh and _red_pixels(rgb, (bx1 - 4, by0, bx1, by1)) >= bh))
            inner = (bx0 + 6, by0 + 6, bx1 - 6, by1 - 6)
            ir, ig, ib = rgb.crop(inner).split()
            darks.append(int(ImageChops.multiply(ir.point(_lt180), ImageChops.subtract(ir, ImageChops.lighter(ig, ib)).point(_lt45)).histogram()[255]))
        # Overlapping expected boxes share a drawn cluster: sibling red strokes may cover inner pixels, so sum group dark ink.
        group_inner_ok = [d >= 6 for d in darks]
        for i in range(len(rects)):
            if group_inner_ok[i] or not in_bs[i]:
                continue
            comp, stack, seen = [], [i], {i}
            while stack:
                cur = stack.pop()
                comp.append(cur)
                ax0, ay0, ax1, ay1 = rects[cur]
                for j in range(len(rects)):
                    bx0, by0, bx1, by1 = rects[j]
                    if j not in seen and in_bs[j] and not (ax1 <= bx0 or bx1 <= ax0 or ay1 <= by0 or by1 <= ay0):
                        seen.add(j)
                        stack.append(j)
            if len(comp) > 1 and sum(darks[j] for j in comp) >= 6:
                for j in comp:
                    group_inner_ok[j] = True
        all_in_b = bool(all(in_bs))
        all_ok = bool(len_ok and all(in_bs) and all(bf and gi for bf, gi in zip(borders_flags, group_inner_ok, strict=True)))
        return all_ok, all_in_b
    bands = rgb.split()
    mask = ImageChops.multiply(ImageChops.multiply(bands[0].point(_ge210), bands[1].point(_le80)), bands[2].point(_le80))
    bbox = mask.getbbox()
    in_b = bbox is not None and bbox[0] >= 2 and bbox[1] >= 2 and bbox[2] <= w - 2 and bbox[3] <= h - 2
    dark_in = 0
    if bbox is not None and bbox[2] - bbox[0] > 10 and bbox[3] - bbox[1] > 10:
        inner = rgb.crop((bbox[0] + 5, bbox[1] + 5, bbox[2] - 5, bbox[3] - 5))
        ir, ig, ib = inner.split()[0], inner.split()[1], inner.split()[2]
        dark_mask = ir.point(_lt180)
        non_red = ImageChops.subtract(ir, ImageChops.lighter(ig, ib)).point(_lt45)
        dark_in = ImageChops.multiply(dark_mask, non_red).histogram()[255]
    return bool(mask.histogram()[255] >= 32 and in_b and dark_in >= 10), bool(in_b)

def _readback_tech(out_path: Path, expected_shas: Sequence[str], pending_expected: int, required_texts: Sequence[str], geom_ok: bool,
                   expected_boxes: Sequence[Sequence[Sequence[float]]] | None = None, expected_item_ids: Sequence[str] = ()) -> dict[str, Any]:
    ok, shas, blobs, breaks, texts = _inspect_docx(out_path)
    full_text = "\n".join(texts)
    missing_texts = [t for t in required_texts if t and t not in full_text]
    box_groups = list(expected_boxes or [])
    checks = [(_verify_redbox_blob(blobs[i], box_groups[i]) if i < len(blobs) and i < len(box_groups) else (False, False)) for i in range(len(expected_shas))]
    imgs_ok, bbox_in_bounds = (len(blobs) == len(expected_shas) and all(c[0] for c in checks)), bool(geom_ok and all(c[1] for c in checks))
    pending_paras, order_match = sum(1 for t in texts if t in {"待补充", "待补充（来源型号不匹配）", "待补充（来源页面型号不匹配）"}), shas == list(expected_shas)
    failed_ids = list(dict.fromkeys(str(expected_item_ids[i]) for i in range(min(len(expected_item_ids), len(checks))) if not all(checks[i])))
    if not failed_ids and not (ok and order_match and breaks == 0 and pending_paras == pending_expected and not missing_texts and imgs_ok and bbox_in_bounds) and expected_item_ids:
        failed_ids = [str(expected_item_ids[0])]
    passed = bool(ok and order_match and len(shas) == len(expected_shas) and breaks == 0 and imgs_ok and bbox_in_bounds and pending_paras == pending_expected and not missing_texts)
    return {"readback_passed": passed, "docx_openable": ok, "embedded_images": len(shas), "expected_images": len(expected_shas), "order_sha256_match": order_match, "images_non_empty_and_redbox": imgs_ok, "bbox_in_bounds": bbox_in_bounds, "manual_page_breaks": breaks, "pending_paragraphs": pending_paras, "missing_required_texts": missing_texts[:5], "failed_item_ids": failed_ids}

_MODEL_LABEL_RE = re.compile(r"(?:产品型号|规格型号|设备型号|型号|model(?:\s*(?:no|number))?)\s*(?:为|是|[：:])?\s*([A-Za-z0-9][A-Za-z0-9._\-/() ]{1,50})", re.I)
_MODEL_LABEL_MARK_RE = re.compile(r"(?:产品型号|规格型号|设备型号|适用型号|型号|\bmodels?\b)", re.I)
_MODEL_CODE_RE = re.compile(r"\b(?=[A-Za-z])[A-Za-z0-9]+(?:[-_./][A-Za-z0-9]+)+\b|\b[A-Za-z]{1,8}\d{3,}[A-Za-z0-9]*\b", re.I)

def _norm_model_code(text: str) -> str:
    return re.sub(r"[\s\-_()（）]+", "", text).casefold()


_PROOF_QTY_RE = re.compile(
    r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(Tbps|Gbps|Mbps|IOPS|Mpps|TB|GB|MB|PB|GE|ms|μs|us|KW|MW|kW|GHz|MHz|Hz|W|V|A|核|路|口|端口|台|套|年|个月|天|小时|%|s)(?![A-Za-z])",
    re.I,
)
_PROOF_QTY_FACTOR: dict[str, tuple[str, float]] = {
    "mb": ("cap", 1.0), "gb": ("cap", 1024.0), "tb": ("cap", 1024.0 ** 2), "pb": ("cap", 1024.0 ** 3),
    "mbps": ("rate", 1.0), "gbps": ("rate", 1000.0), "tbps": ("rate", 1000.0 ** 2),
    "μs": ("time", 0.001), "us": ("time", 0.001), "ms": ("time", 1.0), "s": ("time", 1000.0),
    "w": ("power", 1.0), "kw": ("power", 1000.0), "mw": ("power", 1000.0 ** 2),
    "hz": ("freq", 1.0), "mhz": ("freq", 1000.0 ** 2), "ghz": ("freq", 1000.0 ** 3),
}
_PROOF_BARE_MODEL_RE = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z]{2,6}[-_]?\d{3,}[A-Za-z0-9]*)(?![A-Za-z0-9_])")
_PROOF_LABEL_MODEL_RE = re.compile(r"(?:产品型号|设备型号|规格型号|型号|model)\s*[:：为]?\s*([A-Za-z0-9][A-Za-z0-9._\-]{1,30})", re.I)
_PROOF_STD_PREFIXES = frozenset({"gb", "gbt", "iso", "iec", "ieee", "itu", "rfc", "ansi"})


def _proof_quantities(text: str) -> list[tuple[float, str, str, str]]:
    out: list[tuple[float, str, str, str]] = []
    raw = str(text or "")
    for m in _PROOF_QTY_RE.finditer(raw):
        prefix = raw[max(0, m.start() - 5):m.start()]
        op = "min" if re.search(r"[≥>]|至少|不低于|不少于|以上", prefix) else (
            "max" if re.search(r"[≤<]|至多|不超过|不高于|以内|最高", prefix) else "eq"
        )
        unit = m.group(2).casefold()
        dim, factor = _PROOF_QTY_FACTOR.get(unit, (unit, 1.0))
        out.append((float(m.group(1)) * factor, dim, op, m.group(0).strip()))
    return out


def _proof_model_pairs(text: str) -> list[tuple[str, str]]:
    raw_tokens = [m.group(1) for m in _PROOF_LABEL_MODEL_RE.finditer(str(text or ""))]
    raw_tokens += [m.group(1) for m in _PROOF_BARE_MODEL_RE.finditer(str(text or ""))]
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for tok in raw_tokens:
        letters = re.match(r"[A-Za-z]+", tok)
        if letters and letters.group(0).casefold() in _PROOF_STD_PREFIXES:
            continue
        code = _norm_model_code(tok)
        if code and code not in seen:
            seen.add(code)
            out.append((tok, code))
    return out


def _response_evidence_verdict(response: str, target_model: str, evidence_texts: Sequence[str]) -> tuple[str, str, str]:
    """Check user response numeric/unit/model claims against matched evidence pages before verified."""
    resp = str(response or "").strip()
    if not resp or _response_pending(resp) or _response_optional(resp):
        return "", "", ""
    t_code = _norm_model_code(target_model)
    ev_codes = {code for txt in evidence_texts for _disp, code in _proof_model_pairs(txt)}
    for disp, code in _proof_model_pairs(resp):
        if code != t_code and code not in ev_codes:
            um = (
                f"你填写的应答中型号（{disp}）与本次拟投型号及所引原厂资料页的型号（{target_model}）不一致，"
                "不能用其他型号的资料证明这项指标，本次暂不作已举证；"
                f"请核对并改为 {target_model} 的真实应答，或补充 {disp} 对应的原厂证明材料后重新生成。"
            )
            reason = f"应答填写型号 {disp} 与拟投型号及证据页型号 {target_model} 不一致，未通过一致性核验"
            return um, reason, "model_mismatch"
    ev_by_dim: dict[str, list[tuple[float, str, str]]] = {}
    for txt in evidence_texts:
        for val, dim, op, disp in _proof_quantities(txt):
            ev_by_dim.setdefault(dim, []).append((val, op, disp))
    for val, dim, _op, disp in _proof_quantities(resp):
        evs = ev_by_dim.get(dim)
        if not evs:
            um = (
                f"你填写的应答数值/量纲（{disp}）在命中的原厂资料页证据中没有对应量纲参数可核实，不能标为已举证；"
                "请核对应答中的数值与单位是否写自这份原厂资料，或补充包含该指标数值的原厂证明页后重新生成。"
            )
            return um, f"应答数值量纲 {disp} 未在所引原厂证据页中找到对应参数依据", "missing"
        ok = any(
            (ev_op == "min" and val >= ev_val - 1e-9)
            or (ev_op == "max" and val <= ev_val + 1e-9)
            or abs(val - ev_val) < 1e-9
            for ev_val, ev_op, _disp in evs
        )
        if not ok:
            ev_disp = "、".join(list(dict.fromkeys(d for _v, _o, d in evs))[:3])
            um = (
                f"你填写的应答数值/量纲（{disp}）与所引原厂资料页证据中的数值（{ev_disp}）不一致，"
                "不能作为满足依据，本次暂不作已举证；请核对数值与单位换算（如时延单位换算、容量单位换算），"
                "按原厂资料原文修正应答或补充对应证明后重新生成。"
            )
            return um, f"应答数值 {disp} 与原厂证据数值 {ev_disp} 冲突或口径不符", "missing"
    return "", "", ""

def _model_groups(text: str) -> list[str]:
    return re.findall(r"[A-Za-z0-9]+", text)

def _model_boundary_re(target_model: str) -> re.Pattern[str] | None:
    groups = _model_groups(target_model)
    if not groups:
        return None
    body = r"[\s\-_/()（）.]*".join(re.escape(g) for g in groups)
    return re.compile(r"(?<![A-Za-z0-9_./\-])" + body + r"(?![A-Za-z0-9_\-])(?![./][A-Za-z0-9])", re.I)

def _has_full_model(text: str, target_model: str) -> bool:
    pat = _model_boundary_re(target_model)
    if pat is None:
        t_code = _norm_model_code(target_model)
        return bool(t_code and t_code in _norm_model_code(text))
    return pat.search(text) is not None

def _target_match_spans(text: str, target_model: str) -> list[tuple[int, int]]:
    pat = _model_boundary_re(target_model)
    if pat is None:
        return []
    return [(m.start(), m.end()) for m in pat.finditer(text)]

def _span_covered(start: int, end: int, spans: Sequence[tuple[int, int]]) -> bool:
    return any(a <= start and end <= b for a, b in spans)

def _cand_matches_target(cand: str, t_code: str) -> bool:
    cc = _norm_model_code(cand)
    if not cc or cc in {"model", "models", "type", "series"}:
        return True
    return bool(t_code and cc == t_code)

def _page_model_verdict(page_text: str, target_model: str, other_scopes: Sequence[str]) -> dict[str, Any]:
    """Page text corroboration: full boundary-safe target model required; A10 never proves A1."""
    t_code = _norm_model_code(target_model)
    t_groups = {g.casefold() for g in _model_groups(target_model)}
    t_spans = _target_match_spans(page_text, target_model)
    t_found = _has_full_model(page_text, target_model)
    others: list[str] = []
    for m in _MODEL_LABEL_RE.finditer(page_text):
        val = m.group(1).strip(" ()（）") or m.group(1).strip()
        if (any(ch.isdigit() for ch in val) or "-" in val) and not _has_full_model(val, target_model):
            others.append(val)
    for m in _MODEL_CODE_RE.finditer(page_text):
        tok = m.group(0)
        cc = _norm_model_code(tok)
        if not _span_covered(m.start(), m.end(), t_spans) and cc not in t_groups and not _cand_matches_target(tok, t_code):
            others.append(tok)
    for osc in other_scopes:
        if _has_full_model(page_text, osc) and not _cand_matches_target(osc, t_code):
            others.append(osc)
    others = list(dict.fromkeys(others))
    # Page carries model/series identity signals beyond plain parameter text; plain parameter pages lack model context.
    code_tokens = [_norm_model_code(m.group(0)) for m in _MODEL_CODE_RE.finditer(page_text)]
    p_code = _norm_model_code(page_text)
    model_context = bool(_MODEL_LABEL_MARK_RE.search(page_text)
                         or any(len(c) >= 3 and c not in {"model", "models"} for c in code_tokens)
                         or any(len(_norm_model_code(sc)) >= 4 and _norm_model_code(sc) in p_code for sc in other_scopes))
    return {"target_found": t_found, "other_found": bool(others), "other_models": others, "page_mismatch": bool(others and not t_found), "model_context": model_context, "excerpt": page_text.strip()[:120]}

def _word_lines(words: Sequence[WordBox]) -> list[list[WordBox]]:
    """按垂直重叠比例与中心基线距离聚类行，兼容 Helvetica 与中文字体 bbox 顶部偏移（约 3.4pt）。"""
    lines: list[list[WordBox]] = []
    stats: list[tuple[float, float]] = []
    for w in sorted(words, key=lambda x: ((x.y1 + x.y2) / 2.0, x.x1)):
        wh = max(1.0, w.y2 - w.y1)
        wcy = (w.y1 + w.y2) / 2.0
        best_idx, best_dist = -1, float("inf")
        for idx in range(len(lines) - 1, -1, -1):
            lcy, lh = stats[idx]
            if lcy < wcy - max(wh, lh):
                break
            ly1 = lcy - lh / 2.0
            overlap = min(w.y2, ly1 + lh) - max(w.y1, ly1)
            min_h = min(wh, lh)
            if overlap >= 0.5 * min_h or abs(wcy - lcy) <= 0.35 * min_h:
                dist = abs(wcy - lcy)
                if dist < best_dist:
                    best_dist, best_idx = dist, idx
        if best_idx < 0:
            lines.append([w])
            stats.append((wcy, wh))
        else:
            lines[best_idx].append(w)
            members = lines[best_idx]
            stats[best_idx] = (
                sum((x.y1 + x.y2) / 2.0 for x in members) / len(members),
                sum(max(1.0, x.y2 - x.y1) for x in members) / len(members),
            )
    lines.sort(key=lambda line: min((x.y1 + x.y2) / 2.0 for x in line))
    return [sorted(line, key=lambda x: x.x1) for line in lines]

def _line_span_rect(line: Sequence[WordBox], start: int, end: int) -> Rect4:
    offsets, pos = [0], 0
    for w in line:
        pos += len(w.text) + 1
        offsets.append(pos - 1)
    hit = [(w.x1, w.y1, w.x2, w.y2) for i, w in enumerate(line) if offsets[i] < end and offsets[i + 1] > start]
    if not hit:
        hit = [(line[0].x1, line[0].y1, line[-1].x2, line[-1].y2)]
    return (min(r[0] for r in hit), min(r[1] for r in hit), max(r[2] for r in hit), max(r[3] for r in hit))

def _words_span_rect(words: Sequence[WordBox], start: int, end: int) -> Rect4:
    offsets, pos = [0], 0
    for w in words:
        pos += len(w.text) + 1
        offsets.append(pos - 1)
    hit = [(w.x1, w.y1, w.x2, w.y2) for i, w in enumerate(words) if offsets[i] < end and offsets[i + 1] > start]
    if not hit:
        hit = [(words[0].x1, words[0].y1, words[-1].x2, words[-1].y2)]
    return (min(r[0] for r in hit), min(r[1] for r in hit), max(r[2] for r in hit), max(r[3] for r in hit))


def _model_mentions(words: Sequence[WordBox], target_model: str, other_scopes: Sequence[str]) -> tuple[list[Rect4], list[Rect4], list[str]]:
    if not words:
        return [], [], []
    pat = _model_boundary_re(target_model)
    t_groups = {g.casefold() for g in _model_groups(target_model)}
    t_code = _norm_model_code(target_model)
    joined = " ".join(w.text for w in words)
    spans: list[tuple[int, int]] = [(m.start(), m.end()) for m in pat.finditer(joined)] if pat is not None else []
    offsets, pos = [0], 0
    for w in words:
        pos += len(w.text) + 1
        offsets.append(pos - 1)
    covered_idx = {i for a, b in spans for i in range(len(words)) if offsets[i] < b and offsets[i + 1] > a}
    t_mentions = [_words_span_rect(words, a, b) for a, b in spans]
    if pat is None and _has_full_model(joined, target_model):
        t_mentions.extend(_find_kw_rects(words, _norm_search(target_model)))
    o_mentions: list[Rect4] = []
    o_labels: list[str] = []
    for m in _MODEL_CODE_RE.finditer(joined):
        tok = m.group(0)
        cc = _norm_model_code(tok)
        if _span_covered(m.start(), m.end(), spans) or cc in t_groups or cc in {"model", "models", "type", "series"}:
            continue
        o_mentions.append(_words_span_rect(words, m.start(), m.end()))
        if tok not in o_labels:
            o_labels.append(tok)
    idx_of = {id(w): i for i, w in enumerate(words)}
    for line in _word_lines(words):
        line_joined = " ".join(w.text for w in line)
        if not _MODEL_LABEL_MARK_RE.search(line_joined) or _has_full_model(line_joined, target_model):
            continue
        line_idxs = [idx_of[id(w)] for w in line]
        adjacent_covered = (line_idxs[-1] + 1 in covered_idx) or (line_idxs[0] - 1 in covered_idx)
        if any(i in covered_idx for i in line_idxs) or (adjacent_covered and not any(ch.isdigit() for ch in line_joined)):
            continue  # this label line is itself a target-model label/mention (e.g. rotated text); digit-bearing adjacent lines stay other-model candidates
        o_mentions.append((min(w.x1 for w in line), min(w.y1 for w in line), max(w.x2 for w in line), max(w.y2 for w in line)))
    for osc in other_scopes:
        if len(_norm_search(osc)) >= 3 and not _cand_matches_target(osc, t_code) and osc not in o_labels:
            for rr in _find_kw_rects(words, _norm_search(osc)):
                if any(tm[0] - 1.0 <= rr[0] and rr[2] <= tm[2] + 1.0 and tm[1] - 1.0 <= rr[1] and rr[3] <= tm[3] + 1.0 for tm in t_mentions):
                    continue  # other scope text is merely a substring of the target model name
                o_mentions.append(rr)
            o_labels.append(osc)
    return t_mentions, o_mentions, o_labels


def _single_rect_model_verdict(rect: Rect4, t_mentions: Sequence[Rect4], o_mentions: Sequence[Rect4], o_labels: Sequence[str], verdict: Mapping[str, Any]) -> tuple[str, list[str]]:
    """Attribute one hit rect to its local governing model mention (target vs sibling block)."""
    hx0, hy0, hx1, hy1 = rect

    def score(mr: Rect4) -> tuple[float, float, float] | None:
        if mr[1] > hy1:
            return None  # mention starts below the keyword hit: not its governing header
        dy = max(0.0, hy0 - mr[3])
        dx = max(0.0, hx0 - mr[2], mr[0] - hx1)
        return (dy + 0.5 * dx, dy, dx)

    def below_score(mr: Rect4) -> tuple[float, float, float]:
        dy = max(0.0, mr[1] - hy1)
        dx = max(0.0, hx0 - mr[2], mr[0] - hx1)
        return (dy + 0.5 * dx, dy, dx)

    t_gov = [s for s in (score(mr) for mr in t_mentions) if s is not None and s[1] <= 160.0 and s[2] <= 340.0]
    o_gov = [s for s in (score(mr) for mr in o_mentions) if s is not None and s[1] <= 160.0 and s[2] <= 340.0]
    if t_gov or o_gov:
        if not t_gov:
            return ("mismatch", list(o_labels) or list(verdict.get("other_models", []))) if o_gov else ("unconfirmed", [])
        t_best = min(s[0] for s in t_gov)
        o_best = min((s[0] for s in o_gov), default=None)
        if o_best is not None and o_best <= t_best + 0.5:
            return "mismatch", list(o_labels) or list(verdict.get("other_models", []))
        return "ok", []
    # Weak fallback: only mentions below the hit (rare footnote-style labels); require close sole target.
    t_below = [below_score(mr) for mr in t_mentions if below_score(mr)[1] <= 45.0]
    if t_below and not o_mentions:
        return "ok", []
    return ("mismatch", list(o_labels)) if (verdict.get("page_mismatch") and o_mentions) else ("unconfirmed", [])


def _hit_local_model_verdict(words: Sequence[WordBox], kw_occ: Sequence[tuple[str, Sequence[tuple[Rect4, Sequence[Rect4]]]]], target_model: str, other_scopes: Sequence[str], verdict: Mapping[str, Any]) -> tuple[str, list[str], list[Rect4], list[Rect4]]:
    """Verify target model column/block, indicator and value in one local visual context; reject headings, checklists and negation."""
    kws = [str(kw) for kw, _ in kw_occ]
    if not words or not kws:
        return "unconfirmed", [], [], []
    segments = _visual_segments(words)
    mentions: list[dict[str, Any]] = []
    table_mode = False
    for seg_idx, seg in enumerate(segments):
        if not _is_model_context_segment(seg):
            continue
        t_rects, o_rects, o_labels = _model_mentions(seg["words"], target_model, other_scopes)
        if not t_rects and not o_rects:
            continue
        spread = max(r[0] for r in [*t_rects, *o_rects]) - min(r[0] for r in [*t_rects, *o_rects])
        if (len(t_rects) + len(o_rects) >= 2 and spread > 50.0) or _HEADER_WORD_RE.search(seg["text"]):
            table_mode = True
        for rect in t_rects:
            mentions.append({"rect": rect, "is_target": True, "label": target_model, "seg": seg_idx, "y": seg["y"], "id": f"m{len(mentions)}"})
        for rect in o_rects:
            label = str(o_labels[0]) if o_labels else "非目标型号"
            mentions.append({"rect": rect, "is_target": False, "label": label, "seg": seg_idx, "y": seg["y"], "id": f"m{len(mentions)}"})
    if not mentions:
        return "unconfirmed", [], [], []
    min_anchor_x = min(m["rect"][0] for m in mentions)
    seg_models: dict[int, tuple[list[Rect4], list[Rect4], list[str]]] = {}
    all_occ: dict[str, list[dict[str, Any]]] = {}
    optional_kws: set[str] = set()
    for kw in kws:
        nk = _norm_search(kw)
        found: list[dict[str, Any]] = []
        for seg, occ in _context_occurrences(segments, nk):
            if _is_checklist_or_label_only(seg["text"]) or _hit_negated(seg, occ["start"], occ["end"]):
                continue
            cache_key = id(seg)
            if cache_key not in seg_models:
                seg_models[cache_key] = _model_mentions(seg["words"], target_model, other_scopes)
            seg_t, seg_o, seg_ol = seg_models[cache_key]
            seg_idx = int(seg.get("line_idx", 0))
            attribution = ""
            gov_id = ""
            other_labels: list[str] = []
            if seg_t or seg_o:
                candidates = [("target", r) for r in seg_t] + [("other", r) for r in seg_o]
                def _same_seg_dist(item: tuple[str, Rect4], occ_rect: Rect4 = occ["rect"]) -> float:
                    rr = item[1]
                    return max(0.0, occ_rect[0] - rr[2], rr[0] - occ_rect[2]) + abs(((rr[1] + rr[3]) / 2.0) - (occ_rect[1] + occ_rect[3]) / 2.0)
                attribution, _chosen_rect = min(candidates, key=_same_seg_dist)
                if attribution == "target":
                    gov_id = next((str(m["id"]) for m in mentions if m["rect"] == _chosen_rect and abs(m["y"] - seg["y"]) <= 6.0), "") or f"same:{seg_idx}"
                else:
                    other_labels = seg_ol or list(verdict.get("other_models", []))
            elif occ["rect"][2] < min_anchor_x - 5.0:
                attribution = "row_label"
            else:
                best: tuple[float, dict[str, Any]] | None = None
                for mention in mentions:
                    rr = mention["rect"]
                    if rr[1] > occ["rect"][3] + 2.0:
                        continue
                    dy = max(0.0, occ["rect"][1] - rr[3])
                    dx = max(0.0, occ["rect"][0] - rr[2], rr[0] - occ["rect"][2])
                    if dy > 220.0 or dx > 420.0:
                        continue
                    score = dy + 0.5 * dx
                    if best is None or score < best[0]:
                        best = (score, mention)
                if best is None:
                    continue
                attribution = "target" if best[1]["is_target"] else "other"
                gov_id = str(best[1]["id"])
                if attribution == "other":
                    other_labels = [str(best[1]["label"])]
            if _hit_optional(seg, occ["start"], occ["end"]):
                if attribution in {"target", "row_label"}:
                    optional_kws.add(kw)
                continue
            found.append({"rect": occ["rect"], "tokens": occ["tokens"], "seg_y": seg["y"], "attribution": attribution, "gov": gov_id, "kw": kw, "value": bool(_VALUE_HINT_RE.search(kw)), "other_labels": other_labels})
        all_occ[kw] = found
    target_or_label = {kw: [o for o in all_occ[kw] if o["attribution"] in {"target", "row_label"}] for kw in kws}
    other_only = [kw for kw in kws if not target_or_label[kw] and any(o["attribution"] == "other" for o in all_occ[kw])]
    if other_only:
        labels: list[str] = []
        for kw in other_only:
            for o in all_occ[kw]:
                if o["attribution"] == "other":
                    labels.extend(o["other_labels"])
        return "mismatch", list(dict.fromkeys(labels)) or list(verdict.get("other_models", [])), [], []
    if any(not target_or_label[kw] for kw in kws):
        return ("optional" if optional_kws else "missing"), [], [], []
    chosen: list[dict[str, Any]] = []
    if table_mode:
        target_occs = [o for kw in kws for o in all_occ[kw] if o["attribution"] == "target"]
        if not target_occs:
            return "missing", [], [], []
        rows: list[float] = []
        for y in sorted(o["seg_y"] for o in target_occs):
            if not rows or abs(y - rows[-1]) > 4.0:
                rows.append(y)
        for ry in rows:
            row_chosen: list[dict[str, Any]] = []
            row_ok = True
            has_value = False
            for kw in kws:
                hits = [o for o in all_occ[kw] if abs(o["seg_y"] - ry) <= 4.0 and o["attribution"] in {"target", "row_label"}]
                t_hits = [o for o in hits if o["attribution"] == "target"]
                if not hits:
                    row_ok = False
                    break
                if t_hits:
                    if any(o["value"] for o in t_hits):
                        has_value = True
                    row_chosen.extend(t_hits)
                elif not any(o["value"] for o in target_occs if abs(o["seg_y"] - ry) <= 4.0):
                    row_ok = False
                    break
            if row_ok and has_value and row_chosen:
                chosen = row_chosen
                break
    else:
        target_by_gov: dict[str, list[dict[str, Any]]] = {}
        for kw in kws:
            for o in all_occ[kw]:
                if o["attribution"] == "target" and o["gov"]:
                    target_by_gov.setdefault(o["gov"], []).append(o)
        for gov, occs in target_by_gov.items():
            line_ys: list[float] = []
            for y in sorted(float(o["seg_y"]) for o in occs):
                if not line_ys or abs(y - line_ys[-1]) > 4.0:
                    line_ys.append(y)
            for ly in line_ys:
                gov_chosen: list[dict[str, Any]] = []
                gov_ok = True
                has_value = False
                for kw in kws:
                    t_hits = [o for o in all_occ[kw] if o["attribution"] == "target" and o["gov"] == gov and abs(o["seg_y"] - ly) <= 4.0]
                    if t_hits:
                        if any(o["value"] for o in t_hits):
                            has_value = True
                        gov_chosen.extend(t_hits)
                        continue
                    row_hits = [o for o in all_occ[kw] if o["attribution"] == "row_label" and abs(o["seg_y"] - ly) <= 4.0]
                    if not row_hits:
                        gov_ok = False
                        break
                if gov_ok and has_value and gov_chosen:
                    chosen = gov_chosen
                    break
            if chosen:
                break
    if not chosen:
        return ("optional" if optional_kws else "missing"), [], [], []
    chosen_rects: list[Rect4] = []
    chosen_ink: list[Rect4] = []
    seen_rects: set[tuple[float, float, float, float]] = set()
    for o in chosen:
        key = (round(o["rect"][0], 2), round(o["rect"][1], 2), round(o["rect"][2], 2), round(o["rect"][3], 2))
        if key in seen_rects:
            continue
        seen_rects.add(key)
        chosen_rects.append(o["rect"])
        chosen_ink.extend(o["tokens"])
    return "ok", [], chosen_rects, chosen_ink

def build_tech_proof(spec: Mapping[str, Any] | str | Path, out: str | Path, *, dpi: int = DEFAULT_DPI) -> dict[str, Any]:
    """D4：技术指标逐项型号/口径核验 + 原文红框截图举证 + 成稿回读（0-LLM，严格同源同页全关键词匹配）。"""
    raw_spec, spec_path = _load_json_input(spec, "spec_json")
    _req(isinstance(raw_spec, Mapping), "spec.json 必须是 JSON 对象", "spec_json")
    dpi, chapter, target_model = _check_dpi(dpi), str(raw_spec.get("chapter") or "技术指标逐项举证").strip(), str(raw_spec.get("target_model") or "").strip()
    _req(bool(target_model), "target_model 不能为空（须明确拟投型号以防近似型号误证）", "target_model")
    raw_sources, raw_items = raw_spec.get("sources"), raw_spec.get("items")
    _req(isinstance(raw_sources, list) and isinstance(raw_items, list) and bool(raw_items), "sources 必须为数组且 items 必须为非空数组", "spec_json")
    base_dir, sources = (spec_path.parent if spec_path else None), []
    for idx, s in enumerate(raw_sources):
        _req(isinstance(s, Mapping), "sources 每一项必须是 JSON 对象", "sources")
        pdf_path = _resolve_pdf(s.get("pdf"), base_dir)
        model_scope, vs_raw = str(s.get("model_scope") or "").strip(), s.get("value_scope")
        vs = "series_max" if vs_raw is None or vs_raw == "" else str(vs_raw).strip().casefold()
        _req(vs in {"actual", "series_max"}, f"sources[{idx}] 的 value_scope 仅支持 actual 或 series_max", "value_scope")
        sources.append({"index": idx, "path": pdf_path, "pdf": pdf_path.name, "label": str(s.get("label") or pdf_path.stem).strip() or pdf_path.stem, "model_scope": model_scope, "value_scope": vs, "model_ok": bool(model_scope) and _norm_model(model_scope) == _norm_model(target_model), "metas": read_pdf_pages(pdf_path)})
    items, seen_ids = [], set()
    for idx, it in enumerate(raw_items):
        _req(isinstance(it, Mapping), "items 每一项必须是 JSON 对象", "items")
        iid = str(it.get("id") or f"T-{idx + 1}").strip()
        _req(bool(iid) and iid not in seen_ids, f"指标 id 为空或重复：{iid!r}", "id")
        seen_ids.add(iid)
        items.append({"id": iid, "requirement": str(it.get("requirement") or "").strip(), "keywords": _keywords_list(it.get("keywords")), "response": str(it.get("response") or "").strip()})
    out_path = _prepare_out(out, [s["path"] for s in sources] + ([spec_path] if spec_path else []))

    mismatched = [{"pdf": s["pdf"], "label": s["label"], "model_scope": s["model_scope"], "status": "model_mismatch"} for s in sources if not s["model_ok"]]
    docx = _new_styled_doc()
    docx.add_paragraph(chapter, style="Title")
    docx.add_paragraph(f"拟投型号：{target_model}。逐项核对来源适用型号与实配口径，须同一来源同页完整命中全部关键词；型号不符不作直接证明，系列上限单独标注，缺项写待补充。")
    if mismatched:
        docx.add_paragraph("型号不匹配来源（model_mismatch，不作直接证明）：" + "；".join(f"{m['label']}（{m['pdf']}，标注型号 {m['model_scope'] or '未标注'}）" for m in mismatched))

    words_by_src, hits_by_src, page_models = {}, {}, {}
    other_scopes = [s["model_scope"] for s in sources if s["model_scope"] and _norm_model(s["model_scope"]) != _norm_model(target_model)]
    for s in sources:
        s_idx = int(s["index"])
        words_by_src[s_idx], hits_by_src[s_idx] = _search_source_hits(s, items)
        s["other_scopes"] = [sc for sc in other_scopes if _norm_model(sc) != _norm_model(s["model_scope"])]
        page_models[s_idx] = {pno: _page_model_verdict(" ".join(w.text for w in words), target_model, s["other_scopes"]) for pno, words in words_by_src[s_idx].items()}
    item_details, verified_list, series_list, missing_list, mm_list, notices, expected_pngs, expected_boxes, expected_item_ids = [], [], [], [], [], [], [], [], []
    matched_model_evidence: list[dict[str, Any]] = []
    required_texts, pending_expected, has_matching = [chapter, target_model], 0, any(s["model_ok"] for s in sources)
    for it in items:
        iid, req = str(it["id"]), str(it["requirement"])
        kw_hits, series_hits, mismatch_hits, page_mm_hits, page_other_labels, unconfirmed_pages = [], [], [], [], [], []
        local_mm = False
        local_optional = False
        response_pending = _response_pending(str(it["response"]))
        response_optional = _response_optional(str(it["response"]))
        local_missing = response_pending
        for s in sources:
            hlist = hits_by_src[int(s["index"])][iid]
            if not hlist:
                continue
            if not s["model_ok"]:
                mismatch_hits.extend(hlist)
                continue
            s_idx = int(s["index"])
            for h in hlist:
                pno, verdict = int(h["page"]), page_models[s_idx][int(h["page"])]
                if verdict["page_mismatch"]:
                    page_mm_hits.append(h)
                    page_other_labels.extend(verdict["other_models"])
                elif s["value_scope"] == "actual":
                    if response_pending:
                        local_missing = True
                        continue
                    if response_optional:
                        local_optional = True
                        continue
                    local_dec, local_labels, local_rects, local_ink = _hit_local_model_verdict(words_by_src[s_idx].get(pno, []), h["kw_occ"], target_model, s["other_scopes"], verdict)
                    if local_dec == "ok":
                        kw_hits.append((s, pno, local_rects, local_ink))
                    elif local_dec == "mismatch":
                        local_mm = True
                        page_mm_hits.append(h)
                        page_other_labels.extend(local_labels or ["非目标型号"])
                    elif local_dec == "optional":
                        local_optional = True
                    elif local_dec == "missing":
                        local_missing = True
                    else:
                        unconfirmed_pages.append(pno)
                else:
                    series_hits.append((s, pno, h["rects"], h["ink_rects"]))
        chosen: list[tuple[dict[str, Any], int, Sequence[Rect4], Sequence[Rect4]]] = []
        uninked_downgrade, page_level_mm, model_ev_missing = False, False, False
        optional_missing = False
        response_conflict_um = response_conflict_reason = ""
        if kw_hits:
            status, conclusion, resp, chosen = "verified", "已举证（匹配型号实配来源）", str(it["response"]) or "满足（详见下方匹配型号原文红框截图）。", kw_hits[:4]
            hit_pages = {(int(s["index"]), pno) for s, pno, _r, _i in kw_hits}
            hit_ev_texts = [
                "\n".join(" ".join(w.text for w in line) for line in _word_lines(words_by_src[s_idx].get(pno, [])))
                for s_idx, pno in sorted(hit_pages)
            ]
            response_conflict_um, response_conflict_reason, conflict_status = _response_evidence_verdict(
                str(it["response"] or ""), target_model, hit_ev_texts
            )
            if response_conflict_um:
                status = conflict_status or "missing"
                conclusion = "待补充"
                resp = "待补充"
                chosen = []
        elif series_hits:
            status, conclusion, resp, chosen = "series_max_only", "系列上限说明（非本次实配承诺）", f"系列上限说明（非本次实配承诺）：{it['response'] or '来源仅标注系列支持上限，非本次实际配置参数。'}", series_hits[:3]
        elif page_mm_hits:
            page_level_mm = True
            status, conclusion, resp, chosen = "model_mismatch", "待补充（来源页面型号不匹配）", "待补充（来源页面型号不匹配）", []
        elif local_optional:
            optional_missing = True
            status, conclusion, resp = "missing", "待补充", "待补充"
        elif unconfirmed_pages:
            model_ev_missing = True
            status, conclusion, resp = "missing", "待补充", "待补充"
        else:
            status = "model_mismatch" if (mismatch_hits or (not has_matching and mismatched)) else "missing"
            conclusion = resp = "待补充（来源型号不匹配）" if status == "model_mismatch" else "待补充"
        shots: list[tuple[dict[str, Any], int, dict[str, Any]]] = []
        for src_info, page_no, hit_rects, hit_ink in chosen:
            s_idx = int(src_info["index"])
            shot = _render_redbox_png(src_info["path"], page_no, src_info["metas"][page_no - 1], words_by_src[s_idx].get(page_no, []), hit_rects, dpi, ink_rects=hit_ink)
            if shot["bbox_has_ink"] and shot["png"] is not None:
                shots.append((src_info, page_no, shot))
        if status in {"verified", "series_max_only"} and not shots:
            uninked_downgrade = True
            status, conclusion, resp = "missing", "待补充", "待补充"
        if response_conflict_reason and status in {"missing", "model_mismatch"}:
            docx.add_paragraph(f"说明（response_evidence_conflict）：{response_conflict_um}")
        item_model_ev = []
        for src_info, page_no, _shot in shots:
            vd = page_models[int(src_info["index"])][page_no]
            rec = {"pdf": src_info["pdf"], "page": page_no, "basis": "page_model_text" if vd["target_found"] else "source_model_scope_declaration", "evidence": vd["excerpt"]}
            item_model_ev.append(rec)
            matched_model_evidence.append({"item_id": iid, **rec})
        bbox_has_ink = bool(shots)
        screenshots_meta = [{k: shot[k] for k in ("width_px", "height_px", "dpi", "sha256", "bbox_in_bounds", "bbox_has_ink")} | {"pdf": src_info["pdf"], "label": src_info["label"], "page": page_no} for src_info, page_no, shot in shots]
        entry: dict[str, Any] = {"id": iid, "requirement": req, "status": status, "conclusion": conclusion, "response": resp, "keywords": it["keywords"], "screenshots": screenshots_meta, "bbox_in_bounds": bool(all(shot["bbox_in_bounds"] for _, _, shot in shots)), "bbox_has_ink": bbox_has_ink, "matched_model_evidence": item_model_ev}
        docx.add_paragraph(f"{iid}  {req}", style="Heading 1")
        for line in (f"要求：{req}", f"应答：{resp}"):
            docx.add_paragraph(line)
        cp = docx.add_paragraph(conclusion)
        cp.runs[0].font.bold = True
        if status in {"missing", "model_mismatch"}:
            cp.runs[0].font.color.rgb = RGBColor(0xC6, 0x28, 0x28)
            pending_expected += 1
            if uninked_downgrade:
                docx.add_paragraph(f"说明（blank_ink_downgrade）：文本层虽命中关键词 {it['keywords']}，但未画框原渲染图目标框内未检出非白暗像素（疑似不可见文字层或空白页），bbox_has_ink=false，已降级为待补充，请补充可见文字证明材料。")
            elif page_level_mm:
                labels_txt = "、".join(list(dict.fromkeys(page_other_labels))[:5]) or "非目标型号"
                scope_note = "命中位置局部邻近其他型号且同型号局部归属不足" if local_mm else "页面出现其他型号且未出现拟投型号或其核心标识"
                docx.add_paragraph(f"说明（page_model_mismatch）：来源声明型号虽与拟投型号 {target_model} 一致，但{scope_note}（{labels_txt}），禁止当作直接证明。")
            elif model_ev_missing:
                pages_txt = ", ".join(str(p) for p in sorted(set(unconfirmed_pages))[:5])
                docx.add_paragraph(f"说明（page_model_evidence_missing）：来源 model_scope 虽声明为 {target_model}，但命中关键词的第 {pages_txt} 页未检出拟投型号完整边界正向文本或同型号局部归属不足，仅凭来源声明不作已举证，列为待补充。")
            else:
                docx.add_paragraph(f"说明（model_mismatch）：来源标注适用型号与拟投型号 {target_model} 不一致，近似型号不能证明同一配置，禁止当作直接证明。" if status == "model_mismatch" else f"说明：未在适用型号 {target_model} 的任一单一来源中完整命中全部关键词 {it['keywords']}；严禁跨源拼凑或伪造截图，请补充原厂证明材料。")
            mm_reason = (f"局部关键词邻近其他型号（{', '.join(list(dict.fromkeys(page_other_labels))[:5])}），同型号归属不足" if local_mm
                         else f"来源页面型号不匹配（页面出现 {', '.join(list(dict.fromkeys(page_other_labels))[:5])}，未出现 {target_model}）")
            if uninked_downgrade:
                entry["reason"] = "文本层命中但原渲染图框内必要命中区域无可见文字墨迹（bbox_has_ink=false），降级待补充"
            elif optional_missing:
                entry["reason"] = "彩页或应答标明该项为选配，请确认本次报价是否已包含实配，未确认前不作已举证"
            elif page_level_mm:
                entry["reason"] = mm_reason
            elif model_ev_missing:
                entry["reason"] = "命中页缺拟投型号完整正向文本或局部归属证据（仅来源 model_scope 声明），已降级待补充"
            elif response_pending:
                entry["reason"] = "响应已标明待补/缺证/不支持，不得判为已举证"
            elif local_missing:
                entry["reason"] = "命中内容仅为标题/清单/否定或缺证说明，或缺少目标型号同局部参数值，未构成已举证"
            elif status == "model_mismatch":
                entry["reason"] = "来源型号不匹配或证据仅见于不匹配型号来源"
            else:
                entry["reason"] = "未在单一来源同页完整命中全部关键词"
        else:
            entry["reason"] = "来源 value_scope=series_max，仅为系列支持上限而非本次实配承诺" if status == "series_max_only" else "匹配型号且 value_scope=actual 单一来源同页完整命中全部关键词"
            if status == "series_max_only":
                notices.append(f"{iid} 系列上限说明（非本次实配承诺）：来源仅标注系列上限，不作完全满足结论。")
        if response_conflict_reason:
            entry["reason"] = response_conflict_reason
        user_message = ""
        if response_conflict_um:
            user_message = response_conflict_um
            notices.append(f"{iid} 应答与原厂证据不一致：{user_message}")
        elif optional_missing:
            user_message = "彩页标明该项为选配，请确认本次报价是否已包含实配。当前未核实到本次实配证据，暂不判为已满足；建议核对报价配置清单，或补充原厂确认的本次实配证明。"
            notices.append(f"{iid} 选配未核实：{user_message}")
        elif status == "missing":
            if response_pending:
                user_message = "本次应答写明了未提供、不支持或待补等缺证说明，不能作为满足依据；请先落实实配能力并补充原厂证明，再更新应答后重新核对。"
            elif uninked_downgrade:
                user_message = "资料对应位置只有文字层而看不到实际印刷内容，不能作为有效证明；请更换清晰完整的原厂资料页后重新生成。"
            else:
                user_message = "未在拟投型号的同一页资料中核实到全部指标的正向实配内容（可能写明了不支持、未体现或仅有标题），暂不能作为满足依据；请补充对应型号原厂彩页或参数确认函。"
        elif status == "model_mismatch":
            user_message = "找到的资料型号与本次拟投型号不一致，不能用来证明本次配置；请改用拟投型号对应的原厂资料重新核对。"
        elif status == "series_max_only":
            user_message = "资料仅列出该系列的能力上限，未证明本次采购实配达到该值；请确认本次配置清单，并补充本次实配证明。"
        if user_message:
            entry["user_message"] = user_message
        if uninked_downgrade:
            notices.append(f"{iid} 原渲染图目标框内无可见文字墨迹（bbox_has_ink=false），未计入已举证，降级为待补充。")
        for src_info, page_no, shot in shots:
            cap = docx.add_paragraph(f"来源：{src_info['label']}（{src_info['pdf']}）第 {page_no} 页" + ("（系列上限说明（非本次实配承诺））" if status == "series_max_only" else ""))
            cap.paragraph_format.keep_with_next, cap.paragraph_format.space_after = True, Pt(0)
            _add_picture(docx, shot["png"], round(max(30.0, min(162.0, 212.0 * shot["width_px"] / max(shot["height_px"], 1))), 2))
            expected_boxes.append(shot["drawn_boxes"])
            expected_item_ids.append(iid)
        expected_pngs.extend(shot["png"] for _, _, shot in shots)
        required_texts.extend(t for t in (req, conclusion) if t)
        item_details.append(entry)
        if status == "verified":
            verified_list.append(entry)
        elif status == "series_max_only":
            series_list.append(entry)
        elif status == "model_mismatch":
            mm_list.append(entry)
        else:
            missing_list.append(entry)

    buf = io.BytesIO()
    docx.save(buf)
    tmp_out, written = _stage_docx(out_path, buf.getvalue())
    try:
        readback = _readback_tech(tmp_out, [_sha256(b) for b in expected_pngs], pending_expected, required_texts, all(bool(e["bbox_in_bounds"]) for e in item_details), expected_boxes, expected_item_ids)
        if not readback["readback_passed"]:
            failed_ids = readback.get("failed_item_ids") or [str(mm_list[0]["id"] if mm_list else item_details[0]["id"])]
            raise ChecksBlockedError(f"技术指标举证成稿回读核验未通过（item_id={failed_ids[0]}）", details={**readback, "item_id": failed_ids[0], "item_ids": failed_ids})
        os.replace(tmp_out, out_path)
    finally:
        tmp_out.unlink(missing_ok=True)
    counts = {"verified": len(verified_list), "series_max_only": len(series_list), "missing": len(missing_list), "model_mismatch": len(mm_list)}
    legacy_pending_ids = [str(e["id"]) for e in item_details if e["status"] in {"missing", "model_mismatch"}]
    anomalies: list[dict[str, Any]] = []
    for entry in item_details:
        status, iid = str(entry.get("status") or ""), str(entry.get("id") or "")
        if status == "verified":
            continue
        reason = str(entry.get("reason") or "")
        if status == "series_max_only":
            code, evidence = "TECH_PROOF_SERIES_MAX_ONLY", f"{iid} 仅系列上限说明，非本次实配承诺"
        elif status == "model_mismatch":
            code, evidence = "TECH_PROOF_MODEL_MISMATCH", f"{iid} 型号不匹配：{reason}"
        elif "bbox_has_ink=false" in reason or "无可见文字墨迹" in reason:
            code, evidence = "TECH_PROOF_BLANK_EVIDENCE", f"{iid} 原渲染图目标框内无可见墨迹：{reason}"
        else:
            code, evidence = "TECH_PROOF_EVIDENCE_PENDING", f"{iid} 证据待补充：{reason}"
        anomalies.append(anomaly(code, severity="warning", auto_fixable=False, target_id=iid, evidence=evidence,
                                 user_message=str(entry.get("user_message") or "该指标尚未取得充分举证，请补充对应原厂证明后复核。")))
    for source in mismatched:
        anomalies.append(
            anomaly(
                "TECH_PROOF_SOURCE_MODEL_MISMATCH",
                severity="warning",
                auto_fixable=False,
                target_id=str(source.get("pdf") or ""),
                evidence=f"来源 {source.get('label')} 标注型号 {source.get('model_scope') or '未标注'} 与拟投型号不一致",
                user_message="这份资料的适用型号与本次拟投型号不一致，未用于证明本次指标；请提供拟投型号对应的原厂资料。",
            )
        )
    gate = quality_gate_for(anomalies)
    exit_code = 6 if gate == "fail" else (5 if gate == "warn" else 0)
    return {"ok": exit_code == 0, "kind": "draft_tech_proof", "state": "completed", "out": str(out_path), "actual_out_path": str(out_path), "path": str(out_path), **written, "chapter": chapter, "target_model": target_model, "dpi": dpi, "llm_calls": 0, "red_color": _RED_HEX, "total_items": len(items), "verified_items": verified_list, "series_max_items": series_list, "missing_items": missing_list, "model_mismatch_items": mm_list, "verified_ids": [str(e["id"]) for e in verified_list], "series_max_ids": [str(e["id"]) for e in series_list], "missing_ids": legacy_pending_ids, "model_mismatch_ids": [str(e["id"]) for e in mm_list], "status_counts": counts, "quality_gate": gate, "exit_code": exit_code, "anomalies": anomalies, "items": item_details, "mismatched_sources": mismatched, "matched_model_evidence": matched_model_evidence, "notices": notices, "readback_passed": True, "bbox_in_bounds": bool(readback["bbox_in_bounds"]), "readback": readback}
