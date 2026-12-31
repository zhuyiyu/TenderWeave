from __future__ import annotations

import hashlib
import io
import re
import unicodedata
import zipfile
from typing import Any
from .state import _REAL_NEGATIVE_RE, _SECTION_HEADING_RE, _SECTION_TOC_LEADER_RE, _SECTION_TOC_RE, _TEMPLATE_WORDS, _semantic_norm

def _section_heading_level(text: str, style: str = "", outline_level: str = "") -> int | None:
    title = text.strip()
    if not title or title in {"目录", "目 录"} or "toc" in style.casefold():
        return None
    if _SECTION_TOC_RE.search(title):
        return None
    if outline_level.isdigit():
        return int(outline_level) + 1
    styled = re.match(r"^(?:heading|标题)\s*([1-9])$", style, re.IGNORECASE)
    if styled:
        return int(styled.group(1))
    if len(title) > 48:
        return None
    matched = _SECTION_HEADING_RE.match(title)
    if matched is None:
        return None
    tail = matched.group("title").strip()
    if tail.startswith("第") or re.match(r"^\d+(?:\.\d+)+", tail):
        return None
    if matched.group("number"):
        return min(9, len(matched.group("number").split(".")))
    return 2 if matched.group("unit") == "节" else 1

def _docx_section_structure(root: Any, archive: zipfile.ZipFile, names: set[str],
                            accepted_paragraph_text: Any) -> list[dict[str, Any]]:
    """Read body sections in document order, preserving tables and embedded images."""
    import posixpath
    from defusedxml import ElementTree as SafeET
    from defusedxml.common import DefusedXmlException
    from PIL import Image
    from xml.etree.ElementTree import ParseError

    w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    r_ns = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    rel_ns = "{http://schemas.openxmlformats.org/package/2006/relationships}"
    image_ids: set[str] = set()
    rel_path = "word/_rels/document.xml.rels"
    if rel_path in names:
        try:
            rels = SafeET.fromstring(archive.read(rel_path))
            for rel in rels.iter(f"{rel_ns}Relationship"):
                if rel.get("TargetMode", "Internal") != "Internal" or not str(rel.get("Type") or "").endswith("/image"):
                    continue
                target = str(rel.get("Target") or "")
                path = posixpath.normpath(target.lstrip("/") if target.startswith("/")
                                          else posixpath.join("word", target))
                if not path.startswith("word/media/") or path not in names:
                    continue
                if archive.getinfo(path).file_size > 25 * 1024 * 1024:
                    continue
                try:
                    with Image.open(io.BytesIO(archive.read(path))) as image:
                        image.verify()
                except (OSError, ValueError, Image.DecompressionBombError):
                    continue
                image_ids.add(str(rel.get("Id") or ""))
        except (KeyError, ValueError, OSError, ParseError, DefusedXmlException):
            image_ids.clear()

    def image_state(block: Any) -> tuple[bool, bool]:
        valid = False
        unverified = False

        def visit(element: Any) -> None:
            nonlocal valid, unverified
            local = str(element.tag).rsplit("}", 1)[-1]
            if local in {"del", "moveFrom"}:
                return
            if local == "tr":
                properties = element.find(f"{w_ns}trPr")
                if properties is not None and properties.find(f"{w_ns}del") is not None:
                    return
            if local in {"blip", "imagedata"}:
                ref = element.get(f"{r_ns}embed") or element.get(f"{r_ns}id") or element.get(f"{r_ns}link")
                if ref and ref in image_ids:
                    valid = True
                else:
                    unverified = True
            for child in element:
                visit(child)

        visit(block)
        return valid, unverified

    def blocks(container: Any):
        for child in container:
            if child.tag in {f"{w_ns}p", f"{w_ns}tbl"}:
                yield child
            elif child.tag in {f"{w_ns}sdt", f"{w_ns}sdtContent", f"{w_ns}customXml", f"{w_ns}ins", f"{w_ns}moveTo"}:
                yield from blocks(child)

    body = root.find(f"{w_ns}body")
    if body is None:
        return []
    sections: list[dict[str, Any]] = []
    parents: list[dict[str, Any]] = []
    for block in blocks(body):
        text = "\n".join(accepted_paragraph_text(block)).strip()
        valid_image, unverified_image = image_state(block)
        style = outline_level = ""
        if block.tag == f"{w_ns}p":
            style_node = block.find(f"{w_ns}pPr/{w_ns}pStyle")
            outline_node = block.find(f"{w_ns}pPr/{w_ns}outlineLvl")
            style = str(style_node.get(f"{w_ns}val") or "") if style_node is not None else ""
            outline_level = str(outline_node.get(f"{w_ns}val") or "") if outline_node is not None else ""
            if "toc" in style.casefold() or (text and _SECTION_TOC_LEADER_RE.search(text)):
                continue
        level = _section_heading_level(text, style, outline_level) if block.tag == f"{w_ns}p" else None
        if level is not None:
            while parents and int(parents[-1]["level"]) >= level:
                parents.pop()
            for parent in parents:
                parent["has_content"] = True
            section = {"heading": text, "level": level, "has_content": valid_image,
                       "unverified_image": unverified_image}
            sections.append(section)
            parents.append(section)
        elif text or valid_image:
            for parent in parents:
                parent["has_content"] = True
        if unverified_image:
            for parent in parents:
                parent["unverified_image"] = True
    return sections

def _text_section_structure(text: str) -> list[dict[str, Any]]:
    sections: list[dict[str, Any]] = []
    parents: list[dict[str, Any]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or _SECTION_TOC_LEADER_RE.search(line):
            continue
        level = _section_heading_level(line)
        if level is not None:
            while parents and int(parents[-1]["level"]) >= level:
                parents.pop()
            for parent in parents:
                parent["has_content"] = True
            section = {"heading": line, "level": level, "has_content": False}
            sections.append(section)
            parents.append(section)
        else:
            for parent in parents:
                parent["has_content"] = True
    return sections

def _docx_image_relationships(archive: zipfile.ZipFile, names: set[str]) -> dict[str, str]:
    import posixpath

    from defusedxml import ElementTree as SafeET

    mapping: dict[str, str] = {}
    rels_name = "word/_rels/document.xml.rels"
    if rels_name not in names:
        return mapping
    try:
        rels = SafeET.fromstring(archive.read(rels_name))
    except Exception:
        return mapping
    for rel in rels.iter("{http://schemas.openxmlformats.org/package/2006/relationships}Relationship"):
        if str(rel.get("TargetMode") or "Internal") != "Internal":
            continue
        if not str(rel.get("Type") or "").endswith("/image"):
            continue
        target = str(rel.get("Target") or "")
        if not target:
            continue
        path = (posixpath.normpath(target.lstrip("/")) if target.startswith("/")
                else posixpath.normpath(posixpath.join("word", target)))
        if path.startswith("../") or path not in names:
            continue
        mapping[str(rel.get("Id") or "")] = path
    return mapping

def _docx_document_text_with_anchors(
    root: Any, archive: zipfile.ZipFile, names: set[str], accepted_paragraph_text: Any,
) -> list[str]:
    """Accepted body text with ``[EMBEDDED_IMAGE ...]`` anchors kept in place."""
    from core.services.parser import format_embedded_image_anchor

    w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    r_ns = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    rel_targets = _docx_image_relationships(archive, names)
    body = root.find(f"{w_ns}body")
    if body is None:
        return []

    def blocks(container: Any):
        for child in container:
            if child.tag in {f"{w_ns}p", f"{w_ns}tbl"}:
                yield child
            elif child.tag in {f"{w_ns}sdt", f"{w_ns}sdtContent", f"{w_ns}customXml",
                               f"{w_ns}ins", f"{w_ns}moveTo"}:
                yield from blocks(child)

    def image_ids(block: Any) -> list[str]:
        found: list[str] = []

        def visit(element: Any) -> None:
            local = str(element.tag).rsplit("}", 1)[-1]
            if local in {"del", "moveFrom"}:
                return
            if local == "tr":
                tr_pr = element.find(f"{w_ns}trPr")
                if tr_pr is not None and tr_pr.find(f"{w_ns}del") is not None:
                    return
            if local in {"blip", "imagedata"}:
                ref = element.get(f"{r_ns}embed") or element.get(f"{r_ns}id")
                if ref:
                    found.append(str(ref))
            for child in element:
                visit(child)

        visit(block)
        return found

    def image_size(path: str) -> tuple[int, int] | None:
        try:
            info = archive.getinfo(path)
            if info.file_size > 25 * 1024 * 1024:
                return None
            blob = archive.read(path)
        except (KeyError, OSError, zipfile.BadZipFile):
            return None
        try:
            from PIL import Image

            with Image.open(io.BytesIO(blob)) as probe:
                width, height = probe.size
                probe.verify()
        except Exception:
            return None
        if width < 1 or height < 1 or width * height > 25_000_000:
            return None
        return int(width), int(height)

    sections: list[tuple[int, str]] = []
    paragraphs: list[str] = []
    image_index = 0
    previous_text = ""
    ordered = list(blocks(body))
    for position, block in enumerate(ordered):
        text = "\n".join(accepted_paragraph_text(block)).strip()
        style = outline = ""
        if block.tag == f"{w_ns}p":
            style_node = block.find(f"{w_ns}pPr/{w_ns}pStyle")
            outline_node = block.find(f"{w_ns}pPr/{w_ns}outlineLvl")
            style = str(style_node.get(f"{w_ns}val") or "") if style_node is not None else ""
            outline = str(outline_node.get(f"{w_ns}val") or "") if outline_node is not None else ""
            if text:
                level = _section_heading_level(text, style, outline)
                if level is not None:
                    while sections and sections[-1][0] >= level:
                        sections.pop()
                    sections.append((level, text[:80]))
        section_path = "/".join(title for _level, title in sections)
        next_text = ("\n".join(accepted_paragraph_text(ordered[position + 1])).strip()
                     if position + 1 < len(ordered) else "")
        caption_source = next_text if 0 < len(next_text) <= 80 else (
            text.splitlines()[-1][:80] if text else previous_text[-80:])
        nearby_caption = re.sub(r"\s+", " ", caption_source or "").strip()[:80]
        if text:
            paragraphs.append(text)
        for rel_id in image_ids(block):
            path = rel_targets.get(rel_id)
            if not path:
                continue
            size = image_size(path)
            if size is None:
                continue
            image_index += 1
            paragraphs.append(format_embedded_image_anchor(
                image_index, hashlib.sha256(archive.read(path)).hexdigest(),
                section_path, size[0], size[1], nearby_caption))
        previous_text = text or previous_text
    return paragraphs

def _text_from_ooxml(data: bytes) -> tuple[str, dict[str, Any]]:
    """Safely extract text and structural clues without resolving DTDs.

    Text is extracted with the "accept all revisions" semantics used by the
    sanitizer: deleted/moved-from content and rows marked deleted by
    ``w:trPr/w:del`` are excluded, while inserted/moved-to content remains.
    """
    if not data or not zipfile.is_zipfile(io.BytesIO(data)):
        return "", {"ooxml": False}
    clues: dict[str, Any] = {"ooxml": True}
    parts: list[str] = []
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = set(archive.namelist())
            if any(name.startswith("../") or name.startswith("/") for name in names):
                return "", {"ooxml": False}
            comment_count = 0
            comment_refs = 0
            revision_count = 0
            author_fields = 0
            local_image_paths = 0
            footer_has_page = False
            has_toc_field = False
            toc_field_found = False
            page_starts: list[int] = []
            table_headers: list[bool] = []
            from defusedxml import ElementTree as SafeET

            w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

            def accepted_paragraph_text(part_root) -> list[str]:
                excluded: set[int] = set()

                def mark(node) -> None:
                    local = str(node.tag).rsplit("}", 1)[-1]
                    row_deleted = False
                    if local == "tr":
                        tr_pr = node.find(f"{w_ns}trPr")
                        row_deleted = (tr_pr is not None
                                       and tr_pr.find(f"{w_ns}del") is not None)
                    if local in {"del", "moveFrom"} or row_deleted:
                        for descendant in node.iter():
                            excluded.add(id(descendant))
                        return
                    for child in node:
                        mark(child)

                mark(part_root)
                paragraphs: list[str] = []
                for paragraph in part_root.iter(f"{w_ns}p"):
                    if id(paragraph) in excluded:
                        continue
                    run_text = "".join(
                        str(element.text or "")
                        for element in paragraph.iter(f"{w_ns}t")
                        if id(element) not in excluded)
                    if run_text:
                        paragraphs.append(run_text)
                return paragraphs

            ordered_names = sorted(
                name for name in names
                if name.startswith("word/") and name.endswith(".xml")
                and not name.startswith("word/comments")
                and name not in {"word/people.xml"})
            ordered_names.sort(key=lambda name: (
                name != "word/document.xml",
                0 if name == "word/document.xml" else
                1 if name.startswith("word/header") else
                2 if name.startswith("word/footer") else
                3 if name == "word/footnotes.xml" else
                4 if name == "word/endnotes.xml" else 5,
                name,
            ))
            if "docProps/core.xml" in names:
                try:
                    core_root = SafeET.fromstring(archive.read("docProps/core.xml"))
                    if any((element.text or "").strip() for element in core_root.iter(
                            "{http://purl.org/dc/elements/1.1/}creator")) or any(
                            (element.text or "").strip() for element in core_root.iter(
                                "{http://schemas.openxmlformats.org/package/2006/metadata/core-properties}lastModifiedBy")):
                        author_fields += 1
                except Exception:
                    pass
            if "docProps/app.xml" in names:
                try:
                    app_root = SafeET.fromstring(archive.read("docProps/app.xml"))
                    if any((element.text or "").strip() for element in app_root.iter(
                            "{http://schemas.openxmlformats.org/officeDocument/2006/extended-properties}Company")) or any(
                            (element.text or "").strip() for element in app_root.iter(
                                "{http://schemas.openxmlformats.org/officeDocument/2006/extended-properties}Manager")):
                        author_fields += 1
                except Exception:
                    pass
            for comment_name in sorted(name for name in names
                                       if name == "word/comments.xml"
                                       or name.startswith("word/comments")):
                try:
                    comment_root = SafeET.fromstring(archive.read(comment_name))
                except Exception:
                    continue
                comment_count += sum(
                    1 for element in comment_root.iter()
                    if str(element.tag).endswith("}comment"))
            for name in ordered_names:
                try:
                    root = SafeET.fromstring(archive.read(name))
                except Exception:
                    continue
                if name == "word/document.xml":
                    parts.extend(_docx_document_text_with_anchors(
                        root, archive, names, accepted_paragraph_text))
                else:
                    parts.extend(accepted_paragraph_text(root))
                if name == "word/document.xml":
                    clues["section_structure"] = _docx_section_structure(
                        root, archive, names, accepted_paragraph_text)
                    for element in root.iter():
                        tag = str(element.tag)
                        if tag.endswith("}commentRangeStart"):
                            comment_refs += 1
                        if tag.endswith("}instrText") and element.text and re.search(
                                r"\b(?:TOC|PAGEREF)\b", element.text):
                            toc_field_found = True
                        if tag.endswith("}fldSimple"):
                            instr = element.attrib.get(
                                "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}instr", "")
                            if re.search(r"\b(?:TOC|PAGEREF)\b", instr):
                                toc_field_found = True
                    text = "\n".join(parts)
                    has_toc_field = toc_field_found or (
                        "目录" in text and bool(re.search(r"(?:TOC|PAGEREF)\b", text)))
                    for row in root.iter():
                        if str(row.tag).endswith("}tr"):
                            table_headers.append(any(
                                str(cell.tag).endswith("}tblHeader") for cell in row.iter()
                            ))
                text = archive.read(name).decode("utf-8", errors="ignore")
                revision_count += len(re.findall(r"<w:(?:ins|del|moveFrom|moveTo)\b", text))
                local_image_paths += len(re.findall(
                    r'(?:descr|title)="(?:[A-Za-z]:\\|/home/|/Users/|\\\\|xwechat_files|RWTemp)[^"]*"',
                    text))
                if name.startswith("word/footer") and name.endswith(".xml"):
                    for element in root.iter():
                        tag = str(element.tag)
                        if tag.endswith("}instrText") and element.text and re.search(r"\bPAGE\b", element.text):
                            footer_has_page = True
                        if tag.endswith("}fldSimple"):
                            instr = element.attrib.get(
                                "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}instr", "")
                            if re.search(r"\bPAGE\b", instr):
                                footer_has_page = True
                if name == "word/document.xml":
                    for element in root.iter():
                        if str(element.tag).endswith("}pgNumType"):
                            value = element.attrib.get(
                                "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}start")
                            if value and value.isdigit():
                                page_starts.append(int(value))
            clues.update({
                "comment_count": comment_count,
                "comment_refs": comment_refs,
                "revision_count": revision_count,
                "author_fields": author_fields,
                "local_image_paths": local_image_paths,
                "footer_has_page": footer_has_page,
                "has_toc_field": has_toc_field,
                "page_starts": page_starts,
                "table_rows": len(table_headers),
                "table_header_rows": sum(table_headers),
            })
            from core.services.parsing.docx_pipeline import submission_forensics

            clues["submission_forensics"] = submission_forensics(data)
    except (zipfile.BadZipFile, OSError, ValueError):
        return "", {"ooxml": False}
    return "\n".join(parts), clues

def _read_source(data: bytes | None, text: str | None = None) -> tuple[str, dict[str, Any]]:
    if data:
        parsed_text, clues = _text_from_ooxml(data)
        if parsed_text:
            return parsed_text, clues
    return text or "", {"ooxml": False}

def _anchor(preview_id: str | None, page: int | None, quote: str | None,
            method: str = "l1_text") -> dict[str, Any] | None:
    if not preview_id:
        return None
    return {"preview_id": preview_id, "page": page, "method": method,
            "rects": [], "source_quote": quote, "hint": "体检原件定位"}

def _probe(code: str, status: str, checked: int = 1, hits: int = 0,
           anchors: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {"code": code, "status": status, "checked_count": checked,
            "hit_count": hits, "anchors": anchors or []}

def normalize_commitment(text: str) -> str:
    value = unicodedata.normalize("NFKC", text or "")
    value = re.sub(r"^[\s★▲]*(?:\d+(?:\.\d+)*[.、\s]*)?", "", value)
    value = re.sub(r"\s+", "", value)
    value = re.sub(r"投标人|供应商|乙方", "我方", value)
    return value

def _find_sentence(text: str, needle: str) -> str:
    for part in re.split(r"(?<=[。；;！？\n])", text):
        if needle in part:
            return part.strip()
    return ""

def _target_source(target: dict[str, Any]) -> tuple[str, str, str]:
    ref = target.get("source_ref") or {}
    return (str(ref.get("source_doc_id") or target.get("source_doc_id") or ""),
            str(target.get("preview_id") or ""), str(target.get("display_name") or ""))

def _sentence_for(text: str, needle: str | None = None) -> str:
    if not text:
        return ""
    if needle:
        for line in re.split(r"(?<=[。；;！？\n])", text):
            if needle in line:
                candidate = line.strip()
                # A five-character placeholder or a single symbol is too
                # short for the grounding verifier; keep the surrounding
                # paragraph so the anchor remains useful and verifiable.
                if len(candidate) >= 8:
                    return candidate[:500]
                break
        return ""
    return text.strip()[:500]

def _annotate_finding_sources(findings: list[dict[str, Any]],
                              target_files: list[dict[str, Any]]) -> None:
    """Attach the actual hit file and verbatim excerpt to deterministic findings."""
    tender_targets = [item for item in target_files if item.get("role") == "tender"]
    bid_targets = [item for item in target_files if item.get("role") != "tender"]

    def pick(items: list[dict[str, Any]], needle: str | None = None,
             clues: str | None = None) -> dict[str, Any] | None:
        for item in items:
            if clues and not (item.get("clues") or {}).get(clues):
                continue
            if needle and needle not in str(item.get("text") or ""):
                continue
            if _target_source(item)[0]:
                return item
        return next((item for item in items if _target_source(item)[0]), None)

    for finding in findings:
        rule = str((finding.get("technical_detail") or {}).get("rule") or "")
        bid_target: dict[str, Any] | None = None
        tender_target: dict[str, Any] | None = None
        extra_anchors: list[dict[str, Any]] = []
        needle = ""
        tender_quote: Any = None
        bid_quote: Any = None
        if rule == "DOCX_COMMENTS_NONZERO":
            bid_target = pick(bid_targets, clues="comment_count") or pick(bid_targets)
            needle = "批注"
        elif rule in {"PAGE_OR_TOC_FIELD_DEFECT", "TOC_STATIC_PAGENO_DETECTED",
                       "UNEXPECTED_PAGE_RESTART", "LAYOUT_OR_TABLE_BREAK_DEFECT"}:
            bid_target = pick(bid_targets, clues="ooxml") or pick(bid_targets)
            needle = "目录" if "TOC" in rule else ""
        elif rule == "UNRESOLVED_PLACEHOLDER":
            bid_target = pick(bid_targets, needle="【待补充") or pick(bid_targets, needle="【待填写") or pick(bid_targets)
            needle = "【待补充"
        elif rule == "TENSE_POLLUTION_BASELINE":
            bid_target = pick(bid_targets, needle="将不少于") or pick(bid_targets, needle="将不低于") or pick(bid_targets)
            needle = "将不少于"
        elif rule == "NEGATIVE_COMMITMENT_BREACH":
            for target in bid_targets:
                match = _REAL_NEGATIVE_RE.search(str(target.get("text") or ""))
                if match is not None and _target_source(target)[0]:
                    bid_target = target
                    needle = match.group(0)
                    break
        elif rule == "PURE_SERVICE_TEMPLATE_RESIDUE":
            for candidate in _TEMPLATE_WORDS:
                bid_target = bid_target or pick(bid_targets, needle=candidate)
            bid_target = bid_target or pick(bid_targets)
            needle = "基坑"
        elif rule == "STAR_COMMITMENT_IMPLICIT_DRIFT":
            tender_target = pick(tender_targets, needle="★") or pick(tender_targets)
            tender_quote = (finding.get("technical_detail") or {}).get("tender_quote")
            bid_quote = (finding.get("technical_detail") or {}).get("commitment_quote")
            normalized_commitment = _semantic_norm(str(bid_quote or ""))
            commitment_targets = [
                item for item in bid_targets
                if item.get("role") == "commitment_letter"
                or (normalized_commitment and normalized_commitment in _semantic_norm(
                    str(item.get("text") or "")))
            ]
            bid_target = pick(commitment_targets) or pick(bid_targets, needle="我方") or pick(bid_targets)
        elif rule == "CROSS_DOC_NUMERIC_CONFLICT":
            tender_target = pick(tender_targets)
            bid_target = pick(bid_targets)
            needle = ""
        elif rule == "PROBE_C_SUBJECT_PROJECT":
            fields = (finding.get("technical_detail") or {}).get("fields") or {}
            pair = next((value for value in fields.values() if isinstance(value, dict)), {})
            tender_value, bid_value = str(pair.get("tender") or ""), str(pair.get("bid") or "")
            expected_id = str(pair.get("expected_source_doc_id") or "")
            actual_id = str(pair.get("bid_source_doc_id") or "")
            expected_is_tender = str(pair.get("expected_role") or "tender") == "tender"
            candidates = tender_targets if expected_is_tender else bid_targets
            expected_target = next((target for target in candidates
                                    if expected_id and _target_source(target)[0] == expected_id), None)
            if expected_target is None:
                expected_target = next((target for target in candidates
                                        if tender_value and tender_value in str(target.get("text") or "")), None)
            bid_target = next((target for target in bid_targets
                               if actual_id and _target_source(target)[0] == actual_id), None)
            if bid_target is None:
                bid_target = next((target for target in bid_targets
                                   if bid_value and bid_value in str(target.get("text") or "")), None)
            tender_target = expected_target if expected_is_tender else None
            if tender_target and tender_value:
                finding["tender_quote"] = _sentence_for(str(tender_target.get("text") or ""), tender_value)
            if bid_target and bid_value:
                finding["bid_quote"] = _sentence_for(str(bid_target.get("text") or ""), bid_value)
            if expected_target is not None and not expected_is_tender and tender_value:
                _source, preview_id, _name = _target_source(expected_target)
                quote = _sentence_for(str(expected_target.get("text") or ""), tender_value)
                page = expected_target.get("page")
                extra = _anchor(preview_id or None, int(page) if isinstance(page, int) else None, quote)
                if extra is not None and quote:
                    extra_anchors.append(extra)
        elif rule == "PROBE_D_EMPTY_CHAPTER":
            sections = (finding.get("technical_detail") or {}).get("sections") or []
            first_section = sections[0] if sections else {}
            heading = str(first_section.get("heading") or "")
            source_id = str(first_section.get("source_doc_id") or "")
            bid_target = next((target for target in bid_targets
                               if source_id and _target_source(target)[0] == source_id), None)
            bid_target = bid_target or pick(bid_targets, needle=heading or None)
            needle = heading
        elif rule == "PROBE_E_PEOPLE_FORMAT":
            conflicts = (finding.get("technical_detail") or {}).get("resume_date_conflicts") or []
            name = str((conflicts[0] if conflicts else {}).get("name") or "")
            bid_target = pick(bid_targets, needle=name or None)
            needle = name
            tender_id = str(finding.get("tender_source_doc_id") or "")
            tender_target = next((target for target in tender_targets
                                  if tender_id and _target_source(target)[0] == tender_id), None)
        else:
            continue
        if bid_target is not None:
            source_doc_id, _preview, _name = _target_source(bid_target)
            if source_doc_id:
                finding.setdefault("bid_source_doc_id", source_doc_id)
                finding.setdefault("bid_quote", _sentence_for(str(bid_target.get("text") or ""), needle))
        if tender_target is not None:
            source_doc_id, _preview, _name = _target_source(tender_target)
            if source_doc_id:
                finding.setdefault("tender_source_doc_id", source_doc_id)
                finding.setdefault("tender_quote", _sentence_for(str(tender_target.get("text") or ""), "★"))
        if rule == "STAR_COMMITMENT_IMPLICIT_DRIFT":
            if tender_quote:
                finding["tender_quote"] = str(tender_quote)[:1000]
            if bid_quote:
                finding["bid_quote"] = str(bid_quote)[:1000]
        for side, target in (("bid", bid_target), ("tender", tender_target)):
            if target is None:
                continue
            source_doc_id, preview_id, _name = _target_source(target)
            quote_value = str(finding.get(f"{side}_quote") or "").strip()
            if not source_doc_id or not quote_value:
                continue
            existing = finding.setdefault(f"{side}_anchors", [])
            if not existing:
                page = target.get("page")
                anchor = _anchor(preview_id or None,
                                 int(page) if isinstance(page, int) else None, quote_value[:500])
                if anchor is not None:
                    existing.append(anchor)
        if extra_anchors or finding.get("tender_anchors") or finding.get("bid_anchors"):
            refs = list(finding.get("evidence_refs") or [])
            for anchor in [*extra_anchors, *(finding.get("tender_anchors") or []),
                           *(finding.get("bid_anchors") or [])]:
                if anchor not in refs:
                    refs.append(anchor)
            finding["evidence_refs"] = refs

def _docx_visual_images(data: bytes) -> list[bytes]:
    """Extract images referenced from DOCX story parts in document order."""
    import posixpath
    from defusedxml import ElementTree as SafeET
    r_ns = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    images: list[bytes] = []
    seen: set[str] = set()
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = set(archive.namelist())
        story_parts = ["word/document.xml"]
        story_parts += sorted(name for name in names if name.startswith("word/header") and name.endswith(".xml"))
        story_parts += sorted(name for name in names if name.startswith("word/footer") and name.endswith(".xml"))
        story_parts += [name for name in ("word/footnotes.xml", "word/endnotes.xml") if name in names]
        for part_name in story_parts:
            rels_name = f"word/_rels/{part_name.rsplit('/', 1)[-1]}.rels"
            rel_targets: dict[str, bytes] = {}
            if rels_name in names:
                try:
                    rels_root = SafeET.fromstring(archive.read(rels_name))
                except Exception:
                    rels_root = None
                if rels_root is not None:
                    for rel in rels_root.iter(
                            "{http://schemas.openxmlformats.org/package/2006/relationships}Relationship"):
                        if rel.get("TargetMode", "Internal") != "Internal":
                            continue
                        raw_target = str(rel.get("Target") or "")
                        if raw_target.startswith("/"):
                            resolved = posixpath.normpath(raw_target.lstrip("/"))
                        else:
                            resolved = posixpath.normpath(posixpath.join("word", raw_target))
                        if resolved in names:
                            try:
                                rel_targets[str(rel.get("Id") or "")] = archive.read(resolved)
                            except KeyError:
                                continue
            try:
                root = SafeET.fromstring(archive.read(part_name))
            except Exception:
                continue
            for element in root.iter():
                local = str(element.tag).rsplit("}", 1)[-1]
                rel_id = None
                if local == "blip":
                    rel_id = element.get(f"{r_ns}embed")
                elif local == "imagedata":
                    rel_id = element.get(f"{r_ns}id")
                if not rel_id or rel_id not in rel_targets:
                    continue
                blob = rel_targets[rel_id]
                digest = hashlib.sha256(blob).hexdigest()
                if digest in seen:
                    continue
                seen.add(digest)
                images.append(blob)
    return images

VISUAL_BID_ROLES = frozenset({
    "combined", "technical", "commercial", "commitment_letter", "scan_evidence",
})

_DEFAULT_VISUAL_MAX_IMAGES = 120

_DEFAULT_VISUAL_NON_SENSITIVE_CAP = 20

_DEFAULT_VISUAL_PAGE_BUDGET = 120

_VISUAL_COVERAGE_KEYS = (
    "visual_checked", "visual_total", "visual_cache_hits", "embedded_images_detected",
    "sensitive_images_detected", "unverified_embedded_images", "visual_invocation_ids",
    "decorative_images_skipped", "visual_images_dropped_by_cap", "visual_strategy",
    "sensitive_unverified_images", "non_sensitive_skipped_images",
    "unverified_embedded_image_anchors", "visual_log_ids",
)

_EMBEDDED_ANCHOR_RE = re.compile(r"\[EMBEDDED_IMAGE\b[^\]]*\]")

_ANCHOR_IDX_RE = re.compile(r"idx=(\d+)")

_ANCHOR_SHA_RE = re.compile(r"sha=([0-9a-fA-F]{6,64})")

_ANCHOR_SECTION_RE = re.compile(r'section="([^"]*)"')

_MISSING_ASSERTION_RE = re.compile(
    r"(?:缺失|缺少|未见|仅见目录|仅见标题|仅有标题|未附|未提交|未提供|未包含|没有|无承诺函|"
    r"未盖章|无效投标|未发现|未检出|未找到|不存在|找不到|未能提供|缺页|missing|"
    r"不满足|未响应|无法提供|无法证明|无证明材料|隐性负偏离|弱化|"
    r"无(?:承诺|证明|佐证|盖章|原件|资质|授权|报告)|无原厂授权|无相关内容)", re.IGNORECASE)

_VISUAL_EVIDENCE_MARKER = "【来源：内嵌图片视觉核验 embedded_image_ocr】"

_COMMITMENT_HEADING_RE = re.compile(
    r"^(?:第[一二三四五六七八九十百\d]+[章节篇]|\d+(?:\.\d+){0,4}[、.\s]|★)")

_VISUAL_IMAGE_DEADLINE_SECONDS = 210.0

_VISUAL_RETRYABLE_ERROR_CODES = frozenset({
    "SETTINGS_PROBE_TIMEOUT", "VISION_REQUEST_FAILED", "SETTINGS_UPSTREAM_UNREACHABLE",
})

def parse_review_document(data: bytes, text: str | None = None) -> tuple[str, dict[str, Any]]:
    """Safe OOXML text/clue parser with no external entity resolution."""
    return _read_source(data, text)

def parse_review_document_path(path: Any, text: str | None = None) -> tuple[str, dict[str, Any]]:
    from core.services.parser import parse_review_document_path as _parse_path
    return _parse_path(path, text)

