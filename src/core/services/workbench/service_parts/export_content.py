"""Pure export content helpers split from the workbench service facade (S2.01)."""

from __future__ import annotations

import re
from typing import Any

from core.errors import InvalidInputError
from core.models import ActorContext, Scope
from core.services.workbench.repository import json_load

def _append_composition_images(
    core, conn, scope: Scope, actor: ActorContext, data: bytes, *, target_kind: str, target_id: str, revision: int
) -> bytes:
    row = conn.execute(
        "SELECT composition_json,blocks_json FROM editor_documents WHERE project_id=? AND lot_id=? "
        "AND target_kind=? AND target_id=? AND revision=? LIMIT 1",
        (scope.project_id, scope.lot_id, target_kind, target_id, revision),
    ).fetchone()
    if row is None:
        return data
    composition = json_load(row["composition_json"], {}) or {}
    blocks = json_load(row["blocks_json"], []) or []
    bindings = [
        item
        for item in (composition.get("bindings", []) if isinstance(composition, dict) else [])
        if isinstance(item, dict) and item.get("pages")
    ]
    if not bindings:
        return data
    import io
    from docx import Document
    from docx.oxml.ns import qn
    from docx.shared import Cm

    document = Document(io.BytesIO(data))
    block_order = [
        block for block in blocks if isinstance(block, dict) and block.get("kind") in {"heading", "paragraph"}
    ]
    paragraph_by_block = {
        str(block.get("block_id")): document.paragraphs[index]
        for index, block in enumerate(block_order)
        if index < len(document.paragraphs)
    }
    table_elements = list(document.element.body.iter(qn("w:tbl")))
    table_ids: list[str] = []
    for block in blocks:
        if isinstance(block, dict) and block.get("kind") == "table_cell":
            table_id = str(block.get("table_id") or "")
            if table_id and table_id not in table_ids:
                table_ids.append(table_id)
    table_by_id = {
        table_id: table_elements[index] for index, table_id in enumerate(table_ids) if index < len(table_elements)
    }
    for binding in bindings:
        anchor_id = str(binding.get("after_block_id") or "")
        anchor = paragraph_by_block.get(anchor_id)
        anchor_element = anchor._p if anchor is not None else None
        if anchor_element is None and anchor_id:
            block = next(
                (item for item in blocks if isinstance(item, dict) and str(item.get("block_id")) == anchor_id), None
            )
            if block is not None and block.get("kind") == "table_cell":
                anchor_element = table_by_id.get(str(block.get("table_id") or ""))
        if anchor_id and anchor_element is None:
            raise InvalidInputError(
                "附件插入锚点已失效，请重新绑定", code="ATTACHMENT_ANCHOR_STALE", field="after_block_id"
            )
        for page in binding.get("pages") or []:
            if not isinstance(page, dict) or not page.get("png_artifact_id"):
                continue
            png = core.artifacts.read_artifact(scope, str(page["png_artifact_id"]), actor)
            picture = document.add_paragraph()
            picture.add_run().add_picture(io.BytesIO(png), width=Cm(15.4))
            if anchor_element is None:
                continue
            anchor_element.addnext(picture._p)
            anchor_element = picture._p
            caption = document.add_paragraph(f"图：{binding.get('title') or '证明附件'}")
            anchor_element.addnext(caption._p)
            anchor_element = caption._p
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _attachment_bindings(
    conn, scope: Scope, *, target_kind: str, target_id: str, revision: int
) -> list[dict[str, Any]]:
    row = conn.execute(
        "SELECT composition_json FROM editor_documents WHERE project_id=? AND lot_id=? "
        "AND target_kind=? AND target_id=? AND revision=? LIMIT 1",
        (scope.project_id, scope.lot_id, target_kind, target_id, revision),
    ).fetchone()
    if row is None:
        return []
    composition = json_load(row["composition_json"], {}) or {}
    return [
        item
        for item in (composition.get("bindings", []) if isinstance(composition, dict) else [])
        if isinstance(item, dict) and item.get("pages")
    ]


def _export_sanitize_ctx():
    import os

    if not (os.environ.get("GAW_DRAFT_DESENSITIZE_DENYLIST") or "").strip():
        return None
    from core.errors import ScopeDeniedError
    from core.security.desensitize import DesensitizationScanner, load_env_export_denylist

    terms, unsafe = load_env_export_denylist()
    if unsafe:
        raise ScopeDeniedError("脱敏词表安全校验失败", code="DESENSITIZE_DENYLIST_UNSAFE")
    return terms, DesensitizationScanner(denylist=terms)


def _sanitize_text_value(value: str, terms: tuple[str, ...]) -> str:
    from core.security.desensitize import sanitize_bench_export_text

    return sanitize_bench_export_text(str(value or ""), terms=terms)


def _sanitize_nested(value: Any, terms: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        return _sanitize_text_value(value, terms)
    if isinstance(value, list):
        return [_sanitize_nested(item, terms) for item in value]
    if isinstance(value, dict):
        return {key: _sanitize_nested(item, terms) for key, item in value.items()}
    return value


def _build_reference_docx(
    conn,
    scope: Scope,
    *,
    module_id: str | None = None,
    assembly_id: str | None = None,
    sanitize_terms: tuple[str, ...] | list[str] | None = None,
) -> bytes:
    import io
    from docx import Document
    from docx.shared import Cm

    document = Document()
    section = document.sections[0]
    section.page_width, section.page_height = Cm(21), Cm(29.7)
    section.left_margin = section.right_margin = Cm(2.8)

    def _san(value: Any) -> str:
        text_value = str(value or "")
        if sanitize_terms is None:
            return text_value
        from core.security.desensitize import sanitize_bench_export_text

        return sanitize_bench_export_text(text_value, terms=tuple(sanitize_terms))

    document.add_heading(_san("参考资料对应说明"), level=1)
    table = document.add_table(rows=1, cols=7)
    table.style = "Table Grid"
    headers = ["章节", "条款编号", "条款标题", "正文定位块", "原件/版本/页码", "证号", "说明"]
    for cell, value in zip(table.rows[0].cells, headers, strict=False):
        cell.text = _san(value)
    seen = set()
    module_rows = []
    if module_id:
        module_rows = conn.execute(
            "SELECT m.module_id,r.title,r.outline_meta_json FROM document_modules m "
            "JOIN document_module_revisions r ON r.project_id=m.project_id AND r.lot_id=m.lot_id "
            "AND r.module_id=m.module_id AND r.revision=m.current_revision "
            "WHERE m.project_id=? AND m.lot_id=? AND m.module_id=?",
            (scope.project_id, scope.lot_id, module_id),
        ).fetchall()
    elif assembly_id:
        module_rows = conn.execute(
            "SELECT m.module_id,r.title,r.outline_meta_json FROM assembly_version_members v "
            "JOIN document_modules m ON m.project_id=v.project_id AND m.lot_id=v.lot_id AND m.module_id=v.module_id "
            "JOIN document_module_revisions r ON r.project_id=m.project_id AND r.lot_id=m.lot_id "
            "AND r.module_id=m.module_id AND r.revision=v.module_revision "
            "WHERE v.project_id=? AND v.lot_id=? AND v.assembly_id=? ORDER BY v.ordinal",
            (scope.project_id, scope.lot_id, assembly_id),
        ).fetchall()
    for module in module_rows:
        meta = json_load(module["outline_meta_json"], {}) or {}
        editor = conn.execute(
            "SELECT blocks_json,body_links_json,composition_json FROM editor_documents "
            "WHERE project_id=? AND lot_id=? AND target_kind='module' AND target_id=? "
            "ORDER BY revision DESC LIMIT 1",
            (scope.project_id, scope.lot_id, module["module_id"]),
        ).fetchone()
        blocks = json_load(editor["blocks_json"], []) if editor is not None else []
        links = json_load(editor["body_links_json"], []) if editor is not None else []
        block_index = {
            str(item.get("block_id")): index + 1 for index, item in enumerate(blocks) if isinstance(item, dict)
        }
        req_block_map: dict[str, list[str]] = {}
        req_basis_map: dict[str, list[dict[str, Any]]] = {}
        for link in links if isinstance(links, list) else []:
            if not isinstance(link, dict):
                continue
            requirement = link.get("requirement") or {}
            req_id = str(requirement.get("req_id") or "")
            block_id = str(link.get("block_id") or "")
            if not req_id or not block_id:
                continue
            paragraph_no = block_index.get(block_id)
            if paragraph_no is not None:
                req_block_map.setdefault(req_id, []).append(f"{block_id}（第{paragraph_no}段）")
            req_basis_map.setdefault(req_id, []).extend(link.get("basis") or [])
        req_ids = [
            str(item) for item in meta.get("mapped_requirements", meta.get("mapped_requirement_ids", [])) if item
        ]
        req_ids.extend(req_block_map.keys())
        for req_id in dict.fromkeys(req_ids):
            requirement = conn.execute(
                "SELECT req_id,title,clause_label,requirement_level,source_doc_id,source_version,source_quote,body_json "
                "FROM v11_requirements WHERE project_id=? AND lot_id=? AND req_id=? AND is_current=1 LIMIT 1",
                (scope.project_id, scope.lot_id, req_id),
            ).fetchone()
            if requirement is None:
                continue
            key = (module["module_id"], req_id)
            if key in seen:
                continue
            seen.add(key)
            body = json_load(requirement["body_json"], {}) or {}
            locator = body.get("anchor_locator") if isinstance(body, dict) else {}
            page = locator.get("page") if isinstance(locator, dict) else None
            if not isinstance(page, int) or page < 1:
                anchors = body.get("anchors") if isinstance(body, dict) else []
                page = (
                    anchors[0].get("page")
                    if isinstance(anchors, list) and anchors and isinstance(anchors[0], dict)
                    else None
                )
            source_row = conn.execute(
                "SELECT origin_label FROM sources WHERE project_id=? AND lot_id=? AND source_doc_id=? LIMIT 1",
                (scope.project_id, scope.lot_id, requirement["source_doc_id"]),
            ).fetchone()
            source_name = source_row["origin_label"] if source_row is not None else requirement["source_doc_id"]
            page_text = f"第{page}页" if isinstance(page, int) and page >= 1 else "未定位页码"
            block_text = "、".join(req_block_map.get(req_id, [])) or "未绑定正文块"
            cells = table.add_row().cells
            level = str(requirement["requirement_level"] or "")
            clause = str(requirement["clause_label"] or "")
            values = [
                str(module["title"]),
                req_id,
                str(requirement["title"]),
                block_text,
                f"{source_name} / V{requirement['source_version']} / {page_text}",
                "",
                f"{level} {clause}".strip() + "；" + (requirement["source_quote"] or "")[:80],
            ]
            for cell, value in zip(cells, values, strict=False):
                cell.text = _san(value)
        composition = json_load(editor["composition_json"], {}) if editor is not None else {}
        for binding in composition.get("bindings", []) if isinstance(composition, dict) else []:
            if not isinstance(binding, dict):
                continue
            cells = table.add_row().cells
            pages = ",".join(str(page.get("page")) for page in binding.get("pages", []) if isinstance(page, dict))
            material = conn.execute(
                "SELECT display_name FROM vendor_files_v11 WHERE project_id=? AND lot_id=? AND file_id=? "
                "ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, binding.get("file_id")),
            ).fetchone()
            material_name = material["display_name"] if material is not None else str(binding.get("file_id") or "")
            skipped = binding.get("skipped_blank_pages") or []
            values = [
                str(module["title"]),
                "",
                "原厂证明材料",
                str(binding.get("after_block_id") or "章末"),
                f"{material_name} / V{binding.get('file_revision', '')} / 第{pages}页",
                str(binding.get("certificate_no") or ""),
                "原厂证明材料（300 DPI 原图）" + (f"；跳过白页 {skipped}" if skipped else ""),
            ]
            for cell, value in zip(cells, values, strict=False):
                cell.text = _san(value)
    props = document.core_properties
    props.author = ""
    props.last_modified_by = ""
    props.comments = ""
    props.title = _san("参考资料对应说明")
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


class _FormalExportBlocks(list):
    """Export block list carrying plain-Chinese style warnings without altering block text."""

    warnings: list[dict[str, Any]]


def _formal_export_warnings(
    blocks: list[dict[str, Any]], *, writing_mode: str = "clause_by_clause", check_style: bool | None = None
) -> list[dict[str, Any]]:
    from core.services.workbench.slice3 import NON_T_SCHEDULE_RE, lint_chapter_text

    joined = "\n".join(str(block.get("text") or "") for block in blocks)
    if check_style is None:
        check_style = writing_mode == "standard_prose"
    lint_mode = "standard_prose" if check_style else (writing_mode or "clause_by_clause")
    lint = lint_chapter_text(joined, writing_mode=lint_mode, blocks=blocks)
    warnings = [dict(item) for item in lint.get("findings", []) if item.get("severity") == "warning"]
    for item in warnings:
        if not item.get("user_message"):
            idx = item.get("paragraph_index")
            prefix = f"第{idx + 1}段" if isinstance(idx, int) else "正文"
            item["user_message"] = f"{prefix}存在风格提醒：{item.get('message') or '请核对原文后人工确认'}。已保留原文。"
    seen_terms = {str(item.get("original_term") or item.get("term") or "") for item in warnings}
    for match in NON_T_SCHEDULE_RE.finditer(joined):
        term = match.group(0)
        if term in seen_terms:
            continue
        seen_terms.add(term)
        warnings.append(
            {
                "code": "COMMERCIAL_SCHEDULE_PREFIX_INVALID",
                "severity": "warning",
                "paragraph_index": None,
                "original_term": term,
                "term": term,
                "risk": "计时前缀风格提醒",
                "suggestion": "建议统一为 T+N 计时写法，已保留原文。",
                "message": "建议统一使用 T+N 计时前缀",
                "user_message": f"正文出现“{term}”这类非 T+N 计时前缀，建议统一为 T+N；已保留原文。",
            }
        )
    return warnings


def _formal_export_blocks(
    blocks: list[dict[str, Any]],
    *,
    writing_mode: str = "clause_by_clause",
    check_style: bool | None = None,
    warnings_out: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    from core.errors import FormalContentUnverifiedError
    from core.services.workbench.slice3 import lint_chapter_text

    pending = [
        str(block.get("block_id") or "")
        for block in blocks
        if re.search(r"【待补充[^】]*】|【待填写[^】]*】|待补充：|TBD|TODO", str(block.get("text") or ""), re.I)
    ]
    if pending:
        raise FormalContentUnverifiedError(
            "正式导出仍存在待补充内容，请先补齐并完成人工确认",
            details={"finding_ids": pending[:200], "reason_code": "FORMAL_PLACEHOLDER_REMAINS"},
        )
    joined = "\n".join(str(block.get("text") or "") for block in blocks)
    if check_style is None:
        check_style = writing_mode == "standard_prose"
    lint_mode = "standard_prose" if check_style else (writing_mode or "clause_by_clause")
    lint = lint_chapter_text(joined, writing_mode=lint_mode, blocks=blocks)
    hard_codes = {
        "DESENSITIZE_DENYLIST_UNSAFE", "DESENSITIZE_ENTITY_LEAK", "PROMPT_INJECTION_LEAK",
        "RAW_JSON_SYNTAX_LEAK", "INTERNAL_ID_OR_PLACEHOLDER_LEAK",
        "INTERNAL_ORCHESTRATION_META_LEAK", "STYLE_META_PHRASE_LEAK",
        "RAW_MARKDOWN_PIPE_LEAK", "STANDALONE_PLACEHOLDER_CELL_OR_PARA",
    }
    hard_findings = [
        item for item in lint.get("findings", [])
        if item.get("severity") == "blocking" and str(item.get("code") or "") in hard_codes
    ]
    if hard_findings:
        raise FormalContentUnverifiedError(
            "正式导出正文未通过隐私、未解占位或活动内容等红线复核，请先修正阻断项",
            details={
                "finding_ids": sorted({str(item.get("code")) for item in hard_findings})[:200],
                "reason_code": "FORMAL_REDLINE_REMAINS",
            },
        )
    warnings = _formal_export_warnings(blocks, writing_mode=writing_mode, check_style=check_style)
    if warnings_out is not None:
        warnings_out.extend(warnings)
    cleaned: list[dict[str, Any]] = []
    for block in blocks:
        item = dict(block)
        text = str(item.get("text") or "")
        text = re.sub(r"〔\d+〕", "", text)
        item["text"] = text
        cleaned.append(item)
    result = _FormalExportBlocks(cleaned)
    result.warnings = warnings
    return result
