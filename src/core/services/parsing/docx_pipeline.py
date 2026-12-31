"""Internal DOCX/PDF parse + media audit helpers used by the thin DocumentHub facade."""

from __future__ import annotations

import hashlib
import io
import re
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import replace
from typing import Any

from core.services.parsing.artifacts import EvidenceIndexWriter, PageReportBuilder
from core.services.parsing.docx_numbering import DocxNumberingResolver
from core.services.parsing.docx_revisions import extract_docx_with_revisions
from core.services.parsing.table_html import (
    inherit_consecutive_docx_headers,
    sanitize_table_html,
)
from core.services.parsing.template_audit import extract_template_slots

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def _docx_parts_from_sanitized(sanitized: bytes) -> dict[str, Any]:
    parts: dict[str, Any] = {"document_xml": b"", "numbering": None, "styles": None}
    with zipfile.ZipFile(io.BytesIO(sanitized)) as archive:
        names = set(archive.namelist())
        if "word/document.xml" in names:
            parts["document_xml"] = archive.read("word/document.xml")
        if "word/numbering.xml" in names:
            parts["numbering"] = archive.read("word/numbering.xml")
        if "word/styles.xml" in names:
            parts["styles"] = archive.read("word/styles.xml")
    return parts


def _numbering_map(document_xml: bytes, numbering: bytes | None, styles: bytes | None) -> dict[int, str]:
    resolver = DocxNumberingResolver(numbering, styles)
    root = ET.fromstring(document_xml)
    result: dict[int, str] = {}
    p_index = 0
    for node in root.iter():
        if not node.tag.endswith("}p"):
            continue
        p_index += 1
        num_id, ilvl, style_id = "", 0, ""
        for child in node.iter():
            tag = child.tag.rsplit("}", 1)[-1]
            if tag == "pStyle":
                style_id = child.attrib.get(f"{{{W_NS}}}val") or ""
            elif tag == "numId":
                num_id = child.attrib.get(f"{{{W_NS}}}val") or ""
            elif tag == "ilvl":
                try:
                    ilvl = int(child.attrib.get(f"{{{W_NS}}}val") or "0")
                except ValueError:
                    ilvl = 0
        if num_id or style_id:
            prefix = resolver.next_prefix(num_id, ilvl, style_id=style_id)
            if prefix:
                result[p_index] = prefix
    return result


def _table_html_for(headers: tuple[str, ...], rows: tuple[Any, ...]) -> str:
    pieces = []
    if headers:
        pieces.append("<tr>" + "".join(f"<th>{_escape(c)}</th>" for c in headers) + "</tr>")
    for row in rows:
        cells = row[2] if isinstance(row, tuple) and len(row) >= 3 and isinstance(row[2], (list, tuple)) else row
        pieces.append("<tr>" + "".join(f"<td>{_escape(c)}</td>" for c in cells) + "</tr>")
    return sanitize_table_html("<table><tbody>" + "".join(pieces) + "</tbody></table>")


def _escape(value: Any) -> str:
    import html

    return html.escape(str(value or ""), quote=False)


def parse_docx_document(
    data: bytes,
    *,
    source_doc_id: str = "",
    parser_policy: str = "auto_hybrid",
    doc_cls: Any = None,
    structured_cls: Any = None,
) -> Any:
    from core.services.parser import SourceParser
    from core.services.parsing.hub import CanonicalDocument

    parser = SourceParser()
    sanitized, removed = parser.sanitize_word_ooxml(data)
    removed_set = set(removed)
    warnings: list[str] = []
    if {"ole_object", "embedded_active"} & removed_set:
        warnings.append("OLE_OBJECTS_SKIPPED")
    if "external_link" in removed_set:
        warnings.append("EXTERNAL_HYPERLINK_IGNORED")
    meta = _docx_parts_from_sanitized(sanitized)
    from core.services.parser_projection import project_docx_blocks

    blocks, issues = project_docx_blocks(
        parser,
        sanitized,
        max_expanded_bytes=parser.max_expanded_bytes,
        allow_external_hyperlinks=True,
    )
    accepted, ledger = extract_docx_with_revisions(meta["document_xml"], "accepted")
    numbers = _numbering_map(meta["document_xml"], meta["numbering"], meta["styles"])
    p_index = 0
    updated = []
    for block in blocks:
        block = replace(block, parser_engine="source_parser", element_type=block.kind)
        if block.kind in {"paragraph", "heading"}:
            p_index += 1
            prefix = numbers.get(p_index, "")
            if prefix:
                block = replace(
                    block,
                    heading_path=(
                        f"{prefix} {block.text}".strip() if block.kind == "heading" else block.heading_path or prefix
                    ),
                )
        elif block.kind == "table":
            html_table = _table_html_for(block.headers, block.rows)
            block = replace(block, table_html=html_table)
        updated.append(block)
    updated = inherit_consecutive_docx_headers(updated)
    final_blocks = []
    for block in updated:
        if block.kind == "table":
            block = replace(block, table_html=_table_html_for(block.headers, block.rows))
        final_blocks.append(block)
    sha = _sha(data)
    evidence = EvidenceIndexWriter(
        source_doc_id=source_doc_id or "DOC-DOCX",
        source_sha256=sha,
        page_count=1,
        parser_policy=parser_policy,
        coord_space="docx_block_order",
    )
    for block in final_blocks:
        evidence.add_element(
            page_no=1,
            element_type=block.kind,
            parser_engine="source_parser",
            heading_path=getattr(block, "heading_path", ""),
            text=block.text,
            extra={
                "locator": block.locator,
                "table_index": block.table_index,
                "inherited_header_from": getattr(block, "inherited_header_from", ""),
            },
        )
    report = PageReportBuilder()
    report.add_page(
        1,
        "native_text",
        "source_parser",
        default_from="native",
        char_count=sum(len(b.text) for b in final_blocks),
        table_count=sum(1 for b in final_blocks if b.kind == "table"),
        status="ok",
        needs_human_review=False,
        warnings=warnings,
    )
    manifest = media_manifest(sanitized)
    doc = CanonicalDocument(
        source_doc_id=source_doc_id or "DOC-DOCX",
        source_sha256=sha,
        page_count=1,
        parser_policy=parser_policy,
        structured_blocks=list(final_blocks),
        evidence_index=evidence.build(),
        page_report=report.build(),
        media_dedup_manifest=manifest,
        revision_ledger=[span.to_dict() for span in ledger],
        template_slots=extract_template_slots(final_blocks),
        warnings=warnings,
        source_bytes=sanitized,
    )
    return doc


def media_manifest(data: bytes) -> dict[str, Any]:
    """SHA/MD5 dedup manifest for word/media/* and DrawingML a:srcRect crop crop metadata."""
    per_media: list[dict[str, Any]] = []
    by_hash: dict[str, dict[str, Any]] = {}
    src_rects: list[dict[str, Any]] = []
    total_refs = 0
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = set(archive.namelist())
        media = sorted(n for n in names if n.casefold().startswith("word/media/"))
        for name in media:
            blob = archive.read(name)
            sha, md5 = _sha(blob), _md5(blob)
            item = by_hash.setdefault(sha, {"sha256": sha, "md5": md5, "names": [], "size": len(blob)})
            item["names"].append(name)
        rels = (
            archive.read("word/_rels/document.xml.rels").decode("utf-8", "ignore")
            if "word/_rels/document.xml.rels" in names
            else ""
        )
        rid_map: dict[str, str] = {}
        for m in re.finditer(r'<Relationship\b[^>]*Id="([^"]+)"[^>]*Target="([^"]+)"', rels):
            target = m.group(2).lstrip("/")
            rid_map[m.group(1)] = target if target.startswith("word/") else f"word/{target}"
        doc_xml = archive.read("word/document.xml").decode("utf-8", "ignore") if "word/document.xml" in names else ""
        refs: list[str] = []
        for m in re.finditer(r'r:embed="([^"]+)"', doc_xml):
            total_refs += 1
            target = rid_map.get(m.group(1))
            if target:
                refs.append(target)
        for m in re.finditer(r"<a:srcRect\b[^>]*/>", doc_xml):
            attrs = dict(re.findall(r'(\w+)="([^"]*)"', m.group(0)))
            if any(int(v or 0) != 0 for v in attrs.values() if str(v).lstrip("-").isdigit()):
                src_rects.append(
                    {
                        "attrs": attrs,
                        "raw": m.group(0),
                        "prefer_original": True,
                        "reason": "a_srcRect_crop_original_priority",
                    }
                )
    for ref in refs:
        match = next((item for item in by_hash.values() if ref in item["names"]), None)
        if match:
            match.setdefault("ref_count", 0)
            match["ref_count"] += 1
    unique = len(by_hash)
    per_media = list(by_hash.values())
    high_freq = [item["sha256"] for item in per_media if item.get("ref_count", 0) >= 4]
    return {
        "unique_count": unique,
        "total_ref_count": total_refs,
        "dedup_saved_count": max(0, total_refs - unique),
        "shared_clause_refs": [
            {"sha256": h, "ref_count": next((i.get("ref_count", 0) for i in per_media if i["sha256"] == h), 0)}
            for h in high_freq
        ],
        "per_media_refs": per_media,
        "decorative_logo_hashes": high_freq,
        "src_rects": src_rects,
    }


_SUBMISSION_RULES = ("IMAGE_CLIPPING", "OLE_EMBEDDING", "TRACKED_CHANGES_OR_COMMENTS",
                     "EXTERNAL_LINK_OR_IMAGE", "MISSING_VISUAL_CHECK")


def _xml_local(value: Any) -> str:
    return str(value or "").rsplit("}", 1)[-1]


def _xml_attr(element: Any, name: str) -> str:
    for key, value in element.attrib.items():
        if _xml_local(key) == name:
            return str(value or "")
    return ""


def _clip_abnormal(attrs: dict[str, str]) -> bool:
    values: dict[str, int] = {}
    for key in ("l", "t", "r", "b"):
        raw = str(attrs.get(key, "") or "")
        try:
            values[key] = int(raw) if raw else 0
        except ValueError:
            return True
    nums = [values["l"], values["t"], values["r"], values["b"]]
    return (any(num < 0 or num > 100_000 for num in nums)
            or values["l"] + values["r"] >= 100_000 or values["t"] + values["b"] >= 100_000
            or any(num >= 50_000 for num in nums) or sum(nums) >= 60_000)


def submission_forensics(data: bytes, *, visual_verified: bool = False) -> dict[str, Any]:
    """Shared DOCX submission-forensics signals with exact part and locator."""
    import posixpath

    from defusedxml import ElementTree as SafeET
    from defusedxml.common import DefusedXmlException

    signals: list[dict[str, Any]] = []
    assets: list[dict[str, str]] = []
    counts = {key: 0 for key in ("revision_count", "comment_count", "image_count",
                                 "embedded_object_count", "external_link_count", "clipping_count")}
    if not data or not zipfile.is_zipfile(io.BytesIO(data)):
        return {"signals": signals, "image_count": 0, "embedded_object_count": 0,
                "visual_assets": assets, "has_visual_assets": False,
                "visual_verified": bool(visual_verified), "counts": counts, "verdict": "pass"}
    try:
        manifest = media_manifest(data)
    except (zipfile.BadZipFile, KeyError, OSError, ValueError, ET.ParseError):
        manifest = {}
    removed: list[str] = []
    try:
        from core.services.parser import SourceParser
        _, removed = SourceParser.sanitize_word_ooxml(data)
    except Exception as exc:  # malformed packages still get best-effort structural reads
        _ = exc

    def resolve(source_part: str, target: str) -> str:
        value = str(target or "").replace("\\", "/")
        if not value:
            return ""
        joined = value.lstrip("/") if value.startswith("/") else posixpath.join(posixpath.dirname(source_part), value)
        return posixpath.normpath(joined)

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = sorted({name for name in archive.namelist()
                            if name and not name.endswith("/") and not name.startswith(("/", "../"))
                            and "/../" not in name})

            def read_xml(name: str) -> Any:
                try:
                    return SafeET.fromstring(archive.read(name))
                except (ET.ParseError, DefusedXmlException, ValueError, KeyError, zipfile.BadZipFile):
                    return None

            roots = {name: read_xml(name) for name in names
                     if name.startswith("word/") and name.casefold().endswith(".xml")}
            rel_maps: dict[str, dict[str, dict[str, str]]] = {}
            for name in names:
                if not name.casefold().endswith(".rels"):
                    continue
                root = read_xml(name)
                rels: dict[str, dict[str, str]] = {}
                for rel in (root.iter() if root is not None else ()):
                    if _xml_local(rel.tag) != "Relationship":
                        continue
                    rid, target, mode, kind = (_xml_attr(rel, key) for key in ("Id", "Target", "TargetMode", "Type"))
                    rels[rid] = {"target": target, "mode": mode, "type": kind, "part": name}
                    if mode.casefold() == "external" or re.match(
                            r"^(?:https?|file|ftp|mailto):|^\\\\|^[A-Za-z]:[\\/]", target, re.I):
                        counts["external_link_count"] += 1
                        short = kind.rsplit("/", 1)[-1] or "relationship"
                        signals.append({
                            "rule": "EXTERNAL_LINK_OR_IMAGE", "part": name, "blocking": True,
                            "locator": f"Relationship[@Id='{rid}'] TargetMode='{mode or 'External'}' -> {target}",
                            "detail": f"外部关系 {short} 指向 {target}", "target": target,
                            "relationship_id": rid, "relationship_type": kind,
                            "external_image": short == "image" or bool(re.search(
                                r"\.(?:png|jpe?g|gif|bmp|svg|webp|emf|wmf)$", target, re.I))})
                rel_maps[name] = rels

            def rels_for(part_name: str) -> dict[str, dict[str, str]]:
                base, slash, leaf = part_name.rpartition("/")
                rel_name = f"{base}/_rels/{leaf}.rels" if slash else f"_rels/{part_name}.rels"
                return rel_maps.get(rel_name, {})

            comment_refs: list[dict[str, str]] = []
            comment_ids: set[str] = set()
            ole_parts: set[str] = set()
            for name in sorted(roots, key=lambda item: (item != "word/document.xml", item)):
                root = roots[name]
                if root is None:
                    continue
                is_comments = name == "word/comments.xml" or name.startswith("word/comments")
                seen = {"rev": 0, "comment": 0, "ole": 0, "img": 0, "clip": 0}
                for element in root.iter():
                    local = _xml_local(element.tag)
                    if local in {"ins", "del", "moveFrom", "moveTo"} or local.endswith("Change"):
                        seen["rev"] += 1
                        counts["revision_count"] += 1
                        cid, author = _xml_attr(element, "id"), _xml_attr(element, "author")
                        loc = (f"w:{local}[{seen['rev']}]" + (f" w:id='{cid}'" if cid else "")
                               + (f" w:author='{author}'" if author else ""))
                        signals.append({"rule": "TRACKED_CHANGES_OR_COMMENTS", "part": name, "locator": loc,
                                        "detail": f"未清理修订 w:{local} (id={cid or '-'})", "blocking": True,
                                        "change_type": local, "change_id": cid})
                    elif local == "comment" and is_comments:
                        seen["comment"] += 1
                        counts["comment_count"] += 1
                        cid, author = _xml_attr(element, "id"), _xml_attr(element, "author")
                        if cid:
                            comment_ids.add(cid)
                        text = "".join(str(child.text or "") for child in element.iter()
                                       if _xml_local(child.tag) in {"t", "delText"}).strip()
                        loc = (f"w:comment[{seen['comment']}]" + (f" w:id='{cid}'" if cid else "")
                               + (f" w:author='{author}'" if author else ""))
                        signals.append({"rule": "TRACKED_CHANGES_OR_COMMENTS", "part": name, "locator": loc,
                                        "detail": f"未清理批注: {text[:120]}", "blocking": True,
                                        "comment_id": cid, "author": author})
                    elif local in {"commentRangeStart", "commentReference"}:
                        cid = _xml_attr(element, "id")
                        if cid:
                            comment_refs.append({"part": name, "locator": f"w:{local}[@w:id='{cid}']",
                                                 "comment_id": cid})
                    elif local == "OLEObject" or (local == "object" and not any(
                            _xml_local(child.tag) == "OLEObject" for child in element.iter())):
                        seen["ole"] += 1
                        counts["embedded_object_count"] += 1
                        rid = _xml_attr(element, "id")
                        rel = rels_for(name).get(rid, {})
                        target_part = resolve(name, rel.get("target", "")) if rel else ""
                        if target_part:
                            ole_parts.add(target_part)
                        tag = f"o:OLEObject[{seen['ole']}]" if local == "OLEObject" else f"w:object[{seen['ole']}]"
                        loc = (tag + (f" r:id='{rid}'" if rid else "") + (f" -> {target_part}" if target_part else ""))
                        signals.append({"rule": "OLE_EMBEDDING", "part": name, "locator": loc, "blocking": True,
                                        "detail": f"OLE 嵌入对象 {target_part or rel.get('target') or ''}".strip(),
                                        "target_part": target_part, "prog_id": _xml_attr(element, "ProgID")})
                    elif local in {"blip", "imagedata"}:
                        ref = (_xml_attr(element, "embed") or _xml_attr(element, "link")
                               or _xml_attr(element, "id"))
                        if not ref:
                            continue
                        seen["img"] += 1
                        rel = rels_for(name).get(ref, {})
                        target_part = resolve(name, rel.get("target", "")) if rel else ""
                        loc = f"{local}[{seen['img']}] ref='{ref}'" + (f" -> {target_part}" if target_part else "")
                        assets.append({"part": name, "locator": loc, "target_part": target_part})
                    elif local == "srcRect":
                        seen["clip"] += 1
                        attrs = {key: _xml_attr(element, key) for key in ("l", "t", "r", "b")
                                 if _xml_attr(element, key) != ""}
                        if _clip_abnormal(attrs):
                            counts["clipping_count"] += 1
                            loc = f"a:srcRect[{seen['clip']}] " + " ".join(
                                f"{key}={attrs.get(key, '0')}" for key in ("l", "t", "r", "b"))
                            signals.append({"rule": "IMAGE_CLIPPING", "part": name, "locator": loc,
                                            "detail": f"图片裁切异常或越界: {attrs}", "blocking": True,
                                            "attrs": attrs})
            for ref in comment_refs:
                cid = ref["comment_id"]
                if cid in comment_ids or any(item.get("comment_id") == cid for item in signals):
                    continue
                counts["comment_count"] += 1
                comment_ids.add(cid)
                signals.append({"rule": "TRACKED_CHANGES_OR_COMMENTS", "part": ref["part"],
                                "locator": ref["locator"], "blocking": True, "comment_id": cid,
                                "detail": f"未清理批注引用 comment_id={cid}"})
            for name in names:
                if name.casefold().startswith("word/embeddings/") and name not in ole_parts:
                    counts["embedded_object_count"] += 1
                    signals.append({"rule": "OLE_EMBEDDING", "part": name, "locator": f"package:{name}",
                                    "detail": f"包内嵌入对象部件 {name}", "blocking": True, "target_part": name})
            if "ole_object" in removed and not any(item["rule"] == "OLE_EMBEDDING" for item in signals):
                counts["embedded_object_count"] += 1
                signals.append({"rule": "OLE_EMBEDDING", "part": "word/document.xml",
                                "locator": "sanitize_word_ooxml:ole_object", "blocking": True,
                                "detail": "解析净化层检出 OLE 嵌入对象"})
            if "external_link" in removed and not any(item["rule"] == "EXTERNAL_LINK_OR_IMAGE" for item in signals):
                counts["external_link_count"] += 1
                signals.append({"rule": "EXTERNAL_LINK_OR_IMAGE", "part": "word/_rels/document.xml.rels",
                                "locator": "sanitize_word_ooxml:external_link", "blocking": True,
                                "detail": "解析净化层检出外部链接关系"})
            for index, rect in enumerate(manifest.get("src_rects") or [], 1):
                attrs = {str(key): str(value) for key, value in dict(rect.get("attrs") or {}).items()}
                if _clip_abnormal(attrs) and counts["clipping_count"] == 0:
                    counts["clipping_count"] += 1
                    signals.append({"rule": "IMAGE_CLIPPING", "part": "word/document.xml", "blocking": True,
                                    "locator": f"a:srcRect[manifest:{index}] {dict(rect.get('attrs') or {})}",
                                    "detail": "媒体清单检出图片裁切异常", "attrs": attrs})
    except (zipfile.BadZipFile, KeyError, OSError, ValueError, ET.ParseError) as exc:
        _ = exc
    counts["image_count"] = len(assets)
    has_visual = bool(assets) or counts["embedded_object_count"] > 0
    if has_visual and not visual_verified:
        if assets:
            first = assets[0]
            part = first["part"]
            locator = f"{first['locator']} (图片 {len(assets)} 张，嵌入对象 {counts['embedded_object_count']} 个)"
        else:
            ole = next((item for item in signals if item["rule"] == "OLE_EMBEDDING"), None)
            part = ole["part"] if ole else "word/document.xml"
            locator = (f"{ole['locator']} (嵌入对象 {counts['embedded_object_count']} 个)"
                       if ole else "document.xml embedded objects")
        signals.append({"rule": "MISSING_VISUAL_CHECK", "part": part, "locator": locator, "blocking": False,
                        "detail": f"文档含 {len(assets)} 张图片、{counts['embedded_object_count']} 个嵌入对象，但未提供视觉渲染回看证据",
                        "asset_count": len(assets), "embedded_object_count": counts["embedded_object_count"],
                        "assets": assets[:20]})
    order = {rule: index for index, rule in enumerate(_SUBMISSION_RULES)}
    signals.sort(key=lambda item: order.get(item["rule"], 99))
    blocked = any(bool(item.get("blocking")) for item in signals)
    missing_visual = any(item["rule"] == "MISSING_VISUAL_CHECK" for item in signals)
    verdict = "blocked" if blocked else ("unverified" if missing_visual else "pass")
    return {"signals": signals, "image_count": len(assets),
            "embedded_object_count": int(counts["embedded_object_count"]), "visual_assets": assets[:20],
            "has_visual_assets": has_visual, "visual_verified": bool(visual_verified),
            "counts": counts, "verdict": verdict}
