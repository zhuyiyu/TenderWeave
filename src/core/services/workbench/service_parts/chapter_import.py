"""Workbench chapter import methods."""

from __future__ import annotations

from typing import Any
from core.errors import InvalidInputError, NotFoundError
from core.models import ActorContext, Scope
from core.services.workbench.repository import StaleRevisionError, iso, json_dump, json_load, new_id


class ChapterImportMixin:
    artifacts: Any
    core: Any
    overrides: Any
    repo: Any

    def import_chapter(self, scope: Scope, actor: ActorContext, body, *, filename: str, data: bytes) -> dict[str, Any]:
        import io
        from docx import Document
        from core.contracts.workbench import Confirmation
        from core.services.workbench.artifacts import build_docx

        request = body.model_dump(mode="json") if hasattr(body, "model_dump") else dict(body)
        request["filename"] = filename
        request["sha256"] = __import__("hashlib").sha256(data).hexdigest()
        with self.repo.open(scope, actor) as (paths, conn, _repo):
            previous = self.repo.idempotent(conn, scope, actor, "chapter.import", body.operation_key, request)
            if previous:
                return previous
            state = self.repo.state(conn, scope)
            if int(state["baseline_revision"]) != int(body.expected_baseline_revision):
                raise StaleRevisionError("招标基线已更新，请刷新后重试")
            if int(state["outline_revision"]) != int(body.expected_outline_revision):
                raise StaleRevisionError("大纲已更新，请刷新后重试")
            from core.security.ooxml_document import sanitize_docx

            data, import_sanitize = sanitize_docx(data, mode="chapter_import")
            document = Document(io.BytesIO(data))
            blocks: list[dict[str, Any]] = []
            image_artifacts: dict[str, dict[str, Any]] = {}

            def _import_images(child) -> list[dict[str, Any]]:
                images: list[dict[str, Any]] = []
                rel_ids = [element.get(_qn("r:embed")) for element in child.iter(_qn("a:blip"))]
                rel_ids += [
                    element.get(_qn("r:id")) for element in child.iter("{urn:schemas-microsoft-com:vml}imagedata")
                ]
                for rel_id in rel_ids:
                    if not rel_id:
                        continue
                    part = document.part.related_parts.get(rel_id)
                    blob = getattr(part, "blob", None)
                    if not isinstance(blob, (bytes, bytearray)) or not blob:
                        continue
                    sha = __import__("hashlib").sha256(bytes(blob)).hexdigest()
                    if sha not in image_artifacts:
                        if bytes(blob).startswith(b"\x89PNG"):
                            extension, media_type = "png", "image/png"
                        elif bytes(blob).startswith(b"\xff\xd8"):
                            extension, media_type = "jpg", "image/jpeg"
                        elif bytes(blob).startswith(b"GIF8"):
                            extension, media_type = "gif", "image/gif"
                        else:
                            extension, media_type = "bin", "application/octet-stream"
                        image_artifacts[sha] = self.artifacts.persist_bytes(
                            scope,
                            actor,
                            paths,
                            conn,
                            bytes(blob),
                            name=f"chapter-image-{sha[:12]}.{extension}",
                            extension=extension,
                            media_type=media_type,
                            role="image",
                        )
                    images.append({"artifact_id": image_artifacts[sha]["artifact_id"], "sha256": sha})
                return images

            from docx.text.paragraph import Paragraph
            from docx.oxml.ns import qn as _qn

            for child in list(document.element.body):
                if child.tag == _qn("w:p"):
                    paragraph = Paragraph(child, document)
                    text = str(paragraph.text or "").strip()
                    images = _import_images(child)
                    if not text and not images:
                        continue
                    marks = []
                    cursor = 0
                    for run in getattr(paragraph, "runs", []):
                        run_text = str(run.text or "")
                        if run.bold and run_text:
                            marks.append({"start": cursor, "end": cursor + len(run_text), "style": "bold"})
                        cursor += len(run_text)
                    style = str(getattr(paragraph.style, "name", "") or "")
                    if style.lower().startswith("heading"):
                        digits = "".join(ch for ch in style if ch.isdigit())
                        level = max(1, min(9, int(digits or 1)))
                        blocks.append(
                            {
                                "block_id": new_id("BLK"),
                                "kind": "heading",
                                "text": text,
                                "level": level,
                                "inline_marks": marks,
                                "images": images,
                            }
                        )
                    else:
                        blocks.append(
                            {
                                "block_id": new_id("BLK"),
                                "kind": "paragraph",
                                "text": text,
                                "inline_marks": marks,
                                "images": images,
                            }
                        )
                elif child.tag == _qn("w:tbl"):
                    table_id = new_id("TBL")
                    grid_rows: list[list[tuple[int, Any, int, str | None]]] = []
                    for row_element in child.findall(_qn("w:tr")):
                        cells_in_row: list[tuple[int, Any, int, str | None]] = []
                        column_index = 0
                        for tc_element in row_element.findall(_qn("w:tc")):
                            tc_pr = tc_element.find(_qn("w:tcPr"))
                            grid_span = 1
                            vmerge: str | None = None
                            if tc_pr is not None:
                                span_element = tc_pr.find(_qn("w:gridSpan"))
                                if span_element is not None:
                                    try:
                                        grid_span = max(1, int(span_element.get(_qn("w:val")) or 1))
                                    except (TypeError, ValueError):
                                        grid_span = 1
                                merge_element = tc_pr.find(_qn("w:vMerge"))
                                if merge_element is not None:
                                    vmerge = merge_element.get(_qn("w:val")) or "continue"
                            cells_in_row.append((column_index, tc_element, grid_span, vmerge))
                            column_index += grid_span
                        grid_rows.append(cells_in_row)
                    for row_index, cells_in_row in enumerate(grid_rows):
                        for column_index, tc_element, span, vmerge in cells_in_row:
                            if vmerge == "continue":
                                continue
                            row_span = 1
                            if vmerge == "restart":
                                for later in grid_rows[row_index + 1 :]:
                                    match = next((item for item in later if item[0] == column_index), None)
                                    if match is None or match[3] != "continue":
                                        break
                                    row_span += 1
                            text = "".join(element.text or "" for element in tc_element.iter(_qn("w:t")))
                            blocks.append(
                                {
                                    "block_id": new_id("BLK"),
                                    "kind": "table_cell",
                                    "text": text,
                                    "table_id": table_id,
                                    "row": row_index,
                                    "column": column_index,
                                    "row_span": row_span,
                                    "col_span": span,
                                    "inline_marks": [],
                                }
                            )
            if not blocks:
                raise InvalidInputError("导入的 Word 没有可用正文", field="file")
            title = (
                body.title
                or next((item["text"] for item in blocks if item["kind"] == "heading"), None)
                or __import__("pathlib").Path(filename).stem
                or "导入章节"
            )
            module_id = body.module_id if body.mode == "replace" else new_id("MOD")
            if body.mode == "replace":
                module = conn.execute(
                    "SELECT * FROM document_modules WHERE project_id=? AND lot_id=? AND module_id=?",
                    (scope.project_id, scope.lot_id, module_id),
                ).fetchone()
                if module is None:
                    raise NotFoundError("要覆盖的章节不存在", field="module_id")
                if body.expected_module_revision is not None and int(module["current_revision"]) != int(
                    body.expected_module_revision
                ):
                    raise StaleRevisionError("章节已被修改，请刷新后重试", field="module_id")
                editor = conn.execute(
                    "SELECT revision,risk_json FROM editor_documents WHERE project_id=? AND lot_id=? "
                    "AND target_kind='module' AND target_id=? ORDER BY revision DESC LIMIT 1",
                    (scope.project_id, scope.lot_id, module_id),
                ).fetchone()
                current_document_revision = int(editor["revision"]) if editor else 0
                inherited_risk = json_load(editor["risk_json"], []) if editor is not None else []
                if (
                    body.expected_document_revision is not None
                    and int(body.expected_document_revision) != current_document_revision
                ):
                    raise StaleRevisionError(
                        "编辑文档已更新，请刷新后重试", details={"current_revision": current_document_revision}
                    )
                prepared = self.overrides.challenge(
                    scope,
                    actor,
                    action="replace_existing_version",
                    target_type="document_module",
                    target_id=module_id,
                    target_revision=max(1, current_document_revision),
                    risk_summary="导入的 Word 将覆盖当前章节正文，请核对标题、表格、图片与证据引用。",
                    risks=[{"code": "REPLACE_CHAPTER_IMPORT", "summary": "外部 Word 覆盖现有章节"}],
                    operation_key=body.operation_key,
                    request=request,
                    confirmation=(
                        Confirmation.model_validate(body.confirmation)
                        if isinstance(body.confirmation, dict)
                        else body.confirmation
                    ),
                )
                module_revision = int(module["current_revision"]) + 1
                parent_id = module["parent_module_id"]
                ordinal = int(module["ordinal"])
            else:
                prepared = None
                inherited_risk = []
                module_revision = 1
                parent_id = body.parent_id
                ordinal = int(
                    conn.execute(
                        "SELECT COALESCE(MAX(ordinal),-1)+1 FROM document_modules WHERE project_id=? AND lot_id=?",
                        (scope.project_id, scope.lot_id),
                    ).fetchone()[0]
                )
                if body.after_module_id:
                    after = conn.execute(
                        "SELECT ordinal FROM document_modules WHERE project_id=? AND lot_id=? AND module_id=?",
                        (scope.project_id, scope.lot_id, body.after_module_id),
                    ).fetchone()
                    if after is not None:
                        ordinal = int(after["ordinal"]) + 1
                conn.execute(
                    "INSERT INTO document_modules(project_id,lot_id,module_id,kind,parent_module_id,ordinal,current_revision,state,operator,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        scope.project_id,
                        scope.lot_id,
                        module_id,
                        "chapter",
                        parent_id,
                        ordinal,
                        1,
                        "ready",
                        actor.operator,
                        iso(),
                    ),
                )
            artifact = self.artifacts.persist(
                scope,
                actor,
                paths,
                conn,
                build_docx(
                    title,
                    blocks,
                    kind="module",
                    image_loader=lambda artifact_id: self.core.artifacts.read_artifact(scope, artifact_id, actor),
                ),
                name=f"{title}.docx",
            )
            document_revision = int(
                conn.execute(
                    "SELECT COALESCE(MAX(revision),0)+1 FROM editor_documents WHERE project_id=? AND lot_id=? "
                    "AND target_kind='module' AND target_id=?",
                    (scope.project_id, scope.lot_id, module_id),
                ).fetchone()[0]
            )
            meta = {
                "level": 1,
                "parent_module_id": parent_id,
                "ordinal": ordinal,
                "writing_mode": "standard_prose",
                "mapped_requirements": [],
                "scoring_basis": None,
            }
            conn.execute(
                """INSERT INTO document_module_revisions(
                       project_id,lot_id,module_id,revision,title,state,artifact_id,source_refs_json,
                       blocks_index_json,outline_meta_json,editor_document_revision,operator,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    scope.project_id,
                    scope.lot_id,
                    module_id,
                    module_revision,
                    title,
                    "ready",
                    artifact["artifact_id"],
                    "[]",
                    json_dump(blocks),
                    json_dump(meta),
                    document_revision,
                    actor.operator,
                    iso(),
                ),
            )
            conn.execute(
                "UPDATE document_modules SET current_revision=?,state='ready' WHERE project_id=? AND lot_id=? AND module_id=?",
                (module_revision, scope.project_id, scope.lot_id, module_id),
            )
            conn.execute(
                """INSERT INTO editor_documents(
                       project_id,lot_id,target_kind,target_id,revision,artifact_id,blocks_json,
                       body_links_json,composition_json,risk_json,operator,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    scope.project_id,
                    scope.lot_id,
                    "module",
                    module_id,
                    document_revision,
                    artifact["artifact_id"],
                    json_dump(blocks),
                    "[]",
                    "{}",
                    json_dump(inherited_risk),
                    actor.operator,
                    iso(),
                ),
            )
            self.overrides.commit(prepared, scope, actor)
            self.repo.bump(conn, scope, "document_revision")
            warnings = (
                [{"code": "OOXML_SANITIZED", "message": "导入件已执行安全净化", "location": None}]
                if any(import_sanitize.values())
                else []
            )
            receipt = self.repo.create_task(
                conn,
                scope,
                actor,
                kind="chapter_import",
                zone_id=f"editor:module:{module_id}",
                operation_key=body.operation_key,
                subject=("module", module_id),
                result={
                    "module_id": module_id,
                    "module_revision": module_revision,
                    "document_revision": document_revision,
                    "import_warnings": warnings,
                },
            )
            self.repo.remember(
                conn, scope, actor, "chapter.import", body.operation_key, request, receipt, receipt["task_id"]
            )
            return receipt
