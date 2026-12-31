from __future__ import annotations

import hashlib
import io
import re
import zipfile
from typing import Any
from core.models import Scope
from .ooxml_extract import VISUAL_BID_ROLES, _DEFAULT_VISUAL_MAX_IMAGES, _DEFAULT_VISUAL_NON_SENSITIVE_CAP, _section_heading_level
from .runtime import ReviewEpochLost

def _env_int(names: tuple[str, ...], default: int, *, minimum: int, maximum: int) -> int:
    import os

    for name in names:
        raw = (os.environ.get(name) or "").strip()
        if not raw:
            continue
        try:
            value = int(raw)
        except ValueError:
            continue
        if value > 0:
            return min(maximum, max(minimum, value))
    return default

def _visual_review_workers() -> int:
    return _env_int(("GAW_REVIEW_VISUAL_CONCURRENCY",), 2, minimum=1, maximum=8)

def _image_zone_tags(text: str) -> list[str]:
    from core.services.parser import embedded_image_zone_tags

    return embedded_image_zone_tags(text)

def _probe_embedded_image(blob: bytes) -> tuple[int, int] | None:
    from core.services.parser import _probe_image_dimensions

    return _probe_image_dimensions(blob)

def _anchor_value(anchor: str, pattern: re.Pattern[str], default: str = "") -> str:
    matched = pattern.search(anchor)
    return matched[1] if matched else default

def _iter_docx_blocks(container: Any):
    """Yield body paragraphs/tables in document order, descending content controls."""
    w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    for child in container:
        if child.tag in {f"{w_ns}p", f"{w_ns}tbl"}:
            yield child
        elif child.tag in {f"{w_ns}sdt", f"{w_ns}sdtContent", f"{w_ns}customXml",
                           f"{w_ns}ins", f"{w_ns}moveTo"}:
            yield from _iter_docx_blocks(child)

def _accepted_block_text(block: Any) -> str:
    w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    excluded: set[int] = set()

    def mark(node: Any) -> None:
        local = str(node.tag).rsplit("}", 1)[-1]
        row_deleted = False
        if local == "tr":
            tr_pr = node.find(f"{w_ns}trPr")
            row_deleted = tr_pr is not None and tr_pr.find(f"{w_ns}del") is not None
        if local in {"del", "moveFrom"} or row_deleted:
            for descendant in node.iter():
                excluded.add(id(descendant))
            return
        for child in node:
            mark(child)

    mark(block)
    parts: list[str] = []
    for paragraph in block.iter(f"{w_ns}p"):
        if id(paragraph) in excluded:
            continue
        run_text = "".join(str(element.text or "") for element in paragraph.iter(f"{w_ns}t")
                           if id(element) not in excluded)
        if run_text:
            parts.append(run_text)
    return "\n".join(parts)

def _docx_embedded_image_records(data: bytes, *, source_doc_id: str,
                                 role: str = "") -> list[dict[str, Any]]:
    """Extract DOCX media in document order with section and zone metadata."""
    import posixpath

    from defusedxml import ElementTree as SafeET

    from core.services.parser import MAX_EMBEDDED_IMAGES, SourceParser

    w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    rel_ns = "{http://schemas.openxmlformats.org/package/2006/relationships}"
    records: list[dict[str, Any]] = []
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = set(archive.namelist())
            if "word/document.xml" not in names:
                return records
            rel_targets: dict[str, str] = {}
            rels_name = "word/_rels/document.xml.rels"
            if rels_name in names:
                try:
                    rels_root = SafeET.fromstring(archive.read(rels_name))
                except Exception:
                    rels_root = None
                if rels_root is not None:
                    for rel in rels_root.iter(f"{rel_ns}Relationship"):
                        if (str(rel.get("TargetMode") or "Internal") != "Internal"
                                or not str(rel.get("Type") or "").endswith("/image")):
                            continue
                        raw_target = str(rel.get("Target") or "")
                        if not raw_target:
                            continue
                        target = (posixpath.normpath(raw_target.lstrip("/"))
                                  if raw_target.startswith("/")
                                  else posixpath.normpath(posixpath.join("word", raw_target)))
                        if target.startswith("../") or target not in names:
                            continue
                        rel_targets[str(rel.get("Id") or "")] = target
            if not rel_targets:
                return records
            try:
                root = SafeET.fromstring(archive.read("word/document.xml"))
            except Exception:
                return records
            body = root.find(f"{w_ns}body")
            if body is None:
                return records
            entries: list[dict[str, Any]] = []
            for block in _iter_docx_blocks(body):
                text = _accepted_block_text(block)
                style = outline = ""
                if block.tag == f"{w_ns}p":
                    style_node = block.find(f"{w_ns}pPr/{w_ns}pStyle")
                    outline_node = block.find(f"{w_ns}pPr/{w_ns}outlineLvl")
                    style = str(style_node.get(f"{w_ns}val") or "") if style_node is not None else ""
                    outline = str(outline_node.get(f"{w_ns}val") or "") if outline_node is not None else ""
                entries.append({"block": block, "text": text, "style": style, "outline": outline})
            section_stack: list[tuple[int, str]] = []
            image_index = 0
            previous_text = ""
            for position, entry in enumerate(entries):
                text = str(entry["text"] or "")
                if entry["block"].tag == f"{w_ns}p" and text.strip():
                    level = _section_heading_level(text, entry["style"], entry["outline"])
                    if level is not None:
                        while section_stack and section_stack[-1][0] >= level:
                            section_stack.pop()
                        section_stack.append((level, text.strip()[:80]))
                section_path = "/".join(title for _level, title in section_stack)
                next_text = (str(entries[position + 1]["text"] or "")
                             if position + 1 < len(entries) else "")
                nearby_heading = section_stack[-1][1] if section_stack else ""
                caption_source = next_text if 0 < len(next_text.strip()) <= 80 else (
                    text.strip().splitlines()[-1][:80] if text.strip() else previous_text[-80:])
                nearby_caption = re.sub(r"\s+", " ", caption_source or "").strip()[:80]
                for rel_id in SourceParser._docx_block_image_rids(entry["block"]):
                    target = rel_targets.get(rel_id)
                    if not target or image_index >= MAX_EMBEDDED_IMAGES:
                        continue
                    try:
                        blob = archive.read(target)
                    except KeyError:
                        continue
                    dimensions = _probe_embedded_image(blob)
                    if dimensions is None:
                        continue
                    image_index += 1
                    zone_tags = _image_zone_tags(" ".join(filter(None, [
                        section_path, nearby_heading, text, previous_text, next_text])))
                    records.append({
                        "source_doc_id": source_doc_id,
                        "source_role": role,
                        "image_index": image_index,
                        "media_path": target,
                        "image_sha256": hashlib.sha256(blob).hexdigest(),
                        "section_path": section_path,
                        "nearby_heading": nearby_heading,
                        "nearby_caption": nearby_caption,
                        "width_px": dimensions[0],
                        "height_px": dimensions[1],
                        "block_index": position + 1,
                        "page_no": None,
                        "is_sensitive_zone": bool(zone_tags),
                        "zone_tags": zone_tags,
                    })
                previous_text = text or previous_text
    except (zipfile.BadZipFile, OSError, ValueError):
        return records
    return records

def _pdf_embedded_image_records(data: bytes, *, source_doc_id: str,
                                role: str = "") -> list[dict[str, Any]]:
    """Extract PDF page raster images with page/section metadata."""
    from core.services.parser import MAX_EMBEDDED_IMAGES

    records: list[dict[str, Any]] = []
    try:
        from core.services.parsing.pdf_utils import PdfReader

        reader = PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted or len(reader.pages) > 5000:
            return records
        section_path = ""
        image_index = 0
        for page_no, page in enumerate(reader.pages, start=1):
            if image_index >= MAX_EMBEDDED_IMAGES:
                break
            try:
                text = page.extract_text() or ""
            except Exception:
                text = ""
            for line in text.splitlines():
                candidate = re.sub(r"\s+", " ", line).strip()
                if candidate and len(candidate) <= 48 and _section_heading_level(candidate) is not None:
                    section_path = candidate[:120]
                    break
            nearby_caption = re.sub(r"\s+", " ", text.strip().splitlines()[-1] if text.strip() else "").strip()[:80]
            try:
                images = list(page.images)
            except Exception:
                images = []
            for image_file in images:
                if image_index >= MAX_EMBEDDED_IMAGES:
                    break
                try:
                    blob = bytes(image_file.data)
                except Exception:
                    continue
                dimensions = _probe_embedded_image(blob)
                if dimensions is None:
                    continue
                image_index += 1
                zone_tags = _image_zone_tags(" ".join(filter(None, [
                    section_path, nearby_caption, text[:600]])))
                records.append({
                    "source_doc_id": source_doc_id,
                    "source_role": role,
                    "image_index": image_index,
                    "media_path": str(getattr(image_file, "name", "") or f"page{page_no}-image"),
                    "image_sha256": hashlib.sha256(blob).hexdigest(),
                    "section_path": section_path or f"第{page_no}页",
                    "nearby_heading": section_path,
                    "nearby_caption": nearby_caption,
                    "width_px": dimensions[0],
                    "height_px": dimensions[1],
                    "block_index": page_no,
                    "page_no": page_no,
                    "is_sensitive_zone": bool(zone_tags),
                    "zone_tags": zone_tags,
                })
    except Exception:
        return records
    return records

def _embedded_image_groups(images: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group anchors by sha while preserving first-appearance order."""
    groups: dict[str, dict[str, Any]] = {}
    for record in images:
        sha = str(record.get("image_sha256") or "")
        if not sha:
            continue
        group = groups.get(sha)
        if group is None:
            group = dict(record)
            group["occurrences"] = 0
            group["image_indexes"] = []
            group["zone_tags"] = list(record.get("zone_tags") or [])
            group["sections"] = []
            groups[sha] = group
        group["occurrences"] = int(group["occurrences"]) + 1
        group["image_indexes"].append(int(record.get("image_index") or 0))
        merged_tags = set(group["zone_tags"]) | set(record.get("zone_tags") or [])
        group["zone_tags"] = [tag for tag in ("star_clause", "commitment_letter",
                                               "manufacturer_auth", "qualification_cert",
                                               "tax_social_credit", "signature_seal",
                                               "product_screenshot") if tag in merged_tags]
        if record.get("is_sensitive_zone"):
            group["is_sensitive_zone"] = True
        section = str(record.get("section_path") or "")
        if section and section not in group["sections"]:
            group["sections"].append(section)
    return list(groups.values())

def _group_is_decorative(group: dict[str, Any]) -> bool:
    if group.get("is_sensitive_zone") or group.get("zone_tags"):
        return False
    if (int(group.get("width_px") or 0) < 120
            and int(group.get("height_px") or 0) < 120):
        return True
    return int(group.get("occurrences") or 0) > 3

def select_embedded_images_for_vision(
    images: list[dict[str, Any]], *,
    strategy: str | None = None,
    max_images: int | None = None,
    non_sensitive_cap: int | None = None,
) -> dict[str, Any]:
    """Choose which unique embedded images need a vision reading.

    ``sensitive_first`` (default) always includes 100% of P0 proof-zone images
    (承诺函/授权/证书/截图/签章/完税社保) plus a bounded number of other large
    images; ``all`` keeps every non-decorative image.  Repeated headers/logos and
    tiny icons are dropped unless they sit inside a sensitive zone.
    """
    resolved_strategy = (strategy or "").strip().lower()
    if resolved_strategy not in {"sensitive_first", "all"}:
        import os
        resolved_strategy = (os.environ.get("GAW_REVIEW_VISUAL_STRATEGY") or "sensitive_first").strip().lower()
        if resolved_strategy not in {"sensitive_first", "all"}:
            resolved_strategy = "sensitive_first"
    limit = max_images or _env_int(
        ("GAW_REVIEW_VISUAL_MAX_IMAGES",), _DEFAULT_VISUAL_MAX_IMAGES, minimum=1, maximum=1000)
    non_sensitive_limit = (non_sensitive_cap if non_sensitive_cap is not None else _env_int(
        ("GAW_REVIEW_VISUAL_NON_SENSITIVE_CAP",), _DEFAULT_VISUAL_NON_SENSITIVE_CAP,
        minimum=0, maximum=1000))
    groups = _embedded_image_groups(images)
    sensitive: list[dict[str, Any]] = []
    others: list[dict[str, Any]] = []
    decorative: list[dict[str, Any]] = []
    for group in groups:
        if _group_is_decorative(group):
            decorative.append(group)
        elif group.get("is_sensitive_zone") or group.get("zone_tags"):
            sensitive.append(group)
        else:
            others.append(group)
    if resolved_strategy == "all":
        selected = [*sensitive, *others][:limit]
        for group in selected:
            group["selection_reason"] = "all"
    else:
        selected = list(sensitive[:limit])
        remaining = max(0, limit - len(selected))
        selected.extend(others[:min(remaining, non_sensitive_limit)])
        for group in selected:
            group["selection_reason"] = ("sensitive_zone"
                                         if group.get("is_sensitive_zone") or group.get("zone_tags")
                                         else "non_sensitive")
    for group in selected:
        indexes = [value for value in group.get("image_indexes") or [] if value]
        group["image_anchors"] = [f"image{value}" for value in indexes[:20]]
    return {
        "selected": selected,
        "strategy": resolved_strategy,
        "max_images": limit,
        "non_sensitive_cap": non_sensitive_limit,
        "detected": len(images),
        "unique_images": len(groups),
        "sensitive_detected": len(sensitive),
        "decorative_skipped": len(decorative),
        "dropped_by_cap": max(0, len(groups) - len(decorative) - len(selected)),
    }

def _load_embedded_image_documents(runtime: Any, target_files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Read original bytes one bid document at a time and extract its images."""
    records: list[dict[str, Any]] = []
    if runtime is None:
        return records
    from core.services.document.outline_state import (
        read_registered_source_bytes, registered_source_work_size)

    for target in target_files:
        role = str(target.get("role") or "")
        if role not in VISUAL_BID_ROLES or role == "scan_evidence":
            continue
        ref = target.get("source_ref") or {}
        source_doc_id = str(ref.get("source_doc_id") or target.get("source_doc_id") or "")
        if not source_doc_id:
            continue
        try:
            with runtime.service.repo.open(runtime.scope, runtime.actor) as (paths, conn, _repo):
                size = registered_source_work_size(conn, paths, runtime.scope, source_doc_id)
                if size is not None and size > 64 * 1024 * 1024:
                    continue
                original = read_registered_source_bytes(conn, paths, runtime.scope, source_doc_id)
        except Exception:
            continue
        if not original:
            continue
        if original.startswith(b"PK\x03\x04"):
            records.extend(_docx_embedded_image_records(
                original, source_doc_id=source_doc_id, role=role))
        elif original.startswith(b"%PDF-"):
            records.extend(_pdf_embedded_image_records(
                original, source_doc_id=source_doc_id, role=role))
    return records

def _normalized_selected_images(
    runtime: Any, selected: list[dict[str, Any]], *, budget_bytes: int = 512 * 1024 * 1024,
) -> dict[str, bytes]:
    """Rasterize only the policy-selected images, one source document at a time."""
    blobs: dict[str, bytes] = {}
    if runtime is None or not selected:
        return blobs
    from core.security import media_sandbox
    from core.services.document.outline_state import read_registered_source_bytes

    by_doc: dict[str, list[dict[str, Any]]] = {}
    for record in selected:
        source_doc_id = str(record.get("source_doc_id") or "")
        if source_doc_id and record.get("media_path") and record.get("image_sha256"):
            by_doc.setdefault(source_doc_id, []).append(record)
    for source_doc_id, records in by_doc.items():
        try:
            with runtime.service.repo.open(runtime.scope, runtime.actor) as (paths, conn, _repo):
                original = read_registered_source_bytes(conn, paths, runtime.scope, source_doc_id)
        except Exception:
            continue
        if not original:
            continue
        pending = {str(record["image_sha256"]): record for record in records}
        if original.startswith(b"PK\x03\x04"):
            try:
                with zipfile.ZipFile(io.BytesIO(original)) as archive:
                    for sha, record in list(pending.items()):
                        if sum(len(item) for item in blobs.values()) >= budget_bytes:
                            return blobs
                        try:
                            raw = archive.read(str(record["media_path"]))
                        except (KeyError, OSError, zipfile.BadZipFile):
                            continue
                        try:
                            blobs[sha] = bytes(media_sandbox.normalize_image(raw))
                            pending.pop(sha, None)
                        except Exception:
                            continue
            except (zipfile.BadZipFile, OSError):
                continue
        elif original.startswith(b"%PDF-"):
            try:
                from core.services.parsing.pdf_utils import PdfReader

                reader = PdfReader(io.BytesIO(original), strict=False)
                for page_no, page in enumerate(reader.pages, start=1):
                    if not pending:
                        break
                    wanted_pages = {int(record.get("page_no") or 0) for record in pending.values()}
                    if page_no not in wanted_pages and None not in {
                            record.get("page_no") for record in pending.values()}:
                        continue
                    try:
                        images = list(page.images)
                    except Exception:
                        continue
                    for image_file in images:
                        if not pending or sum(len(item) for item in blobs.values()) >= budget_bytes:
                            return blobs
                        try:
                            raw = bytes(image_file.data)
                        except Exception:
                            continue
                        sha = hashlib.sha256(raw).hexdigest()
                        if sha not in pending:
                            continue
                        try:
                            blobs[sha] = bytes(media_sandbox.normalize_image(raw))
                            pending.pop(sha, None)
                        except Exception:
                            continue
            except Exception:
                continue
    return blobs

def _visual_cache_key(scope: Scope, *, provider_id: str, model_id: str,
                      image_sha256: str, zone_tags: list[str], nearby_heading: str,
                      prompt_override_sha12: str = "") -> str:
    from core.services.workbench.result_cache import cache_key, text_sha

    context_fp = text_sha(f"{','.join(sorted(zone_tags))}|{str(nearby_heading or '')[:80]}")
    return cache_key(
        namespace="visual_image", scope=scope, provider_id=provider_id, model_id=model_id,
        thinking="none", schema_version="visual_image_v2", prompt_version="review-visual-v2",
        prompt_override_sha12=prompt_override_sha12, context_fp=context_fp,
        input_sha256=image_sha256,
    )

def _lease_current(runtime: Any) -> bool:
    checker = getattr(runtime, "lease_current", None)
    if callable(checker) and not checker():
        raise ReviewEpochLost("review task lease expired before embedded image vision")
    return True

def _visual_payload(value: Any) -> dict[str, Any]:
    """Dump a real Pydantic visual result or a test double with the same fields."""
    dumper = getattr(value, "model_dump", None)
    if callable(dumper):
        dumped = dumper(mode="json")
        return dict(dumped) if isinstance(dumped, dict) else {}
    fields = ("image_id", "document_kind", "summary_text", "issuer_entity",
              "has_official_seal", "seal_text", "issue_date", "readability",
              "fields", "confidence", "notes")
    payload: dict[str, Any] = {}
    for key in fields:
        if hasattr(value, key):
            payload[key] = getattr(value, key)
    raw_fields = payload.get("fields")
    if isinstance(raw_fields, list):
        payload["fields"] = [
            item.model_dump(mode="json") if callable(getattr(item, "model_dump", None)) else {
                key: getattr(item, key) for key in ("check", "readability", "verdict", "observed", "bbox")
                if hasattr(item, key)
            }
            for item in raw_fields
        ]
    return payload

_EXPLICIT_IMG_IDX_RE = re.compile(r"(?:idx\s*=\s*|image\s*)(\d+(?:\s*[/、,，]\s*\d+)*)", re.I)

_PENDING_VISUAL_MENTION_RE = re.compile(
    r"待视觉核验|未完成视觉核验|视觉核验未开启|图内文字未(?:被)?读取|未经视觉(?:识别|核验)|"
    r"无法确认是否含.{0,12}(?:授权|承诺|公章|签章|检测|报告|资质|证明)")

