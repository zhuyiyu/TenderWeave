"""REQ-11 lossless OOXML multi-chapter assembler (lxml + zipfile)."""
from __future__ import annotations

import errno
import hashlib
import io
import logging
import os
import posixpath
import re
import stat as stat_module
import uuid
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import lxml.etree as etree

from core.errors import InvalidInputError
from core.models import ActorContext, Scope
from core.services.workbench.repository import WorkbenchRepository
from core.services.workbench.verify import validate_ooxml_artifact
from core.storage.db import ProjectPaths, open_project_dir_fd
from core.storage.platform import windows_sqlite

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
WP = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
XML_NS = "http://www.w3.org/XML/1998/namespace"

_LOGGER = logging.getLogger(__name__)
_SAFE_ASSEMBLY_FILENAME = re.compile(r"^[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._-]{0,114}\.docx$")


def _validate_assembly_filename(filename: str | None) -> str:
    name = str(filename or "assembled_bid.docx")
    if ".." in name or "/" in name or "\\" in name or "\x00" in name or not _SAFE_ASSEMBLY_FILENAME.fullmatch(name):
        raise InvalidInputError("输出文件名不合法", code="INVALID_INPUT", field="filename")
    return name


_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_VERSION_RE = re.compile(r"^(?P<base>.+?)_v(?P<version>\d+)$")


def _validate_segment(part: str) -> str:
    text = str(part)
    if (not text or text in {".", ".."} or "/" in text or "\\" in text
            or "\x00" in text or any(ord(ch) < 32 for ch in text)
            or not re.fullmatch(r"[A-Za-z0-9\u4e00-\u9fff._-]{1,120}", text)):
        raise InvalidInputError("输出路径段不合法", code="INVALID_INPUT", field="out")
    return text


def _validate_leaf_name(name: str, *, require_docx: bool) -> str:
    text = str(name)
    if (not text or text in {".", ".."} or "/" in text or "\\" in text
            or "\x00" in text or any(ord(ch) < 32 for ch in text)):
        raise InvalidInputError("输出文件名不合法", code="INVALID_INPUT", field="out")
    if require_docx and not _SAFE_ASSEMBLY_FILENAME.fullmatch(text):
        raise InvalidInputError("输出文件名不合法", code="INVALID_INPUT", field="filename")
    return text


def _lexical_assembly_relative(paths: ProjectPaths, out_path: Path | str | None,
                               filename: str | None) -> tuple[list[str], str]:
    if out_path is None:
        return [], _validate_assembly_filename(filename)
    candidate = Path(out_path)
    if ".." in candidate.parts or "\x00" in str(candidate):
        raise InvalidInputError("输出路径不允许路径穿越", code="INVALID_INPUT", field="out")
    assemblies_lex = paths.root / "assemblies"
    if candidate.is_absolute():
        try:
            rel = candidate.relative_to(assemblies_lex)
        except ValueError as exc:
            raise InvalidInputError("输出路径越界", code="INVALID_INPUT", field="out") from exc
    else:
        parts = candidate.parts
        if not parts or parts[0] != "assemblies":
            raise InvalidInputError("输出路径越界", code="INVALID_INPUT", field="out")
        rel = Path(*parts[1:])
    if not rel.parts:
        raise InvalidInputError("输出文件名不合法", code="INVALID_INPUT", field="out")
    leaf = _validate_leaf_name(rel.name, require_docx=True)
    return [_validate_segment(part) for part in rel.parts[:-1]], leaf


def _open_pinned_child_dir(parent_fd: int, part: str, *, chmod_existing: bool = True) -> int:
    created = False
    try:
        child = os.open(part, _DIR_FLAGS, dir_fd=parent_fd)
    except FileNotFoundError:
        try:
            os.mkdir(part, 0o700, dir_fd=parent_fd)
            created = True
        except FileExistsError:
            created = False
        except OSError as exc:
            raise InvalidInputError("输出目录不可创建", code="INVALID_INPUT", field="out") from exc
        try:
            child = os.open(part, _DIR_FLAGS, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                raise InvalidInputError("输出目录不允许符号链接或非常规目录",
                                        code="INVALID_INPUT", field="out") from exc
            raise InvalidInputError("输出目录不可打开", code="INVALID_INPUT", field="out") from exc
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise InvalidInputError("输出目录不允许符号链接或非常规目录",
                                    code="INVALID_INPUT", field="out") from exc
        raise InvalidInputError("输出目录不可打开", code="INVALID_INPUT", field="out") from exc
    if created or chmod_existing:
        try:
            if os.name == "posix":
                os.fchmod(child, 0o700)
        except OSError as exc:
            os.close(child)
            raise InvalidInputError("输出目录权限设置失败", code="INVALID_INPUT", field="out") from exc
    return child


def _open_pinned_assemblies_dir_fd(paths: ProjectPaths, rel_parts: list[str]) -> int:
    current = open_project_dir_fd(paths)
    try:
        for part in ("assemblies", *rel_parts):
            child = _open_pinned_child_dir(current, _validate_segment(part))
            os.close(current)
            current = child
        return current
    except BaseException:
        try:
            os.close(current)
        except OSError:
            pass
        raise


def _open_pinned_absolute_parent_fd(candidate: Path) -> tuple[int, str, Path]:
    if ".." in candidate.parts or "\x00" in str(candidate):
        raise InvalidInputError("输出路径不允许路径穿越", code="INVALID_INPUT", field="out")
    absolute = candidate if candidate.is_absolute() else Path.cwd() / candidate
    leaf = _validate_leaf_name(absolute.name, require_docx=False)
    parent = absolute.parent
    current = os.open("/", _DIR_FLAGS)
    try:
        for part in parent.parts[1:]:
            child = _open_pinned_child_dir(current, _validate_segment(part), chmod_existing=False)
            os.close(current)
            current = child
        return current, leaf, parent
    except BaseException:
        try:
            os.close(current)
        except OSError:
            pass
        raise


def _lstat_leaf(asm_fd: int, name: str) -> os.stat_result | None:
    try:
        info = os.lstat(name, dir_fd=asm_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise InvalidInputError("输出文件路径不允许符号链接",
                                    code="INVALID_INPUT", field="out") from exc
        raise InvalidInputError("输出文件不可访问", code="INVALID_INPUT", field="out") from exc
    if stat_module.S_ISLNK(info.st_mode) or not stat_module.S_ISREG(info.st_mode):
        raise InvalidInputError("输出目标不允许符号链接或非常规文件",
                                code="INVALID_INPUT", field="out")
    return info


def _next_available_name(base_name: str, exists: Callable[[str], bool]) -> str:
    if not exists(base_name):
        return base_name
    stem = Path(base_name).stem
    suffix = Path(base_name).suffix
    match = _VERSION_RE.match(stem)
    base_stem = match.group("base") if match else stem
    parsed_version = int(match.group("version")) if match else 0
    next_version = (parsed_version if parsed_version > 0 else 1) + 1
    while True:
        candidate = f"{base_stem}_v{next_version}{suffix}"
        if not exists(candidate):
            return candidate
        next_version += 1


def _select_final_name(asm_fd: int, base_name: str, *, overwrite: bool) -> str:
    if _lstat_leaf(asm_fd, base_name) is None:
        return base_name
    if overwrite:
        return base_name
    return _next_available_name(base_name, lambda name: _lstat_leaf(asm_fd, name) is not None)


def _q(ns: str, tag: str) -> str:
    return f"{{{ns}}}{tag}"


def _parse_xml(data: bytes) -> etree._Element:
    parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=False)
    return etree.fromstring(data, parser=parser)


def _serialize_xml(root: etree._Element) -> bytes:
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)


def _read_package(path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(path) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def _content_types_map(files: dict[str, bytes]) -> tuple[etree._Element, list[etree._Element]]:
    raw = files.get("[Content_Types].xml")
    if raw is None:
        root = etree.Element(_q(CT_NS, "Types"), nsmap={None: CT_NS})
    else:
        root = _parse_xml(raw)
    return root, list(root)


def _ct_ensure_default(ct_root: etree._Element, ext: str, content_type: str) -> None:
    ext = ext.lstrip(".").lower()
    for element in ct_root.findall(_q(CT_NS, "Default")):
        if str(element.get("Extension") or "").lower() == ext:
            return
    etree.SubElement(ct_root, _q(CT_NS, "Default"),
                     Extension=ext, ContentType=content_type)


def _ct_ensure_override(ct_root: etree._Element, part: str, content_type: str) -> None:
    part_name = "/" + part.lstrip("/")
    for element in ct_root.findall(_q(CT_NS, "Override")):
        if str(element.get("PartName") or "") == part_name:
            return
    etree.SubElement(ct_root, _q(CT_NS, "Override"),
                     PartName=part_name, ContentType=content_type)


_MEDIA_TYPES = {
    "png": "image/png", "jpeg": "image/jpeg", "jpg": "image/jpeg", "gif": "image/gif",
    "bmp": "image/bmp", "tif": "image/tiff", "tiff": "image/tiff",
    "emf": "image/x-emf", "wmf": "image/x-wmf", "svg": "image/svg+xml", "webp": "image/webp",
}
_PART_TYPES = {
    "header": "application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml",
    "footer": "application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml",
    "numbering": "application/vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml",
}


def _source_override_type(files: dict[str, bytes], member: str) -> str | None:
    raw = files.get("[Content_Types].xml")
    if not raw:
        return None
    try:
        root = _parse_xml(raw)
    except Exception:
        return None
    target = "/" + member.lstrip("/")
    for element in root.findall(_q(CT_NS, "Override")):
        if str(element.get("PartName") or "") == target:
            return str(element.get("ContentType") or "")
    return None


def _ensure_rel_root(files: dict[str, bytes]) -> etree._Element:
    raw = files.get("word/_rels/document.xml.rels")
    if raw:
        try:
            return _parse_xml(raw)
        except Exception as exc:
            _LOGGER.warning("docx_assembler_invalid_rels %s", type(exc).__name__)
    return etree.Element(_q(REL_NS, "Relationships"), nsmap={None: REL_NS})


def _next_rid(rel_root: etree._Element) -> int:
    max_id = 0
    for rel in rel_root.findall(_q(REL_NS, "Relationship")):
        match = re.fullmatch(r"rId(\d+)", str(rel.get("Id") or ""))
        if match:
            max_id = max(max_id, int(match.group(1)))
    return max_id + 1


def _normalize_heading_styles(root: etree._Element) -> None:
    for element in root.iter(_q(W, "pStyle")):
        value = str(element.get(_q(W, "val")) or "")
        match = re.match(r"^(?:heading|标题)\s*([1-9])$", value.strip(), re.I)
        if match and match.group(1) in {"1", "2", "3", "4"}:
            element.set(_q(W, "val"), f"Heading{match.group(1)}")


def _scale_drawings(root: etree._Element, sect_pr: etree._Element | None) -> None:
    width_twips = 0
    height_twips = 0
    if sect_pr is not None:
        pg = sect_pr.find(_q(W, "pgSz"))
        mar = sect_pr.find(_q(W, "pgMar"))
        if pg is not None:
            width_twips = int(pg.get(_q(W, "w")) or 0)
            height_twips = int(pg.get(_q(W, "h")) or 0)
        if mar is not None:
            width_twips -= int(mar.get(_q(W, "left")) or 0) + int(mar.get(_q(W, "right")) or 0)
            height_twips -= int(mar.get(_q(W, "top")) or 0) + int(mar.get(_q(W, "bottom")) or 0)
    if width_twips <= 0:
        width_twips = 11906 - 1440 - 1440
    if height_twips <= 0:
        height_twips = 16838 - 1440 - 1440
    max_cx = int(width_twips * 635 * 0.98)
    max_cy = int(height_twips * 635 * 0.98)
    for extent in root.iter(_q(WP, "extent")):
        try:
            cx = int(extent.get("cx") or 0)
            cy = int(extent.get("cy") or 0)
        except ValueError:
            continue
        if cx <= 0 or cy <= 0:
            continue
        scale = min(1.0, max_cx / cx, max_cy / cy)
        if scale < 1.0:
            new_cx, new_cy = max(1, int(round(cx * scale))), max(1, int(round(cy * scale)))
            extent.set("cx", str(new_cx))
            extent.set("cy", str(new_cy))
            parent = extent.getparent()
            if parent is not None:
                for ext in parent.iter(_q(A, "ext")):
                    if ext.get("cx") is not None and ext.get("cy") is not None:
                        ext.set("cx", str(new_cx))
                        ext.set("cy", str(new_cy))


def _field_paragraph(instruction: str, placeholder: str = "") -> etree._Element:
    p = etree.Element(_q(W, "p"))
    r1 = etree.SubElement(p, _q(W, "r"))
    fc1 = etree.SubElement(r1, _q(W, "fldChar"))
    fc1.set(_q(W, "fldCharType"), "begin")
    r2 = etree.SubElement(p, _q(W, "r"))
    instr = etree.SubElement(r2, _q(W, "instrText"))
    instr.set(_q(XML_NS, "space"), "preserve")
    instr.text = f" {instruction} "
    r3 = etree.SubElement(p, _q(W, "r"))
    fc2 = etree.SubElement(r3, _q(W, "fldChar"))
    fc2.set(_q(W, "fldCharType"), "separate")
    if placeholder:
        r4 = etree.SubElement(p, _q(W, "r"))
        t = etree.SubElement(r4, _q(W, "t"))
        t.text = placeholder
    r5 = etree.SubElement(p, _q(W, "r"))
    fc3 = etree.SubElement(r5, _q(W, "fldChar"))
    fc3.set(_q(W, "fldCharType"), "end")
    return p


def _footer_xml() -> bytes:
    root = etree.Element(_q(W, "ftr"), nsmap={"w": W, "r": R})
    p = etree.SubElement(root, _q(W, "p"))
    r1 = etree.SubElement(p, _q(W, "r"))
    etree.SubElement(r1, _q(W, "t")).text = "第 "
    _append_field_runs(p, "PAGE", "1")
    r2 = etree.SubElement(p, _q(W, "r"))
    etree.SubElement(r2, _q(W, "t")).text = " 页 / 共 "
    _append_field_runs(p, "NUMPAGES", "1")
    r3 = etree.SubElement(p, _q(W, "r"))
    etree.SubElement(r3, _q(W, "t")).text = " 页"
    return _serialize_xml(root)


_SECT_ORDER = (
    "headerReference", "footerReference", "footnotePr", "endnotePr", "type", "pgSz", "pgMar",
    "paperSrc", "pgBorders", "lnNumType", "pgNumType", "cols", "formProt", "vAlign",
    "noEndnote", "titlePg", "textDirection", "bidi", "rtlGutter", "docGrid",
    "printerSettings", "sectPrChange",
)


def _sect_rank(element: etree._Element) -> int:
    local = etree.QName(element).localname if isinstance(element.tag, str) else ""
    try:
        return _SECT_ORDER.index(local)
    except ValueError:
        return len(_SECT_ORDER)


def _normalize_sect_pr(sect_pr: etree._Element) -> None:
    children = list(sect_pr)
    children.sort(key=_sect_rank)
    for child in list(sect_pr):
        sect_pr.remove(child)
    for child in children:
        sect_pr.append(child)


def _append_field_runs(paragraph: etree._Element, instruction: str, placeholder: str = "") -> None:
    r1 = etree.SubElement(paragraph, _q(W, "r"))
    fc1 = etree.SubElement(r1, _q(W, "fldChar"))
    fc1.set(_q(W, "fldCharType"), "begin")
    r2 = etree.SubElement(paragraph, _q(W, "r"))
    instr = etree.SubElement(r2, _q(W, "instrText"))
    instr.set(_q(XML_NS, "space"), "preserve")
    instr.text = f" {instruction} "
    r3 = etree.SubElement(paragraph, _q(W, "r"))
    fc2 = etree.SubElement(r3, _q(W, "fldChar"))
    fc2.set(_q(W, "fldCharType"), "separate")
    if placeholder:
        r4 = etree.SubElement(paragraph, _q(W, "r"))
        t = etree.SubElement(r4, _q(W, "t"))
        t.text = placeholder
    r5 = etree.SubElement(paragraph, _q(W, "r"))
    fc3 = etree.SubElement(r5, _q(W, "fldChar"))
    fc3.set(_q(W, "fldCharType"), "end")


def _set_next_page(sect_pr: etree._Element) -> None:
    type_el = sect_pr.find(_q(W, "type"))
    if type_el is None:
        type_el = etree.Element(_q(W, "type"))
        sect_pr.append(type_el)
    type_el.set(_q(W, "val"), "nextPage")
    _normalize_sect_pr(sect_pr)


def _section_break_paragraph(sect_pr: etree._Element) -> etree._Element:
    p = etree.Element(_q(W, "p"))
    ppr = etree.SubElement(p, _q(W, "pPr"))
    ppr.append(sect_pr)
    return p


def _insert_footer_ref(sect_pr: etree._Element, rid: str) -> None:
    for existing in list(sect_pr.findall(_q(W, "footerReference"))):
        if str(existing.get(_q(W, "type")) or "") == "default":
            sect_pr.remove(existing)
    ref = etree.Element(_q(W, "footerReference"))
    ref.set(_q(W, "type"), "default")
    ref.set(_q(R, "id"), rid)
    sect_pr.insert(0, ref)
    _normalize_sect_pr(sect_pr)


class DocxAssemblerService:
    def __init__(self, core: Any, *, repo: WorkbenchRepository | None = None) -> None:
        self.core = core
        self.repo = repo or WorkbenchRepository(core.projects_root, getattr(core, "storage_backend", None))

    def assemble(self, scope: Scope, actor: ActorContext, *, module_ids: list[str] | None = None,
                 out_path: Path | str | None = None, filename: str | None = None,
                 include_toc: bool = True, visual_qa: bool = False, overwrite: bool = False,
                 allow_arbitrary_out_path: bool = False) -> dict[str, Any]:
        with self.repo.open_readonly(scope, actor) as (_paths, conn, _repo):
            if module_ids:
                ordered_ids = list(module_ids)
            else:
                ordered_ids = [str(row["module_id"]) for row in conn.execute(
                    "SELECT module_id FROM document_modules WHERE project_id=? AND lot_id=? "
                    "AND outline_removed_at IS NULL ORDER BY ordinal,module_id",
                    (scope.project_id, scope.lot_id)).fetchall()]
            slots = {}
            for mid in ordered_ids:
                row = conn.execute(
                    "SELECT * FROM chapter_docx_slots WHERE project_id=? AND lot_id=? AND module_id=?",
                    (scope.project_id, scope.lot_id, mid)).fetchone()
                if row is None:
                    raise InvalidInputError("章节 Word 槽位缺失，无法组装", code="CHAPTER_SLOT_MISSING",
                                            field="module_ids", details={"module_id": mid})
                slots[mid] = dict(row)
        if not ordered_ids:
            raise InvalidInputError("没有可组装的章节槽位", code="CHAPTER_SLOT_MISSING",
                                    field="module_ids")
        chapters: list[dict[str, Any]] = []
        source_hashes: dict[str, str] = {}
        for mid in ordered_ids:
            slot = slots[mid]
            path = Path(str(slot["file_path"]))
            if not path.is_file() or path.is_symlink():
                raise InvalidInputError("章节 Word 文件缺失或路径不安全", code="CHAPTER_SLOT_MISSING",
                                        field="module_ids", details={"module_id": mid})
            raw = path.read_bytes()
            sha = hashlib.sha256(raw).hexdigest()
            if sha != str(slot["file_sha256"]):
                raise InvalidInputError("章节 Word 文件 SHA-256 与槽位记录失配", code="CHAPTER_SLOT_MISSING",
                                        field="module_ids", details={"module_id": mid})
            source_hashes[mid] = sha
            files = _read_package(path)
            chapters.append({"module_id": mid, "path": path, "files": files, "sha": sha})
        output_files = dict(chapters[0]["files"])
        base_doc_root = _parse_xml(output_files["word/document.xml"])
        base_body = base_doc_root.find(_q(W, "body"))
        if base_body is None:
            base_body = etree.SubElement(base_doc_root, _q(W, "body"))
        for child in list(base_body):
            base_body.remove(child)
        output_doc_root = base_doc_root
        new_body = etree.SubElement(output_doc_root, _q(W, "body"))
        output_doc_root.remove(base_body)
        output_rels = _ensure_rel_root(output_files)
        next_rid = _next_rid(output_rels)
        output_ct = _parse_xml(output_files.get("[Content_Types].xml", b"")) if output_files.get("[Content_Types].xml") else etree.Element(_q(CT_NS, "Types"), nsmap={None: CT_NS})
        for ext, ctype in _MEDIA_TYPES.items():
            _ct_ensure_default(output_ct, ext, ctype)
        # Prefix first-chapter media as ch001_* so every merged chapter is globally namespaced.
        for rel in list(output_rels.findall(_q(REL_NS, "Relationship"))):
            target = str(rel.get("Target") or "")
            if str(rel.get("TargetMode") or "") == "External" or not target:
                continue
            member = (target.lstrip("/") if target.startswith("/")
                      else posixpath.normpath(posixpath.join("word", target)))
            if member.startswith("word/media/") and member in output_files:
                basename = posixpath.basename(member)
                new_member = f"word/media/ch001_{basename}"
                if new_member not in output_files:
                    output_files[new_member] = output_files.pop(member)
                ext = posixpath.splitext(basename)[1].lstrip(".").lower()
                if ext:
                    _ct_ensure_default(output_ct, ext, _MEDIA_TYPES.get(ext, "application/octet-stream"))
                rel.set("Target", new_member[len("word/"):])
        # numbering baseline from first chapter (or empty)
        if "word/numbering.xml" in output_files:
            output_numbering = _parse_xml(output_files["word/numbering.xml"])
            max_num = max([int(el.get(_q(W, "numId")) or 0) for el in output_numbering.findall(_q(W, "num"))] or [0])
            max_abs = max([int(el.get(_q(W, "abstractNumId")) or 0)
                           for el in output_numbering.findall(_q(W, "abstractNum"))] or [0])
            next_num, next_abs = max_num + 1, max_abs + 1
        else:
            output_numbering = etree.Element(_q(W, "numbering"), nsmap={"w": W})
            next_num = next_abs = 1
        output_numbering_dirty = False
        # footer PAGE part
        footer_member = "word/footer_pages.xml"
        footer_rid = f"rId{next_rid}"
        next_rid += 1
        footer_rel = etree.SubElement(output_rels, _q(REL_NS, "Relationship"))
        footer_rel.set("Id", footer_rid)
        footer_rel.set("Type", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/footer")
        footer_rel.set("Target", "footer_pages.xml")
        output_files[footer_member] = _footer_xml()
        _ct_ensure_override(output_ct, "/word/footer_pages.xml", _PART_TYPES["footer"])
        next_bookmark = 100000
        for idx, chapter in enumerate(chapters):
            files = chapter["files"]
            doc_root = _parse_xml(files["word/document.xml"])
            body = doc_root.find(_q(W, "body"))
            if body is None:
                body = etree.SubElement(doc_root, _q(W, "body"))
            children = list(body)
            trailing_sect = None
            if children and children[-1].tag == _q(W, "sectPr"):
                trailing_sect = children.pop()
            if trailing_sect is None:
                trailing_sect = etree.Element(_q(W, "sectPr"))
            # Relations remap for chapters after the first (base keeps its own rIds).
            if idx > 0:
                rel_root = None
                rels_name = "word/_rels/document.xml.rels"
                if rels_name in files:
                    try:
                        rel_root = _parse_xml(files[rels_name])
                    except Exception:
                        rel_root = None
                rel_map: dict[str, str] = {}
                if rel_root is not None:
                    for rel in list(rel_root.findall(_q(REL_NS, "Relationship"))):
                        old_id = str(rel.get("Id") or "")
                        new_id = f"rId{next_rid}"
                        next_rid += 1
                        rel_map[old_id] = new_id
                        target = str(rel.get("Target") or "")
                        mode = str(rel.get("TargetMode") or "")
                        rtype = str(rel.get("Type") or "")
                        new_target = target
                        new_mode = mode or None
                        if mode != "External" and target:
                            if target.startswith("/"):
                                member = target.lstrip("/")
                            else:
                                member = posixpath.normpath(posixpath.join("word", target))
                            if member not in files:
                                continue
                            if member.startswith("word/media/"):
                                basename = posixpath.basename(member)
                                new_member = f"word/media/ch{idx + 1:03d}_{basename}"
                                if new_member not in output_files:
                                    output_files[new_member] = files[member]
                                    ext = posixpath.splitext(basename)[1].lstrip(".").lower()
                                    if ext:
                                        _ct_ensure_default(output_ct, ext,
                                                           _source_override_type(files, member)
                                                           or _MEDIA_TYPES.get(ext, "application/octet-stream"))
                                new_target = new_member[len("word/"):]
                            elif re.match(r"word/(?:header|footer)\w*\.xml$", member):
                                parts = posixpath.basename(member).split(".")
                                stem, ext = parts[0], parts[-1]
                                new_member = f"word/{stem}_ch{idx + 1:03d}.{ext}"
                                output_files[new_member] = files[member]
                                ctype = (_source_override_type(files, member)
                                         or _PART_TYPES.get(stem.rstrip("0123456789"), _PART_TYPES["header"]))
                                _ct_ensure_override(output_ct, "/" + new_member, ctype)
                                new_target = new_member[len("word/"):]
                            elif member in {"word/numbering.xml", "word/styles.xml", "word/stylesWithEffects.xml",
                                            "word/theme/theme1.xml", "word/settings.xml",
                                            "word/fontTable.xml", "word/webSettings.xml"} or member.startswith("word/theme/"):
                                continue
                            else:
                                basename = posixpath.basename(member)
                                new_member = f"word/ch{idx + 1:03d}_{basename}"
                                output_files[new_member] = files[member]
                                ctype = _source_override_type(files, member)
                                if ctype:
                                    _ct_ensure_override(output_ct, "/" + new_member, ctype)
                                new_target = new_member[len("word/"):]
                        new_rel = etree.SubElement(output_rels, _q(REL_NS, "Relationship"))
                        new_rel.set("Id", new_id)
                        new_rel.set("Type", rtype)
                        new_rel.set("Target", new_target)
                        if new_mode:
                            new_rel.set("TargetMode", new_mode)
                # Remap all r:* attributes in chapter XML.
                for element in doc_root.iter():
                    for attr_name, attr_value in list(element.attrib.items()):
                        if attr_name.startswith(f"{{{R}}}") and attr_value in rel_map:
                            element.set(attr_name, rel_map[attr_value])
                # numbering merge
                if "word/numbering.xml" in files:
                    try:
                        src_numbering = _parse_xml(files["word/numbering.xml"])
                        abs_map: dict[str, str] = {}
                        num_map: dict[str, str] = {}
                        new_abs_elements: list[etree._Element] = []
                        new_num_elements: list[etree._Element] = []
                        for abs_el in list(src_numbering.findall(_q(W, "abstractNum"))):
                            old = str(abs_el.get(_q(W, "abstractNumId")) or "0")
                            new_val = str(next_abs)
                            next_abs += 1
                            abs_map[old] = new_val
                            copy_el = etree.fromstring(etree.tostring(abs_el))
                            copy_el.set(_q(W, "abstractNumId"), new_val)
                            nsid = copy_el.find(_q(W, "nsid"))
                            if nsid is not None:
                                nsid.set(_q(W, "val"), f"{0x10000000 + next_abs:08X}")
                            new_abs_elements.append(copy_el)
                        for num_el in list(src_numbering.findall(_q(W, "num"))):
                            old = str(num_el.get(_q(W, "numId")) or "0")
                            new_val = str(next_num)
                            next_num += 1
                            num_map[old] = new_val
                            copy_el = etree.fromstring(etree.tostring(num_el))
                            copy_el.set(_q(W, "numId"), new_val)
                            abs_id = copy_el.find(_q(W, "abstractNumId"))
                            if abs_id is not None:
                                old_abs = str(abs_id.get(_q(W, "val")) or "")
                                if old_abs in abs_map:
                                    abs_id.set(_q(W, "val"), abs_map[old_abs])
                            new_num_elements.append(copy_el)
                        first_num = output_numbering.find(_q(W, "num"))
                        insert_at = list(output_numbering).index(first_num) if first_num is not None else len(output_numbering)
                        for offset, element in enumerate(new_abs_elements):
                            output_numbering.insert(insert_at + offset, element)
                        for element in new_num_elements:
                            output_numbering.append(element)
                        for element in doc_root.iter():
                            for tag_name, mapping in (("numId", num_map), ("abstractNumId", abs_map)):
                                if element.tag == _q(W, tag_name):
                                    val = str(element.get(_q(W, "val")) or "")
                                    if val in mapping:
                                        element.set(_q(W, "val"), mapping[val])
                        output_numbering_dirty = True
                    except Exception as exc:
                        _LOGGER.warning("docx_assembler_numbering_merge_failed %s", type(exc).__name__)
                # bookmark IDs unique across chapters
                local_bookmarks: dict[str, str] = {}
                for tag in ("bookmarkStart", "bookmarkEnd"):
                    for element in doc_root.iter(_q(W, tag)):
                        old_id = str(element.get(_q(W, "id")) or "")
                        if not old_id:
                            continue
                        if old_id not in local_bookmarks:
                            next_bookmark += 1
                            local_bookmarks[old_id] = str(next_bookmark)
                        element.set(_q(W, "id"), local_bookmarks[old_id])
            _normalize_heading_styles(doc_root)
            _scale_drawings(doc_root, trailing_sect)
            _insert_footer_ref(trailing_sect, footer_rid)
            for child in children:
                new_body.append(child)
            if idx < len(chapters) - 1:
                sect_copy = etree.fromstring(etree.tostring(trailing_sect))
                _set_next_page(sect_copy)
                new_body.append(_section_break_paragraph(sect_copy))
                if idx == 0 and include_toc:
                    toc_p = _field_paragraph('TOC \\o "1-3" \\h \\z \\u', "目录")
                    new_body.append(toc_p)
                    toc_sect = etree.fromstring(etree.tostring(trailing_sect))
                    _set_next_page(toc_sect)
                    new_body.append(_section_break_paragraph(toc_sect))
            else:
                new_body.append(trailing_sect)
        output_files["word/document.xml"] = _serialize_xml(output_doc_root)
        output_files["word/_rels/document.xml.rels"] = _serialize_xml(output_rels)
        if output_numbering_dirty or "word/numbering.xml" in output_files:
            output_files["word/numbering.xml"] = _serialize_xml(output_numbering)
            _ct_ensure_override(output_ct, "/word/numbering.xml", _PART_TYPES["numbering"])
        # settings updateFields
        if "word/settings.xml" in output_files:
            settings_root = _parse_xml(output_files["word/settings.xml"])
        else:
            settings_root = etree.Element(_q(W, "settings"), nsmap={"w": W})
        if include_toc:
            upd = settings_root.find(_q(W, "updateFields"))
            if upd is None:
                upd = etree.Element(_q(W, "updateFields"))
                inserted = False
                for index, child in enumerate(list(settings_root)):
                    if isinstance(child.tag, str) and etree.QName(child).localname in {
                            "compat", "docVars", "rsids", "mathPr", "themeFontLang", "clrSchemeMapping",
                            "shapeDefaults", "decimalSymbol", "listSeparator"}:
                        settings_root.insert(index, upd)
                        inserted = True
                        break
                if not inserted:
                    settings_root.append(upd)
            upd.set(_q(W, "val"), "true")
        output_files["word/settings.xml"] = _serialize_xml(settings_root)
        output_files["[Content_Types].xml"] = _serialize_xml(output_ct)

        paths = ProjectPaths.for_project(self.core.projects_root, scope.project_id)
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for name in sorted(output_files):
                archive.writestr(name, output_files[name])
        rendered = buffer.getvalue()
        sha = hashlib.sha256(rendered).hexdigest()
        for mid, before_sha in source_hashes.items():
            after_sha = hashlib.sha256(Path(str(slots[mid]["file_path"])).read_bytes()).hexdigest()
            if after_sha != before_sha:
                raise InvalidInputError("组装过程改动了源分章文件", code="ASSEMBLY_LAYOUT_DRIFT",
                                        field="module_ids", details={"module_id": mid})
        engine = "builtin_ooxml"
        if windows_sqlite.is_windows():
            if allow_arbitrary_out_path and out_path is not None:
                candidate = Path(out_path)
                if ".." in candidate.parts or "\x00" in str(candidate):
                    raise InvalidInputError("输出路径不允许路径穿越", code="INVALID_INPUT", field="out")
                absolute = candidate if candidate.is_absolute() else Path.cwd() / candidate
                parent_dir = absolute.parent
                base_name = _validate_leaf_name(absolute.name, require_docx=False)
            else:
                rel_parts, base_name = _lexical_assembly_relative(paths, out_path, filename)
                parent_dir = paths.root / "assemblies" / Path(*rel_parts)
            windows_sqlite.ensure_private_directory(parent_dir, label="装配输出目录")
            base_exists = windows_sqlite.probe_regular_leaf(parent_dir / base_name, label="输出文件")
            if overwrite or not base_exists:
                final_name = base_name
            else:
                final_name = _next_available_name(
                    base_name, lambda name: windows_sqlite.probe_regular_leaf(parent_dir / name, label="输出文件")
                )
            target_path = parent_dir / final_name

            def _validate_temp(temp_path: Path) -> None:
                nonlocal engine
                ok, errors, engine = validate_ooxml_artifact(temp_path, allow_proc_fd=False)
                if not ok:
                    raise InvalidInputError(
                        "组装总标书未通过 OOXML 校验",
                        code="OFFICE_SCHEMA_ERROR",
                        field="out",
                        details={"errors": errors[:20]},
                    )

            def _before_commit() -> None:
                for mid, before_sha in source_hashes.items():
                    after_sha = hashlib.sha256(Path(str(slots[mid]["file_path"])).read_bytes()).hexdigest()
                    if after_sha != before_sha:
                        raise InvalidInputError(
                            "组装过程改动了源分章文件",
                            code="ASSEMBLY_LAYOUT_DRIFT",
                            field="module_ids",
                            details={"module_id": mid},
                        )
                with self.repo.transaction(scope, actor) as (_paths2, conn, _repo):
                    try:
                        self.core.workbench.events.emit(
                            conn,
                            scope,
                            actor,
                            event_type="draft.updated",
                            module="draft",
                            target_ids=ordered_ids,
                            summary={"assembled_chapters": len(ordered_ids), "artifact_sha256": sha[:16]},
                        )
                    except Exception:
                        _LOGGER.error("docx_assembler event emit failed", exc_info=True)
                        raise
                    conn.execute(
                        "INSERT INTO artifact_export_versions(project_id,lot_id,export_kind,scope_key,"
                        "last_version,last_path,updated_at) VALUES(?,?,?,?,?,?,datetime('now')) "
                        "ON CONFLICT(project_id,lot_id,export_kind,scope_key) DO UPDATE SET "
                        "last_path=excluded.last_path,updated_at=excluded.updated_at",
                        (
                            scope.project_id,
                            scope.lot_id,
                            "draft_assemble",
                            f"{scope.project_id}:{scope.lot_id}:{','.join(ordered_ids)[:120]}",
                            1,
                            str(target_path),
                        ),
                    )

            windows_sqlite.write_private_file_atomic(
                target_path,
                rendered,
                overwrite=overwrite,
                label="装配输出文件",
                validate=_validate_temp,
                before_commit=_before_commit,
            )
            return {
                "ok": True,
                "out_path": str(target_path),
                "actual_out_path": str(target_path),
                "file_sha256": sha,
                "module_ids": ordered_ids,
                "chapter_count": len(ordered_ids),
                "include_toc": bool(include_toc),
                "validated_ok": True,
                "validator_engine": engine,
                "visual_qa": {"enabled": bool(visual_qa), "checked_pages": 0},
                "source_sha256": source_hashes,
            }
        asm_fd: int | None = None
        temp_name: str | None = None
        committed = False
        target_path: Path | None = None
        try:
            if allow_arbitrary_out_path and out_path is not None:
                asm_fd, base_name, parent_display = _open_pinned_absolute_parent_fd(Path(out_path))
                final_name = _select_final_name(asm_fd, base_name, overwrite=overwrite)
                target_path = parent_display / final_name
            else:
                rel_parts, base_name = _lexical_assembly_relative(paths, out_path, filename)
                asm_fd = _open_pinned_assemblies_dir_fd(paths, rel_parts)
                final_name = _select_final_name(asm_fd, base_name, overwrite=overwrite)
                target_path = paths.root / "assemblies" / Path(*rel_parts) / final_name
            temp_name = f".asm-{uuid.uuid4().hex}.docx"
            write_fd = os.open(
                temp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600, dir_fd=asm_fd)
            try:
                if os.name == "posix":
                    os.fchmod(write_fd, 0o600)
                with os.fdopen(write_fd, "wb") as stream:
                    write_fd = -1
                    stream.write(rendered)
                    stream.flush()
                    os.fsync(stream.fileno())
            finally:
                if write_fd >= 0:
                    os.close(write_fd)
            read_fd = os.open(temp_name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=asm_fd)
            try:
                if Path("/proc/self/fd").is_dir():
                    validator_path = Path(f"/proc/self/fd/{read_fd}")
                elif Path("/dev/fd").is_dir():
                    validator_path = Path(f"/dev/fd/{read_fd}")
                else:
                    raise InvalidInputError("当前平台无法安全校验临时输出文件",
                                            code="INVALID_INPUT", field="out")
                ok, errors, engine = validate_ooxml_artifact(validator_path, allow_proc_fd=True)
            finally:
                os.close(read_fd)
            if not ok:
                raise InvalidInputError("组装总标书未通过 OOXML 校验", code="OFFICE_SCHEMA_ERROR",
                                        field="out", details={"errors": errors[:20]})
            for mid, before_sha in source_hashes.items():
                after_sha = hashlib.sha256(Path(str(slots[mid]["file_path"])).read_bytes()).hexdigest()
                if after_sha != before_sha:
                    raise InvalidInputError("组装过程改动了源分章文件", code="ASSEMBLY_LAYOUT_DRIFT",
                                            field="module_ids", details={"module_id": mid})
            with self.repo.transaction(scope, actor) as (_paths2, conn, _repo):
                try:
                    self.core.workbench.events.emit(
                        conn, scope, actor, event_type="draft.updated", module="draft",
                        target_ids=ordered_ids, summary={"assembled_chapters": len(ordered_ids),
                                                         "artifact_sha256": sha[:16]})
                except Exception:
                    _LOGGER.error("docx_assembler event emit failed", exc_info=True)
                    raise
                conn.execute(
                    "INSERT INTO artifact_export_versions(project_id,lot_id,export_kind,scope_key,"
                    "last_version,last_path,updated_at) VALUES(?,?,?,?,?,?,datetime('now')) "
                    "ON CONFLICT(project_id,lot_id,export_kind,scope_key) DO UPDATE SET "
                    "last_path=excluded.last_path,updated_at=excluded.updated_at",
                    (scope.project_id, scope.lot_id, "draft_assemble",
                     f"{scope.project_id}:{scope.lot_id}:{','.join(ordered_ids)[:120]}", 1,
                     str(target_path)))
            os.replace(temp_name, final_name, src_dir_fd=asm_fd, dst_dir_fd=asm_fd)
            try:
                os.fsync(asm_fd)
            except OSError:
                pass
            committed = True
        finally:
            if not committed and temp_name is not None and asm_fd is not None:
                try:
                    os.unlink(temp_name, dir_fd=asm_fd)
                except OSError:
                    pass
            if asm_fd is not None:
                try:
                    os.close(asm_fd)
                except OSError:
                    pass
        return {
            "ok": True, "out_path": str(target_path), "actual_out_path": str(target_path),
            "file_sha256": sha, "module_ids": ordered_ids, "chapter_count": len(ordered_ids),
            "include_toc": bool(include_toc), "validated_ok": True,
            "validator_engine": engine, "visual_qa": {"enabled": bool(visual_qa), "checked_pages": 0},
            "source_sha256": source_hashes,
        }
