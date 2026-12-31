"""Shared OOXML integrity, sanitization and clean-output assertions.

This is the single security base used by project Word templates, chapter
imports and review-copy sanitization.  ZIP integrity is bounded first; XML is
then parsed structurally with lxml (never with regex substitutions).
"""
from __future__ import annotations

import io
import posixpath
import re
import zipfile
from typing import Any, Literal
from urllib.parse import urlsplit

import lxml.etree as etree

from core.errors import InvalidInputError

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_R = "http://schemas.openxmlformats.org/package/2006/relationships"
_CT = "http://schemas.openxmlformats.org/package/2006/content-types"
_CP = "http://schemas.openxmlformats.org/package/2006/metadata/core-properties"
_DC = "http://purl.org/dc/elements/1.1/"
_EP = "http://schemas.openxmlformats.org/officeDocument/2006/extended-properties"
_SIG = "http://schemas.openxmlformats.org/package/2006/relationships/digital-signature"
_REL_NS = {"r": _R}
_W_NS = {"w": _W}
_LOCAL_PATH = re.compile(
    r"(?:[A-Za-z]:[\\/]|/home/|/Users/|\\\\|xwechat_files|RWTemp)", re.I
)
_OFFICE_NS = "urn:schemas-microsoft-com:office:office"
_VML_NS = "urn:schemas-microsoft-com:vml"
_DANGEROUS_FIELD = re.compile(
    r"(?:DDEAUTO|\bDDE\b|INCLUDEPICTURE|INCLUDETEXT|\bIMPORT\b|\bLINK\b|\bRD\b|DATABASE|AUTOTEXT)",
    re.I,
)
_EXTERNAL_FIELD_TARGET = re.compile(
    r"(?:\\\\[^\s\"'<>]+|\\[A-Za-z0-9._-]+\\[^\s\"'<>]+|//[^\s\"'<>]+|"
    r"(?:https?|file|ftp|smb):/+)",
    re.I,
)
_FORBIDDEN_MEMBER = (
    "word/vbaproject", "word/embeddings/", "word/activex/", "word/oleobject",
    "xl/macrosheets/", "xl/embeddings/", "xl/activex/", "_xmlsignatures/",
)
_DANGEROUS_REL_TYPES = ("afchunk", "subdocument", "frame")
_WML_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml."
_REMOVED_PARTS = {
    "word/comments.xml", "word/commentsExtended.xml", "word/commentsIds.xml",
    "word/commentsExtensible.xml", "word/people.xml", "docProps/custom.xml",
}


def _reject(message: str, code: str = "DOCX_SANITIZE_UNSUPPORTED") -> None:
    raise InvalidInputError(message, code=code, field="file")


def _is_active_member(name: str) -> bool:
    lower = name.casefold()
    return (
        lower.startswith(("word/vbaproject", "word/vbadata", "word/activex/", "word/embeddings/",
                          "word/oleobject", "xl/macrosheets/", "xl/embeddings/", "xl/activex/"))
        or lower.endswith(("vbaproject.bin", "vbadata.xml"))
    )


def open_safe_docx(data: bytes, *, max_expanded_bytes: int = 128 * 1024 * 1024,
                   max_compression_ratio: int = 200,
                   allow_active_members: bool = False) -> zipfile.ZipFile:
    """Bound and validate a DOCX package before any member is parsed.

    Returns an open ``ZipFile``; callers close it in a ``with`` block.
    """
    from core.services.parser import SourceParser
    from core.security.ooxml_zip import ZipBudgetExceeded, verify_members

    if not isinstance(data, (bytes, bytearray)) or not data.startswith(b"PK"):
        _reject("Word 文件不是有效的 DOCX 包", "WORD_FEATURE_UNSUPPORTED")
    try:
        archive = zipfile.ZipFile(io.BytesIO(bytes(data)))
        infos = archive.infolist()
        for info in infos:
            name = info.filename
            if (name.startswith("/") or "\\" in name
                    or any(part in {"", ".", ".."} for part in name.split("/"))):
                _reject("Word 包包含非法成员路径")
            if info.external_attr and (info.external_attr >> 16) & 0o170000 == 0o120000:
                _reject("Word 包包含符号链接成员")
            lower = name.casefold()
            if lower.startswith("_xmlsignatures/") or lower.endswith("_xmlsignatures/"):
                _reject("Word 包包含宏、嵌入对象或签名部件")
            if not allow_active_members and any(lower.startswith(prefix) or lower.endswith(prefix)
                                                for prefix in _FORBIDDEN_MEMBER):
                _reject("Word 包包含宏、嵌入对象或签名部件")
        issue = SourceParser.validate_ooxml_archive(
            archive, max_expanded_bytes=max_expanded_bytes,
            allow_external_hyperlinks=True,
            allow_active_members=allow_active_members,
            allow_missing_targets=allow_active_members,
        )
        if issue is not None and issue.code != "EXTERNAL_RELATIONSHIP":
            code = "PAYLOAD_TOO_LARGE" if issue.code == "ZIP_BOMB_SUSPECTED" else "DOCX_SANITIZE_UNSUPPORTED"
            _reject(f"Word 包安全校验未通过：{issue.detail}", code)
        try:
            verify_members(archive, infos, max_bytes=max_expanded_bytes,
                           max_ratio=max_compression_ratio)
        except ZipBudgetExceeded:
            _reject("Word 包解压预算或压缩比超限", "PAYLOAD_TOO_LARGE")
        except Exception:
            _reject("Word 包成员完整性校验失败")
        return archive
    except InvalidInputError:
        raise
    except (zipfile.BadZipFile, OSError, ValueError):
        _reject("Word 包结构无效")
    raise AssertionError("unreachable")


def open_safe_docx_path(path: Any, *, max_xml_bytes: int = 128 * 1024 * 1024,
                        max_xml_ratio: int = 100,
                        max_media_bytes: int = 1024 * 1024 * 1024,
                        max_media_ratio: int = 20,
                        max_members: int = 4000,
                        allow_active_members: bool = False) -> zipfile.ZipFile:
    """Open and validate a DOCX from a filesystem path without reading it into memory."""
    from pathlib import Path as _Path
    import os as _os
    from core.services.parser import SourceParser
    from core.security.ooxml_zip import ZipBudgetExceeded, verify_members_streaming

    target = _Path(path)
    try:
        st = _os.lstat(target)
    except OSError:
        _reject("Word 文件不存在或不可读取", "WORD_FEATURE_UNSUPPORTED")
    import stat as _stat
    if _stat.S_ISLNK(st.st_mode) or not _stat.S_ISREG(st.st_mode):
        _reject("Word 文件路径不安全", "WORD_FEATURE_UNSUPPORTED")
    if not target.is_file():
        _reject("Word 文件不存在或不可读取", "WORD_FEATURE_UNSUPPORTED")
    with open(target, "rb") as probe:
        magic = probe.read(4)
    if magic != b"PK\x03\x04":
        _reject("Word 文件不是有效的 DOCX 包", "WORD_FEATURE_UNSUPPORTED")
    try:
        archive = zipfile.ZipFile(target)
        infos = archive.infolist()
        if len(infos) > max_members:
            raise ZipBudgetExceeded(size_limit=True)
        names: set[str] = set()
        folded: set[str] = set()
        for info in infos:
            name = info.filename
            if (not name or name.startswith("/") or "\\" in name
                    or any(part in {"", ".", ".."} for part in name.split("/"))):
                _reject("Word 包包含非法成员路径")
            lower = name.casefold()
            if name in names or lower in folded:
                _reject("Word 包包含重复或大小写冲突成员")
            names.add(name)
            folded.add(lower)
            if info.external_attr and (info.external_attr >> 16) & 0o170000 == 0o120000:
                _reject("Word 包包含符号链接成员")
            if lower.startswith("_xmlsignatures/") or lower.endswith("_xmlsignatures/"):
                _reject("Word 包包含宏、嵌入对象或签名部件")
            if not allow_active_members and any(lower.startswith(prefix) or lower.endswith(prefix)
                                                for prefix in _FORBIDDEN_MEMBER):
                _reject("Word 包包含宏、嵌入对象或签名部件")
        try:
            verify_members_streaming(
                archive, infos, max_xml_bytes=max_xml_bytes, max_xml_ratio=max_xml_ratio,
                max_media_bytes=max_media_bytes, max_media_ratio=max_media_ratio,
                max_members=max_members)
        except ZipBudgetExceeded:
            _reject("Word 包解压预算或压缩比超限", "PAYLOAD_TOO_LARGE")
        except (zipfile.BadZipFile, OSError, ValueError, NotImplementedError):
            _reject("Word 包成员完整性校验失败")
        issue = SourceParser._validate_relationships(
            archive, names, allow_external_hyperlinks=True,
            allow_missing_targets=allow_active_members)
        if issue is not None:
            code = "PAYLOAD_TOO_LARGE" if issue.code == "ZIP_BOMB_SUSPECTED" else "DOCX_SANITIZE_UNSUPPORTED"
            _reject(f"Word 包安全校验未通过：{issue.detail}", code)
        try:
            _validate_embedded_parts(archive, names)
        except InvalidInputError:
            raise
        except Exception:
            _reject("Word 包嵌入部件校验失败")
        # Reject DTD / entity declarations before parsing any XML part.
        for name in sorted(names):
            if not name.lower().endswith((".xml", ".rels")):
                continue
            try:
                with archive.open(name) as stream:
                    tail = b""
                    while True:
                        chunk = stream.read(65536)
                        if not chunk:
                            break
                        probe = (tail + chunk).upper()
                        if b"<!DOCTYPE" in probe or b"<!ENTITY" in probe:
                            _reject("Word XML 包含禁止的 DTD/实体声明")
                        tail = probe[-16:]
            except InvalidInputError:
                raise
            except Exception:
                _reject("Word 包 XML 部件不可读取")
        return archive
    except InvalidInputError:
        raise
    except (zipfile.BadZipFile, OSError, ValueError):
        _reject("Word 包结构无效")
    raise AssertionError("unreachable")


def _parse_xml(data: bytes) -> etree._Element:
    from core.services.parser import _decode_xml_bytes

    try:
        text = _decode_xml_bytes(data)
    except (UnicodeError, ValueError):
        _reject("Word XML 编码或结构无效")
    if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
        _reject("Word XML 包含禁止的 DTD/实体声明")
    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False,
                             recover=False, huge_tree=False)
    try:
        return etree.fromstring(text.encode("utf-8"), parser)
    except etree.XMLSyntaxError:
        raise InvalidInputError("Word XML 语法无效", code="DOCX_SANITIZE_UNSUPPORTED",
                                field="file") from None


def _strip_revisions(root: etree._Element, *, mode: str) -> int:
    count = 0
    # Table rows carrying <w:trPr><w:del/></w:trPr> are deleted rows.  Accepting
    # revisions must remove the whole row, not just the marker (otherwise the
    # deleted text survives as a ghost row).
    for row in list(root.iter(f"{{{_W}}}tr")):
        row_props = row.find(f"{{{_W}}}trPr")
        if row_props is None:
            continue
        row_delete = row_props.find(f"{{{_W}}}del")
        if row_delete is not None:
            parent = row.getparent()
            if parent is not None:
                parent.remove(row)
                count += 1
            continue
        row_insert = row_props.find(f"{{{_W}}}ins")
        if row_insert is not None:
            row_props.remove(row_insert)
            count += 1
    for tag in ("ins", "moveTo"):
        for element in list(root.iter(f"{{{_W}}}{tag}")):
            parent = element.getparent()
            if parent is None:
                continue
            index = parent.index(element)
            for child in list(element):
                parent.insert(index, child)
                index += 1
            parent.remove(element)
            count += 1
    for tag in ("del", "moveFrom"):
        for element in list(root.iter(f"{{{_W}}}{tag}")):
            parent = element.getparent()
            if parent is not None:
                parent.remove(element)
                count += 1
    for tag in ("rPrChange", "pPrChange", "sectPrChange", "tblPrChange", "trPrChange",
                "tcPrChange", "numberingChange", "tblGridChange"):
        for element in list(root.iter(f"{{{_W}}}{tag}")):
            parent = element.getparent()
            if parent is not None:
                parent.remove(element)
                count += 1
    return count

def _strip_comments(root: etree._Element) -> int:
    count = 0
    for tag in ("commentRangeStart", "commentRangeEnd", "commentReference"):
        for element in list(root.iter(f"{{{_W}}}{tag}")):
            parent = element.getparent()
            if parent is not None:
                parent.remove(element)
                count += 1
    return count


def _replace_active_with_text(element: etree._Element) -> None:
    parent = element.getparent()
    if parent is None:
        return
    text = "".join(str(node.text or "") for node in element.iter(f"{{{_W}}}t"))
    if not text:
        parent.remove(element)
        return
    run = etree.Element(f"{{{_W}}}r")
    node = etree.SubElement(run, f"{{{_W}}}t")
    if text != text.strip():
        node.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    node.text = text
    parent.replace(element, run)


def _replace_object_element(element: etree._Element) -> None:
    parent = element.getparent()
    if parent is None:
        return
    from copy import deepcopy

    preview: list[etree._Element] = []
    for child in element:
        local = str(child.tag).rsplit("}", 1)[-1]
        if (local in {"pict", "drawing", "shape"}
                and not any(True for _ in child.iter(f"{{{_W}}}t"))):
            preview.append(deepcopy(child))
    text = "".join(str(node.text or "") for node in element.iter(f"{{{_W}}}t"))
    replacements: list[etree._Element] = []
    if preview:
        pict = etree.Element(f"{{{_W}}}pict")
        for child in preview:
            pict.append(child)
        replacements.append(pict)
    if text:
        run = etree.Element(f"{{{_W}}}r")
        node = etree.SubElement(run, f"{{{_W}}}t")
        if text != text.strip():
            node.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        node.text = text
        replacements.append(run)
    if not replacements:
        parent.remove(element)
        return
    index = parent.index(element)
    for replacement in replacements:
        parent.insert(index, replacement)
        index += 1
    parent.remove(element)


def _strip_active_xml(root: etree._Element) -> int:
    count = 0
    for element in list(root.iter(f"{{{_W}}}object")):
        if element.getparent() is None:
            continue
        _replace_object_element(element)
        count += 1
    for tag in (f"{{{_W}}}control", f"{{{_W}}}activeX", f"{{{_OFFICE_NS}}}OLEObject"):
        for element in list(root.iter(tag)):
            if element.getparent() is None:
                continue
            _replace_active_with_text(element)
            count += 1
    return count


def _dangerous_instruction(instruction: str) -> bool:
    raw = str(instruction or "")
    compact = re.sub(r"\s+", "", raw)
    return bool(_DANGEROUS_FIELD.search(raw) or _DANGEROUS_FIELD.search(compact)
                or _EXTERNAL_FIELD_TARGET.search(raw))


def _strip_dangerous_fields(root: etree._Element) -> int:
    count = 0
    for element in list(root.iter(f"{{{_W}}}fldSimple")):
        parent = element.getparent()
        if parent is None:
            continue
        if _dangerous_instruction(element.get(f"{{{_W}}}instr") or ""):
            index = parent.index(element)
            for child in list(element):
                element.remove(child)
                parent.insert(index, child)
                index += 1
            parent.remove(element)
            count += 1
    ordered = list(root.iter())
    frames: list[dict[str, object]] = []
    for index, element in enumerate(ordered):
        tag = str(element.tag)
        if tag == f"{{{_W}}}fldChar":
            kind = element.get(f"{{{_W}}}fldCharType")
            if kind == "begin":
                frames.append({"start": index, "instr": []})
            elif kind == "end" and frames:
                frame = frames.pop()
                instr = "".join(frame["instr"] if isinstance(frame["instr"], list) else [])
                if _dangerous_instruction(instr):
                    start = int(frame["start"])
                    for node in ordered[start:index + 1]:
                        if (str(node.tag) in {f"{{{_W}}}fldChar", f"{{{_W}}}instrText"}
                                and node.getparent() is not None):
                            node.getparent().remove(node)
                    count += 1
        elif tag == f"{{{_W}}}instrText":
            if frames:
                current = frames[-1]["instr"]
                if isinstance(current, list):
                    current.append(element.text or "")
            elif _dangerous_instruction(element.text or ""):
                parent = element.getparent()
                if parent is not None:
                    parent.remove(element)
                    count += 1
    for frame in frames:
        instr = "".join(frame["instr"] if isinstance(frame["instr"], list) else [])
        if _dangerous_instruction(instr):
            start = int(frame["start"])
            for node in ordered[start:]:
                if (str(node.tag) in {f"{{{_W}}}fldChar", f"{{{_W}}}instrText"}
                        and node.getparent() is not None):
                    node.getparent().remove(node)
            count += 1
    return count


def _field_instruction_pairs(root: etree._Element) -> list[tuple[str, str]]:
    """Return ``(raw, compact)`` pairs for all fields, across paragraphs.

    Complex fields are delimited by ``w:fldChar begin/separate/end``; keeping
    a stack across the whole part catches instructions split over runs,
    paragraphs and table cells.  ``compact`` is only for keyword matching;
    external-target matching must use ``raw`` so benign switches such as
    ``\\h \\z \\u`` are not mistaken for UNC paths.
    """
    values: list[str] = []
    stack: list[list[str]] = []
    orphan: list[str] = []
    for element in root.iter():
        tag = str(element.tag)
        if tag == f"{{{_W}}}fldChar":
            kind = element.get(f"{{{_W}}}fldCharType")
            if kind == "begin":
                stack.append([])
            elif kind == "end" and stack:
                value = "".join(stack.pop())
                if value:
                    values.append(value)
        elif tag == f"{{{_W}}}instrText":
            value = element.text or ""
            if stack:
                stack[-1].append(value)
            else:
                orphan.append(value)
        elif tag == f"{{{_W}}}fldSimple":
            instr = element.get(f"{{{_W}}}instr")
            if instr:
                values.append(instr)
    for value in stack:
        if value:
            values.append("".join(value))
    if orphan:
        values.append("".join(orphan))
    pairs: list[tuple[str, str]] = []
    for value in values:
        pairs.append((value, re.sub(r"\s+", "", value)))
    return pairs


def _field_instructions(root: etree._Element) -> list[str]:
    return [raw for raw, _compact in _field_instruction_pairs(root)]



def _dangerous_field(root: etree._Element) -> str | None:
    for raw, compact in _field_instruction_pairs(root):
        if _DANGEROUS_FIELD.search(raw) or _DANGEROUS_FIELD.search(compact):
            return raw
        if _EXTERNAL_FIELD_TARGET.search(raw):
            return raw
    return None



def _strip_image_paths(root: etree._Element) -> int:
    count = 0
    for element in root.iter():
        for attr in ("descr", "title", "name", f"{{{_OFFICE_NS}}}title",
                     f"{{{_OFFICE_NS}}}href", "src", f"{{{_OFFICE_NS}}}src"):
            value = element.get(attr)
            external_attr = attr in {"src", f"{{{_OFFICE_NS}}}src", f"{{{_OFFICE_NS}}}href"}
            if value and (_LOCAL_PATH.search(value)
                          or (external_attr and _EXTERNAL_FIELD_TARGET.search(value))):
                element.set(attr, "[路径已脱敏]" if attr in {"descr", "title", f"{{{_OFFICE_NS}}}title"}
                            else "")
                count += 1
    return count


def _is_wordprocessingml_content_type(value: str) -> bool:
    return str(value or "").casefold().startswith(_WML_CONTENT_TYPE)


def _relationship_target(rel_name: str, target: str) -> str:
    target = str(target or "").lstrip("/")
    if "/_rels/" in rel_name:
        base = rel_name.split("/_rels/", 1)[0]
        return posixpath.normpath(posixpath.join(base, target))
    return posixpath.normpath(target)


def _validate_embedded_parts(archive: zipfile.ZipFile, names: set[str]) -> None:
    """Reject embedded/imported content and out-of-word WML story parts."""
    if "[Content_Types].xml" in names:
        root = _parse_xml(archive.read("[Content_Types].xml"))
        for override in root.findall(f"{{{_CT}}}Override"):
            part = str(override.get("PartName") or "").lstrip("/")
            if (_is_wordprocessingml_content_type(override.get("ContentType") or "")
                    and not part.startswith("word/")):
                _reject("WordprocessingML 内容控件不在 word/ 目录内，已拒绝")
    for name in names:
        if not name.casefold().endswith(".rels"):
            continue
        root = _parse_xml(archive.read(name))
        for rel in root.findall(f"{{{_R}}}Relationship"):
            rel_type = str(rel.get("Type") or "").casefold()
            if any(token in rel_type for token in _DANGEROUS_REL_TYPES):
                _reject("Word 包含 altChunk/subDocument/frame 嵌入关系")
            if (rel.get("TargetMode", "Internal") == "Internal"
                    and any(token in rel_type for token in
                            ("/header", "/footer", "/footnotes", "/endnotes", "/comments"))):
                resolved = _relationship_target(name, rel.get("Target") or "")
                if not resolved.startswith("word/"):
                    _reject("Word 页眉/页脚/注释部件不在 word/ 目录内，已拒绝")
    for name in names:
        if not name.casefold().endswith(".xml"):
            continue
        root = _parse_xml(archive.read(name))
        for element in root.iter():
            tag = str(element.tag)
            local = tag.rsplit("}", 1)[-1]
            if local in {"altChunk", "subDoc"}:
                _reject("Word 包含 altChunk/subDocument 嵌入内容")
            if local in {"frame", "frameset"}:
                _reject("Word 包含 frame/frameset 嵌入内容")


def _resolve_relationship_target(rel_name: str, target: str) -> str:
    raw = str(target or "").strip()
    if not raw or raw.startswith("#"):
        return ""
    if raw.startswith("/"):
        return posixpath.normpath(raw.lstrip("/"))
    if "/_rels/" in rel_name:
        base = rel_name.split("/_rels/", 1)[0]
    elif rel_name == "_rels/.rels":
        base = ""
    else:
        base = posixpath.dirname(rel_name)
    return posixpath.normpath(posixpath.join(base, raw.replace("\\", "/")))


def _sanitize_relationships(data: bytes, removed_parts: set[str] | None = None,
                            rel_name: str = "", *, valid_names: set[str] | None = None,
                            prune_dangling: bool = False) -> tuple[bytes, int, int, int]:
    removed_parts = removed_parts or set()
    root = _parse_xml(data)
    removed_external = 0
    removed_comments = 0
    removed_dangling = 0
    for rel in list(root.findall(f"{{{_R}}}Relationship")):
        rel_type = rel.get("Type", "")
        target_mode = rel.get("TargetMode", "Internal")
        raw_target = str(rel.get("Target") or "")
        target = raw_target.lstrip("/")
        target_parts = {target, posixpath.normpath(target)} if target else set()
        if target and "/_rels/" in rel_name:
            base = rel_name.split("/_rels/", 1)[0]
            resolved = posixpath.normpath(posixpath.join(base, target))
            target_parts.add(resolved)
        if target_parts & removed_parts:
            root.remove(rel)
            removed_comments += 1
            continue
        if target_mode != "Internal":
            root.remove(rel)
            removed_external += 1
            continue
        if "comments" in rel_type.casefold():
            root.remove(rel)
            removed_comments += 1
            continue
        parsed = urlsplit(raw_target)
        if parsed.scheme or parsed.netloc:
            root.remove(rel)
            removed_external += 1
            continue
        if prune_dangling:
            resolved = _resolve_relationship_target(rel_name, raw_target)
            if not resolved or resolved not in (valid_names or set()):
                root.remove(rel)
                removed_dangling += 1
                continue
    return (etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True),
            removed_external, removed_comments, removed_dangling)

def _rels_source(rel_name: str) -> str | None:
    if "/_rels/" in rel_name:
        prefix, rest = rel_name.split("/_rels/", 1)
        if rest.endswith(".rels"):
            return prefix + "/" + rest[:-len(".rels")]
    elif rel_name.startswith("_rels/") and rel_name.endswith(".rels"):
        return rel_name[len("_rels/"):-len(".rels")]
    return None


def sanitize_docx(data: bytes, *, mode: Literal["template", "chapter_import", "review_copy"],
                  max_expanded_bytes: int = 128 * 1024 * 1024) -> tuple[bytes, dict[str, int]]:
    if mode not in {"template", "chapter_import", "review_copy"}:
        raise InvalidInputError("Word 净化模式不合法", field="mode")
    counts = {"comments": 0, "revisions": 0, "authors": 0, "image_paths": 0,
              "external_relationships": 0, "active_content": 0, "dangling_relationships": 0}
    archive = open_safe_docx(data, max_expanded_bytes=max_expanded_bytes,
                             allow_active_members=(mode == "review_copy"))
    with archive:
        names = set(archive.namelist())
        _validate_embedded_parts(archive, names)
        if any(name.startswith("_xmlsignatures/") for name in names):
            _reject("含数字签名的 Word 无法安全净化")
        for name in names:
            if not name.lower().endswith(".rels"):
                continue
            rel_root = _parse_xml(archive.read(name))
            for rel in rel_root.findall(f"{{{_R}}}Relationship"):
                if str(rel.get("Type") or "").startswith(_SIG):
                    _reject("含数字签名的 Word 无法安全净化")
        removed_parts = {name for name in names
                         if name in _REMOVED_PARTS or name.startswith("word/comments")}
        if mode == "review_copy":
            removed_parts |= {name for name in names
                              if name in {"word/people.xml", "docProps/custom.xml"}}
            active_parts = {name for name in names if _is_active_member(name)}
            removed_parts |= active_parts
            counts["active_content"] += len(active_parts)
        removed_parts |= {name for name in names
                          if name.lower().endswith(".rels")
                          and _rels_source(name) in removed_parts}
        for name in names:
            if name.startswith("word/comments") and name.endswith(".xml"):
                root = _parse_xml(archive.read(name))
                counts["comments"] += sum(
                    1 for element in root.iter()
                    if str(element.tag).rsplit("}", 1)[-1] == "comment")
        remaining_names = names - removed_parts
        cleaned: dict[str, bytes] = {}
        for name in sorted(names):
            if name in removed_parts:
                continue
            raw = archive.read(name)
            if not name.lower().endswith(".xml") and not name.lower().endswith(".rels"):
                cleaned[name] = raw
                continue
            if name.lower().endswith(".rels"):
                sanitized, external, comment_rel, dangling = _sanitize_relationships(
                    raw, removed_parts, name, valid_names=remaining_names,
                    prune_dangling=(mode == "review_copy"))
                counts["external_relationships"] += external
                counts["dangling_relationships"] += dangling
                cleaned[name] = sanitized
                continue
            root = _parse_xml(raw)
            if mode == "review_copy":
                counts["active_content"] += _strip_active_xml(root)
                counts["active_content"] += _strip_dangerous_fields(root)
            else:
                dangerous = _dangerous_field(root)
                if dangerous:
                    _reject("Word 含危险域代码或外部域目标")
            if name.casefold().endswith(".xml"):
                counts["revisions"] += _strip_revisions(root, mode=mode)
                counts["comments"] += _strip_comments(root)
            if name == "docProps/core.xml":
                for tag in (f"{{{_DC}}}creator", f"{{{_CP}}}lastModifiedBy",
                            f"{{{_DC}}}description"):
                    for element in list(root.iter(tag)):
                        if (element.text or "").strip():
                            counts["authors"] += 1
                        element.text = ""
            if name == "docProps/app.xml":
                for tag in (f"{{{_EP}}}Company", f"{{{_EP}}}Manager"):
                    for element in list(root.iter(tag)):
                        if (element.text or "").strip():
                            counts["authors"] += 1
                        element.text = ""
                for element in list(root.iter(f"{{{_EP}}}Template")):
                    if element.text and _LOCAL_PATH.search(element.text):
                        element.text = "Normal.dotm"
            counts["image_paths"] += _strip_image_paths(root)
            cleaned[name] = etree.tostring(root, xml_declaration=True, encoding="UTF-8",
                                           standalone=True)
        if mode == "review_copy":
            cleaned.pop("word/people.xml", None)
            cleaned.pop("docProps/custom.xml", None)
        if "[Content_Types].xml" in cleaned:
            root = _parse_xml(cleaned["[Content_Types].xml"])
            for override in list(root.findall(f"{{{_CT}}}Override")):
                part = (override.get("PartName") or "").lstrip("/")
                content_type = str(override.get("ContentType") or "")
                if part in removed_parts:
                    root.remove(override)
                    continue
                if mode == "review_copy" and "macroenabled.main+xml" in content_type.casefold():
                    override.set(
                        "ContentType",
                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
                    )
            cleaned["[Content_Types].xml"] = etree.tostring(
                root, xml_declaration=True, encoding="UTF-8", standalone=True)
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as target:
            for name, raw in cleaned.items():
                target.writestr(name, raw)
        result = output.getvalue()
    assert_clean_ooxml(result, mode=mode, max_expanded_bytes=max_expanded_bytes)
    return result, counts


def assert_clean_ooxml(data: bytes, *, mode: str = "review_copy",
                       max_expanded_bytes: int = 128 * 1024 * 1024) -> None:
    archive = open_safe_docx(data, max_expanded_bytes=max_expanded_bytes)
    with archive:
        names = set(archive.namelist())
        _validate_embedded_parts(archive, names)
        if any(name.startswith("_xmlsignatures/") for name in names):
            _reject("净化后仍含数字签名")
        if "word/vbaProject.bin" in names:
            _reject("净化后仍含宏")
        for name in names:
            if not name.lower().endswith((".xml", ".rels")):
                continue
            raw = archive.read(name)
            text = raw.decode("utf-8-sig", errors="ignore")
            if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
                _reject("净化后仍含 DTD/实体")
            root = _parse_xml(raw)
            if name.endswith(".rels"):
                for rel in root.findall(f"{{{_R}}}Relationship"):
                    if rel.get("TargetMode", "Internal") != "Internal":
                        _reject("净化后仍含外部关系")
                    target = (rel.get("Target") or "").lstrip("/")
                    if not target or target.startswith("#"):
                        continue
                    base = name.split("/_rels/", 1)[0] if "/_rels/" in name else ""
                    resolved = posixpath.normpath(posixpath.join(base, target))
                    if resolved not in names:
                        _reject("净化后仍含悬空关系")
                continue
            if name.casefold().endswith(".xml") and _dangerous_field(root):
                _reject("净化后仍含危险域代码")
            if name.casefold().endswith(".xml"):
                for tag in (f"{{{_W}}}control", f"{{{_W}}}activeX",
                            f"{{{_OFFICE_NS}}}OLEObject", f"{{{_W}}}object"):
                    if root.find(f".//{tag}") is not None:
                        _reject("净化后仍含活动内容")
                for tag in ("ins", "del", "moveFrom", "moveTo", "rPrChange", "pPrChange",
                            "trPrChange", "commentRangeStart", "commentRangeEnd", "commentReference"):
                    if root.find(f".//{{{_W}}}{tag}") is not None:
                        _reject(f"净化后仍残留 {tag}")
            if name == "docProps/app.xml":
                template = root.find(f".//{{{_EP}}}Template")
                if template is not None and template.text and _LOCAL_PATH.search(template.text):
                    _reject("净化后仍含模板本机路径")
            for tag in (f"{{{_DC}}}creator", f"{{{_CP}}}lastModifiedBy",
                        f"{{{_DC}}}description", f"{{{_EP}}}Company", f"{{{_EP}}}Manager"):
                element = root.find(f".//{tag}")
                if element is not None and (element.text or "").strip():
                    _reject("净化后仍含作者/公司/经理信息")
            for element in root.iter():
                for attr in ("descr", "title", "name", f"{{{_OFFICE_NS}}}title",
                             f"{{{_OFFICE_NS}}}href", "src", f"{{{_OFFICE_NS}}}src"):
                    value = element.get(attr)
                    external_attr = attr in {"src", f"{{{_OFFICE_NS}}}src", f"{{{_OFFICE_NS}}}href"}
                    if value and (_LOCAL_PATH.search(value)
                                  or (external_attr and _EXTERNAL_FIELD_TARGET.search(value))):
                        _reject("净化后仍含图片本机路径或外部目标")
