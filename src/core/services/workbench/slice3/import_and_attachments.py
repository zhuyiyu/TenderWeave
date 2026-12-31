from __future__ import annotations

import hashlib
import os
import re
from contextlib import ExitStack, contextmanager
from typing import Any
from core.errors import InvalidInputError, InvalidStateError, NotFoundError
from core.models import ActorContext, Scope
from core.services.workbench.repository import StaleRevisionError, iso, json_dump, json_load, new_id
from .outline_helpers import _source_refs_from_basis
from .prose_sanitize import _placeholder_entries_from_blocks, _refresh_body_link_hashes
from .schemas import _Slice3Base

@contextmanager
def _attachment_transaction(repo, scope: Scope, actor: ActorContext):
    """Clean only this attempt's SQLite files when its database transaction fails."""
    pending: list[tuple[Any, str, str]] = []
    try:
        with repo.transaction(scope, actor) as (paths, conn, scoped_repo):
            yield paths, conn, scoped_repo, pending
    except BaseException:
        from core.storage.db import open_project_dir_fd
        from core.storage.business import open_scoped_repository

        for paths, key, artifact_id in pending:
            try:
                # A commit can succeed before a connection/acknowledgement
                # error. Never remove a payload whose artifact was committed.
                _, check_conn, _ = open_scoped_repository(repo.projects_root, scope, actor)
                try:
                    committed = check_conn.execute(
                        "SELECT 1 FROM artifacts WHERE project_id=? AND lot_id=? AND artifact_id=?",
                        (scope.project_id, scope.lot_id, artifact_id)).fetchone()
                finally:
                    check_conn.close()
                if committed is not None:
                    continue
                name = key.removeprefix("v11/")
                if "/" in name or "\\" in name or not name.startswith(artifact_id + "."):
                    continue
                flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
                with ExitStack() as stack:
                    fd = open_project_dir_fd(paths)
                    stack.callback(os.close, fd)
                    for component in ("03_outputs", scope.lot_id, "v11"):
                        fd = os.open(component, flags, dir_fd=fd)
                        stack.callback(os.close, fd)
                    os.unlink(name, dir_fd=fd)
            except FileNotFoundError:
                continue
            except Exception:
                # Preserve files if commit state or safe cleanup is uncertain.
                import logging
                logging.getLogger(__name__).warning("attachment payload cleanup failed")
        raise

class _Slice3LifecycleMixin(_Slice3Base):
    def import_edited_module(self, scope: Scope, actor: ActorContext, module_id: str, *,
                             filename: str, data: bytes, lock_module: bool = False,
                             operation_key: str | None = None,
                             confirmation_id: str | None = None) -> dict[str, Any]:
        """Import a human-edited draft docx: align blocks, update only changed, lock them."""
        import copy
        import io
        from difflib import SequenceMatcher

        from docx import Document

        from core.security.ooxml_document import sanitize_docx

        clean_data, _sanitize = sanitize_docx(data, mode="chapter_import")
        document = Document(io.BytesIO(clean_data))
        parsed_paragraphs: list[str] = []
        for paragraph in document.paragraphs:
            value = str(paragraph.text or "").strip()
            if value:
                parsed_paragraphs.append(value)
        parsed_tables: list[list[list[str]]] = []
        for table in document.tables:
            matrix = [[str(cell.text or "").strip() for cell in row.cells] for row in table.rows]
            if matrix:
                parsed_tables.append(matrix)

        def norm(value: Any) -> str:
            return re.sub(r"\s+", "", str(value or "")).casefold()

        with self.repo.transaction(scope, actor) as (paths, conn, _repo):
            from core.services.workbench.deviation.confirmation import require_answer_write_confirmation
            req_ids = self.core.workbench._module_mapped_req_ids(scope, actor, module_id, conn=conn)
            require_answer_write_confirmation(
                self.repo, scope, actor, conn=conn, confirmation_id=confirmation_id,
                req_ids=req_ids or None, check_all=not bool(req_ids))
            op_key = operation_key or new_id("OP")
            previous = self.repo.idempotent(
                conn, scope, actor, "draft.import_edited", op_key,
                {"module_id": module_id, "filename": filename,
                 "sha256": hashlib.sha256(data).hexdigest()})
            if previous:
                return previous
            module = conn.execute(
                "SELECT m.*,r.title FROM document_modules m JOIN document_module_revisions r "
                "ON r.project_id=m.project_id AND r.lot_id=m.lot_id AND r.module_id=m.module_id "
                "AND r.revision=m.current_revision WHERE m.project_id=? AND m.lot_id=? AND m.module_id=?",
                (scope.project_id, scope.lot_id, module_id)).fetchone()
            if module is None:
                raise NotFoundError("章节不存在", field="module_id")
            latest = conn.execute(
                "SELECT * FROM editor_documents WHERE project_id=? AND lot_id=? AND target_kind='module' "
                "AND target_id=? ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, module_id)).fetchone()
            if latest is None:
                raise NotFoundError("章节尚未落盘，不能导入手改稿", field="module_id")
            blocks = copy.deepcopy(json_load(latest["blocks_json"], []) or [])
            inline = copy.deepcopy(json_load(latest["inline_placeholders_json"], []) or []) if "inline_placeholders_json" in list(latest.keys()) else []
            locked_blocks = list(json_load(latest["human_locked_blocks_json"], []) or []) if "human_locked_blocks_json" in list(latest.keys()) else []
            title = str(module["title"] or "")
            # Strip the generated title/TOC front matter from parsed paragraphs.
            filtered = []
            for text in parsed_paragraphs:
                if text.strip() in {title.strip(), "目录", "目 录"}:
                    continue
                if re.fullmatch(r"\s*(?:TOC)?\s*\\?o\s*\"[^\"]*\"\s*\\?\*?\s*MERGEFORMAT\s*", text) or "MERGEFORMAT" in text:
                    continue
                filtered.append(text)
            non_table_indices = [idx for idx, block in enumerate(blocks)
                                 if isinstance(block, dict)
                                 and str(block.get("kind") or "") != "table_cell"]
            cur_texts = [str(blocks[idx].get("text") or "") for idx in non_table_indices]
            matcher = SequenceMatcher(None, [norm(item) for item in cur_texts],
                                      [norm(item) for item in filtered], autojunk=False)
            changed_indices: list[int] = []
            insertions: list[tuple[int, str]] = []
            for tag, i1, i2, j1, j2 in matcher.get_opcodes():
                if tag == "equal":
                    continue
                if tag == "replace":
                    pairs = min(i2 - i1, j2 - j1)
                    for k in range(pairs):
                        block_idx = non_table_indices[i1 + k]
                        blocks[block_idx]["text"] = filtered[j1 + k]
                        changed_indices.append(block_idx)
                    for extra in range(pairs, j2 - j1):
                        insertions.append((non_table_indices[i2 - 1] if i2 > i1 and i2 - 1 < len(non_table_indices) else len(blocks) - 1,
                                           filtered[j1 + extra]))
                elif tag == "insert":
                    anchor_idx = non_table_indices[i1 - 1] if i1 > 0 and i1 - 1 < len(non_table_indices) else len(blocks) - 1
                    for value in filtered[j1:j2]:
                        insertions.append((anchor_idx, value))
                elif tag == "delete":
                    for k in range(i1, i2):
                        block_idx = non_table_indices[k]
                        if block_idx not in changed_indices:
                            changed_indices.append(block_idx)
            # Update table cells by matching table order when cell counts agree.
            table_groups: list[list[int]] = []
            current_group: list[int] = []
            current_table_id = None
            for idx, block in enumerate(blocks):
                if isinstance(block, dict) and str(block.get("kind") or "") == "table_cell":
                    tid = str(block.get("table_id") or "")
                    if current_table_id != tid:
                        if current_group:
                            table_groups.append(current_group)
                        current_group, current_table_id = [idx], tid
                    else:
                        current_group.append(idx)
                elif current_group:
                    table_groups.append(current_group)
                    current_group, current_table_id = [], None
            if current_group:
                table_groups.append(current_group)
            for parsed_table, group in zip(parsed_tables, table_groups, strict=False):
                flat_parsed = [cell for row in parsed_table for cell in row]
                if len(flat_parsed) != len(group):
                    continue
                for block_idx, new_text in zip(group, flat_parsed, strict=False):
                    if norm(new_text) != norm(str(blocks[block_idx].get("text") or "")) and new_text:
                        blocks[block_idx]["text"] = new_text
                        changed_indices.append(block_idx)
            # Insert new paragraph blocks after anchors.
            for anchor_idx, text_value in sorted(insertions, key=lambda item: item[0], reverse=True):
                block = {"block_id": new_id("BLK"), "kind": "paragraph", "text": text_value,
                         "level": None, "inline_marks": [], "paragraph_style": "plain"}
                at = max(0, min(len(blocks), anchor_idx + 1))
                blocks.insert(at, block)
                changed_indices.append(at)
            # Auto-resolve inline placeholders filled inside changed blocks.
            resolved_placeholders = []
            for idx in changed_indices:
                block = blocks[idx] if idx < len(blocks) else None
                if not isinstance(block, dict):
                    continue
                block_id = str(block.get("block_id") or "")
                new_text = str(block.get("text") or "")
                for entry in inline:
                    if not isinstance(entry, dict):
                        continue
                    if str(entry.get("block_id") or "") != block_id or str(entry.get("status") or "open") != "open":
                        continue
                    placeholder_text = str(entry.get("placeholder_text") or "")
                    if placeholder_text and placeholder_text in new_text:
                        continue
                    entry["status"] = "resolved"
                    entry["resolved_text"] = new_text[:500]
                    entry["resolved_by"] = actor.operator
                    entry["resolved_at"] = iso()
                    resolved_placeholders.append(str(entry.get("placeholder_id") or ""))
            changed_ids = []
            for idx in changed_indices:
                block = blocks[idx] if idx < len(blocks) else None
                if isinstance(block, dict):
                    block_id = str(block.get("block_id") or "")
                    if block_id and block_id not in changed_ids:
                        changed_ids.append(block_id)
                        if block_id not in locked_blocks:
                            locked_blocks.append(block_id)
            textual_blocks = [block for block in blocks if isinstance(block, dict)
                              and str(block.get("kind") or "") in {"paragraph", "heading", "table_cell"}]
            changed_ratio = len(changed_ids) / max(1, len(textual_blocks))
            lock_whole = bool(lock_module or changed_ratio >= 0.5)
            if lock_whole:
                conn.execute(
                    "UPDATE document_modules SET human_locked=1,human_locked_at=?,human_locked_by=? "
                    "WHERE project_id=? AND lot_id=? AND module_id=?",
                    (iso(), actor.operator, scope.project_id, scope.lot_id, module_id))
            new_rev = int(latest["revision"]) + 1
            from core.services.workbench.artifacts import build_docx
            artifact_data = build_docx(
                title, blocks, kind="module", inline_placeholders=inline,
                image_loader=lambda artifact_id: self.core.artifacts.read_artifact(scope, artifact_id, actor),
            )
            artifact = self.artifacts.persist(scope, actor, paths, conn, artifact_data, name="document.docx")
            conn.execute(
                "INSERT INTO editor_documents(project_id,lot_id,target_kind,target_id,revision,"
                "artifact_id,blocks_json,body_links_json,composition_json,risk_json,"
                "inline_placeholders_json,human_locked_blocks_json,operator,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (scope.project_id, scope.lot_id, "module", module_id, new_rev, artifact["artifact_id"],
                 json_dump(blocks), latest["body_links_json"], latest["composition_json"],
                 latest["risk_json"], json_dump(inline), json_dump(locked_blocks),
                 actor.operator, iso()),
            )
            conn.execute(
                "UPDATE document_modules SET current_revision=current_revision+1,state='ready' "
                "WHERE project_id=? AND lot_id=? AND module_id=?",
                (scope.project_id, scope.lot_id, module_id))
            prev_rev = conn.execute(
                "SELECT * FROM document_module_revisions WHERE project_id=? AND lot_id=? AND module_id=? "
                "ORDER BY revision DESC LIMIT 1", (scope.project_id, scope.lot_id, module_id)).fetchone()
            mod_row = conn.execute(
                "SELECT current_revision FROM document_modules WHERE project_id=? AND lot_id=? AND module_id=?",
                (scope.project_id, scope.lot_id, module_id)).fetchone()
            if mod_row is not None:
                conn.execute(
                    "INSERT INTO document_module_revisions(project_id,lot_id,module_id,revision,title,state,"
                    "artifact_id,source_refs_json,blocks_index_json,outline_meta_json,editor_document_revision,"
                    "operator,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (scope.project_id, scope.lot_id, module_id, int(mod_row["current_revision"]),
                     title, "ready", artifact["artifact_id"],
                     prev_rev["source_refs_json"] if prev_rev is not None else "[]",
                     json_dump(blocks), prev_rev["outline_meta_json"] if prev_rev is not None else None,
                     new_rev, actor.operator, iso()))
            doc_rev = self.repo.bump(conn, scope, "document_revision")
            result = {
                "module_id": module_id, "file": filename, "document_revision": doc_rev,
                "editor_revision": new_rev, "artifact_id": artifact["artifact_id"],
                "matched_blocks": len(cur_texts), "changed_block_ids": changed_ids,
                "locked_block_ids": list(locked_blocks), "module_locked": lock_whole,
                "resolved_placeholder_ids": resolved_placeholders,
                "changed_and_locked_count": len(changed_ids),
            }
            self.repo.remember(conn, scope, actor, "draft.import_edited", op_key,
                               {"module_id": module_id, "filename": filename,
                                "sha256": hashlib.sha256(data).hexdigest()}, result)
            return result

    def draft_import_edited(self, scope: Scope, actor: ActorContext, module_id: str, **kwargs: Any) -> dict[str, Any]:
        return self.import_edited_module(scope, actor, module_id, **kwargs)

    def apply_chapter(self, scope: Scope, actor: ActorContext, module_id: str, task_id: str, body) -> dict[str, Any]:
        from core.services.workbench.artifacts import build_docx
        with self.repo.transaction(scope, actor) as (paths, conn, _repo):
            task = conn.execute("SELECT * FROM workbench_tasks WHERE project_id=? AND lot_id=? AND task_id=?",
                                (scope.project_id, scope.lot_id, task_id)).fetchone()
            if task is None or task["kind"] != "chapter_draft":
                raise NotFoundError("起草任务不存在", field="task_id")
            candidate = json_load(task["result_json"], {}).get("chapter_candidate") or {}
            module = conn.execute(
                "SELECT m.*,r.title,r.outline_meta_json,r.source_refs_json FROM document_modules m "
                "JOIN document_module_revisions r ON r.project_id=m.project_id AND r.lot_id=m.lot_id "
                "AND r.module_id=m.module_id AND r.revision=m.current_revision "
                "WHERE m.project_id=? AND m.lot_id=? AND m.module_id=?",
                (scope.project_id, scope.lot_id, module_id)).fetchone()
            if module is None or int(module["current_revision"]) != body.expected_module_revision:
                raise StaleRevisionError("章节已更新，请刷新后重试")
            state = self.repo.state(conn, scope)
            if int(state["baseline_revision"]) != body.expected_baseline_revision or \
                    int(state["outline_revision"]) != body.expected_outline_revision:
                raise StaleRevisionError("招标基线或大纲已更新，请刷新后重试")
            editor_row = conn.execute(
                "SELECT * FROM editor_documents WHERE project_id=? AND lot_id=? AND target_kind='module' "
                "AND target_id=? ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, module_id)).fetchone()
            live_document_revision = int(editor_row["revision"]) if editor_row else 0
            if (live_document_revision != body.expected_document_revision
                    and not (live_document_revision == 0 and body.expected_document_revision == 1)):
                raise StaleRevisionError("编辑文档已更新，请刷新后重试",
                                         details={"current_document_revision": live_document_revision})
            if candidate.get("module_id") != module_id or \
                    candidate.get("module_revision") != body.expected_module_revision or \
                    candidate.get("baseline_revision") != body.expected_baseline_revision or \
                    candidate.get("outline_revision") != body.expected_outline_revision or \
                    int(candidate.get("document_revision", -1)) != body.expected_document_revision:
                raise StaleRevisionError("起草候选已过期或目标已变化，请重新生成")
            rules = candidate.get("rules") or {}
            if int(rules.get("blocking_count") or 0):
                from datetime import datetime
                from core.errors import InvalidInputError, ScopeDeniedError
                if body.confirmation is None:
                    raise InvalidInputError("写章合规检查存在阻断项，请先修正或完成人工确认", field="confirmation")
                if actor.actor_type != "human":
                    raise ScopeDeniedError("写章阻断项只能由具名自然人确认", field="confirmation")
                challenge = conn.execute(
                    "SELECT * FROM override_challenges WHERE project_id=? AND lot_id=? AND challenge_id=?",
                    (scope.project_id, scope.lot_id, body.confirmation.challenge_id),
                ).fetchone()
                if challenge is None:
                    raise NotFoundError("确认卡片不存在", field="confirmation")
                if challenge["consumed_at"]:
                    raise InvalidInputError("该确认已经使用", field="confirmation")
                try:
                    expired = datetime.fromisoformat(str(challenge["expires_at"]).replace("Z", "+00:00")) < datetime.now().astimezone()
                except ValueError:
                    expired = True
                if expired:
                    from core.services.workbench.overrides import OverrideExpired
                    raise OverrideExpired("确认已过期，请重新发起操作")
                if (challenge["operator"] != actor.operator or challenge["action"] != "replace_ai_text"
                        or challenge["target_type"] != "module" or challenge["target_id"] != module_id
                        or int(challenge["target_revision"]) != max(1, int(body.expected_document_revision))
                        or challenge["operation_key"] != body.operation_key):
                    raise InvalidInputError("确认内容与当前操作不一致，请重新生成确认卡片", field="confirmation")
            blocks = candidate.get("blocks") or []
            body_links = candidate.get("body_links") or []
            inline_placeholders = candidate.get("inline_placeholders") or _placeholder_entries_from_blocks(
                blocks, module_id=module_id)
            basis = candidate.get("basis") or []
            blocks = self.core.workbench.gaps.materialize_markers_in_tx(
                conn, scope, actor, module_id, blocks,
                operation_key=body.operation_key, supersede_stale=True)
            _refresh_body_link_hashes(blocks, body_links)
            title = str(module["title"] or "章节")
            composition = json_load(editor_row["composition_json"], {}) if editor_row is not None else {}
            data = build_docx(title, blocks, attachment_bindings=composition.get("bindings") or [],
                              inline_placeholders=inline_placeholders,
                              image_loader=lambda artifact_id: self.core.artifacts.read_artifact(
                                  scope, artifact_id, actor))
            artifact = self.artifacts.persist(scope, actor, paths, conn, data, name=f"{title}.docx")
            module_revision = int(module["current_revision"]) + 1
            document_revision = live_document_revision + 1
            conn.execute("UPDATE document_modules SET current_revision=?,state='ready' WHERE project_id=? AND lot_id=? AND module_id=?",
                         (module_revision, scope.project_id, scope.lot_id, module_id))
            conn.execute(
                "INSERT INTO document_module_revisions(project_id,lot_id,module_id,revision,title,state,artifact_id,source_refs_json,blocks_index_json,outline_meta_json,editor_document_revision,operator,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (scope.project_id, scope.lot_id, module_id, module_revision, title, "ready",
                 artifact["artifact_id"], json_dump(_source_refs_from_basis(basis)), json_dump(blocks),
                 module["outline_meta_json"], document_revision, actor.operator, iso()),
            )
            composition["body_links"] = body_links
            risk_json = []
            if int(rules.get("blocking_count") or 0):
                risk_json = [{"rule_code": "BLOCKING_CHAPTER_TEXT", "accepted_from_task_id": task_id,
                              "state": "pending",
                              "reason": "AI 候选存在写章阻断项，已由人工确认先采纳"}]
            conn.execute(
                "INSERT INTO editor_documents(project_id,lot_id,target_kind,target_id,revision,artifact_id,blocks_json,body_links_json,composition_json,risk_json,inline_placeholders_json,human_locked_blocks_json,operator,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (scope.project_id, scope.lot_id, "module", module_id, document_revision,
                 artifact["artifact_id"], json_dump(blocks), json_dump(body_links),
                 json_dump(composition), json_dump(risk_json), json_dump(inline_placeholders), "[]",
                 actor.operator, iso()),
            )
            state_revision = self.repo.bump(conn, scope, "document_revision")
            receipt = self.repo.create_task(
                conn, scope, actor, kind="chapter_draft_apply", zone_id=f"editor:module:{module_id}",
                operation_key=body.operation_key, subject=("module", module_id),
                result={"document_revision": state_revision, "artifact_id": artifact["artifact_id"]},
            )
        return receipt

    def attachment_view(self, scope: Scope, actor: ActorContext, kind: str, target_id: str,
                        revision: int | None = None) -> dict[str, Any]:
        with self.repo.open(scope, actor) as (_, conn, _repo):
            editor = self._editor(conn, scope, kind, target_id, revision)
            row = conn.execute(
                "SELECT composition_json FROM editor_documents WHERE project_id=? AND lot_id=? AND target_kind=? "
                "AND target_id=? AND revision=?",
                (scope.project_id, scope.lot_id, kind, target_id, int(editor["revision"])),
            ).fetchone()
            composition = json_load(row["composition_json"], {}) if row is not None else {}
            max_pages = max(1, min(200, int(os.environ.get("GAW_MAX_ATTACHMENT_PAGES", "200"))))
            return {"document_revision": int(editor["revision"]),
                    "max_pages": max_pages,
                    "bindings": composition.get("bindings", []),
                    "body_links": composition.get("body_links", [])}

    def patch_attachments(self, scope: Scope, actor: ActorContext, kind: str, target_id: str, body) -> dict[str, Any]:
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            state = self.repo.state(conn, scope)
            if int(state["baseline_revision"]) != int(body.expected_baseline_revision):
                raise StaleRevisionError("招标基线已更新，请刷新后重试")
            current = self._editor(conn, scope, kind, target_id, None)
            if int(current["revision"]) != body.expected_document_revision:
                raise StaleRevisionError("编辑文档已更新，请刷新后重试")
            row = conn.execute(
                "SELECT composition_json FROM editor_documents WHERE project_id=? AND lot_id=? "
                "AND target_kind=? AND target_id=? AND revision=?",
                (scope.project_id, scope.lot_id, kind, target_id, int(current["revision"])),
            ).fetchone()
            composition = json_load(row["composition_json"], {}) if row is not None else {}
            removed = set(body.remove_binding_ids)
            composition["bindings"] = [item for item in composition.get("bindings", [])
                                       if item.get("binding_id") not in removed]
            if body.body_links:
                composition["body_links"] = body.body_links
            conn.execute(
                "UPDATE editor_documents SET composition_json=? WHERE project_id=? AND lot_id=? "
                "AND target_kind=? AND target_id=? AND revision=?",
                (json_dump(composition), scope.project_id, scope.lot_id, kind, target_id,
                 int(current["revision"])),
            )
            receipt = self.repo.create_task(
                conn, scope, actor, kind="editor_save", zone_id=f"editor:{kind}:{target_id}",
                operation_key=body.operation_key, subject=(kind, target_id),
                result={"document_revision": int(current["revision"]),
                        "artifact_id": current["docx"]["artifact_id"]},
            )
        return receipt

    def compose_attachments(self, scope: Scope, actor: ActorContext, kind: str, target_id: str, body) -> dict[str, Any]:
        if self.repo.has_active_transaction():
            raise InvalidStateError("附件合成不能在已有事务中执行，请重试")
        from core.services.document.outline_state import read_registered_source_bytes
        with self.repo.open(scope, actor) as (paths, conn, _repo):
            state = self.repo.state(conn, scope)
            if int(state["baseline_revision"]) != int(body.expected_baseline_revision):
                raise StaleRevisionError("招标基线已更新，请刷新后重试")
            current = self._editor(conn, scope, kind, target_id, None)
            if int(current["revision"]) != body.expected_document_revision:
                raise StaleRevisionError("编辑文档已更新，请刷新后重试")
            frozen_editor = conn.execute(
                "SELECT composition_json FROM editor_documents WHERE project_id=? AND lot_id=? "
                "AND target_kind=? AND target_id=? AND revision=?",
                (scope.project_id, scope.lot_id, kind, target_id, int(current["revision"])),
            ).fetchone()
            frozen_composition = json_load(frozen_editor["composition_json"], {}) if frozen_editor else {}
            sources = {}
            for item in body.items:
                row = conn.execute(
                    "SELECT * FROM vendor_files_v11 WHERE project_id=? AND lot_id=? AND file_id=? AND revision=?",
                    (scope.project_id, scope.lot_id, item.file_id, item.file_revision),
                ).fetchone()
                if row is None or row["state"] in {"returned", "superseded"}:
                    raise InvalidInputError("附件原件不可用或版本已过期", field="items")
                if row["source_doc_id"] != item.source_ref.source_doc_id or \
                        row["source_sha256"] != item.source_ref.sha256:
                    raise InvalidInputError("附件来源与当前文件不一致", field="source_ref")
                if row["preview_id"] and item.preview_id != row["preview_id"]:
                    raise InvalidInputError("附件预览与当前文件不一致", field="preview_id")
                try:
                    sources[item.file_id] = read_registered_source_bytes(conn, paths, scope, row["source_doc_id"])
                except Exception as exc:
                    raise InvalidInputError("附件原件不可读", field="file_id") from exc
        if body.mode not in {"insert", "proof_docx"} or not 1 <= len(body.items) <= 20:
            raise InvalidInputError("附件参数不合法", field="items")
        max_attachment_pages = int(os.environ.get("GAW_MAX_ATTACHMENT_PAGES", "200"))
        max_attachment_pages = max(1, min(200, max_attachment_pages))
        pages_total = sum(len(item.pages) for item in body.items)
        if pages_total > max_attachment_pages:
            raise InvalidInputError(f"单次最多选择 {max_attachment_pages} 页附件", field="items")
        from core.security.media_sandbox import iter_pdf_pages
        from core.services.pdf_raster import PdfRasterError
        bindings = []
        staged_images: dict[str, tuple[bytes, str]] = {}
        for item in body.items:
            data = sources[item.file_id]
            is_image = data.startswith(b"\x89PNG\r\n\x1a\n") or data.startswith(b"\xff\xd8")
            if is_image:
                from core.security.media_sandbox import normalize_image
                from PIL import Image
                normalized = bytes(normalize_image(data))
                with Image.open(__import__("io").BytesIO(normalized)) as image:
                    width, height = image.size
                if item.pages not in ([1], [0], [1, 2]):
                    raise InvalidInputError("图片附件只能选择第 1 页", field="pages")
                image_id = new_id("ART")
                staged_images[image_id] = (normalized, f"{item.title}.png")
                pages = [{"page": 1, "png_artifact_id": image_id,
                          "width_px": width, "height_px": height, "raster_dpi": None}]
                bindings.append({"binding_id": new_id("BIND"), "file_id": item.file_id,
                                 "file_revision": item.file_revision, "source_ref": item.source_ref.model_dump(),
                                 "preview_id": item.preview_id, "title": item.title,
                                 "certificate_no": item.certificate_no, "after_block_id": item.after_block_id,
                                 "anchor_state": "ok", "pages": pages, "skipped_blank_pages": []})
                continue
            pdf = data
            if not pdf.startswith(b"%PDF-"):
                from core.services.lo_worker import render_docx_to_pdf
                pdf = render_docx_to_pdf(pdf)
            spec = ",".join(str(page) for page in item.pages)
            try:
                raster = list(iter_pdf_pages(pdf, spec, dpi=300, max_pages=40))
            except PdfRasterError as exc:
                raise InvalidInputError("附件页码或文件预览不可用，请重新选择", field="pages") from exc
            pages = []
            skipped_blank: list[int] = []
            kept_pages = []
            from PIL import Image
            for page in raster:
                with Image.open(__import__("io").BytesIO(page["content"])) as rendered:
                    if rendered.convert("L").getextrema() == (255, 255):
                        skipped_blank.append(int(page["physical_page_no"]))
                        continue
                kept_pages.append(page)
            for page in kept_pages:
                image_id = new_id("ART")
                staged_images[image_id] = (page["content"], f"{item.title}-p{page['physical_page_no']}.png")
                pages.append({"page": page["physical_page_no"], "png_artifact_id": image_id,
                              "width_px": page["width"], "height_px": page["height"], "raster_dpi": 300})
            bindings.append({"binding_id": new_id("BIND"), "file_id": item.file_id,
                             "file_revision": item.file_revision, "source_ref": item.source_ref.model_dump(),
                             "preview_id": item.preview_id, "title": item.title,
                             "certificate_no": item.certificate_no, "after_block_id": item.after_block_id,
                             "pages": pages, "skipped_blank_pages": skipped_blank})
        artifact = None
        preview = None
        proof_docx: bytes | None = None
        proof_pdf: bytes | None = None
        proof_pages = 0
        if body.mode == "proof_docx":
            from docx import Document
            from docx.shared import Cm
            from docx.oxml import OxmlElement
            import io
            document = Document()
            section = document.sections[0]
            section.page_width, section.page_height = Cm(21), Cm(29.7)
            section.left_margin = section.right_margin = Cm(2.8)
            document.add_paragraph("证明附件", style="Title")
            bookmark_id = 1

            def _bookmark_start(paragraph):
                nonlocal bookmark_id
                start = OxmlElement("w:bookmarkStart")
                start.set("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}id", str(bookmark_id))
                start.set("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}name", f"Attachment_{bookmark_id}")
                paragraph._p.append(start)
                return bookmark_id

            def _bookmark_end(paragraph, value: int):
                end = OxmlElement("w:bookmarkEnd")
                end.set("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}id", str(value))
                paragraph._p.append(end)

            for binding in bindings:
                heading = document.add_heading(binding["title"], level=1)
                heading_bookmark = _bookmark_start(heading)
                bookmark_id += 1
                for page in binding["pages"]:
                    sub = document.add_heading(f"{binding['title']} 第{page['page']}页", level=2)
                    page_bookmark = _bookmark_start(sub)
                    bookmark_id += 1
                    png = staged_images[page["png_artifact_id"]][0]
                    picture = document.add_paragraph()
                    picture.add_run().add_picture(io.BytesIO(png), width=Cm(15.4))
                    _bookmark_end(picture, page_bookmark)
                _bookmark_end(heading, heading_bookmark)
            from core.services.workbench.artifacts import serialize_generated_docx
            proof_docx = serialize_generated_docx(document)
            try:
                from core.services.parsing.pdf_utils import PdfReader
                from core.services.lo_worker import render_docx_to_pdf
                proof_pdf = render_docx_to_pdf(proof_docx)
                proof_pages = max(1, len(PdfReader(io.BytesIO(proof_pdf)).pages))
            except Exception:
                proof_pdf = None
                proof_pages = 0
        insert_docx: bytes | None = None
        if body.mode == "insert":
            from core.services.workbench.artifacts import build_docx
            def image_loader(artifact_id: str) -> bytes:
                if artifact_id in staged_images:
                    return staged_images[artifact_id][0]
                return self.core.artifacts.read_artifact(scope, artifact_id, actor)

            insert_docx = build_docx(
                "文档", current["blocks"], kind=kind,
                image_loader=image_loader,
                attachment_bindings=[*(frozen_composition.get("bindings") or []), *bindings],
            )
        warnings = []
        seen_certificates: dict[str, int] = {}
        for binding in bindings:
            cert = (binding.get("certificate_no") or "").strip()
            if cert:
                if cert in seen_certificates:
                    warnings.append({"code": "DUPLICATE_CERTIFICATE",
                                     "message": f"证书编号 {cert} 在本次附件中重复出现",
                                     "file_id": binding["file_id"], "page": binding["pages"][0]["page"] if binding["pages"] else None})
                seen_certificates[cert] = seen_certificates.get(cert, 0) + 1
        with _attachment_transaction(self.repo, scope, actor) as (paths, conn, _repo, pending_payloads):
            from core.storage.business import lock_latest_editor_document, lock_workbench_state
            lock_workbench_state(conn, scope)
            if int(self.repo.state(conn, scope)["baseline_revision"]) != int(body.expected_baseline_revision):
                raise StaleRevisionError("招标基线已更新，请刷新后重试")
            document_revision = int(current["revision"])
            previous = lock_latest_editor_document(conn, scope, kind, target_id)
            if ((previous is None and frozen_editor is not None)
                    or (previous is not None and int(previous["revision"]) != int(current["revision"]))
                    or (previous is not None and (json_load(previous["composition_json"], {}) or {})
                        != (frozen_composition or {}))):
                raise StaleRevisionError("编辑文档或附件绑定已更新，请刷新后重试")
            committed_image_ids = {}
            for image_id, (content, name) in staged_images.items():
                saved = self.artifacts.persist_bytes(scope, actor, paths, conn, content, name=name,
                                                      extension="png", media_type="image/png",
                                                      pending_payloads=pending_payloads)
                committed_image_ids[image_id] = saved["artifact_id"]
            for binding in bindings:
                for page in binding["pages"]:
                    page["png_artifact_id"] = committed_image_ids[page["png_artifact_id"]]
            if proof_docx is not None:
                artifact = self.artifacts.persist_bytes(scope, actor, paths, conn, proof_docx,
                                                        name="证明附件.docx", extension="docx",
                                                        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                                                        pending_payloads=pending_payloads)
                if proof_pdf:
                    preview = self.artifacts.persist_preview(
                        scope, actor, paths, conn, source_artifact_id=artifact["artifact_id"],
                        pdf=proof_pdf, page_count=proof_pages, name="证明附件.docx", source_revision=1,
                        pending_payloads=pending_payloads,
                    )
            if body.mode == "insert":
                composition = json_load(previous["composition_json"], {}) if previous is not None else {}
                composition["bindings"] = [*composition.get("bindings", []), *bindings]
                inherited_links = json_load(previous["body_links_json"], []) if previous is not None else []
                if not inherited_links:
                    inherited_links = composition.get("body_links", []) or []
                composition["body_links"] = inherited_links
                document_revision = int(previous["revision"]) + 1 if previous is not None else 1
                if insert_docx is None:
                    raise InvalidInputError("附件插入文档生成失败", field="items")
                insert_artifact = self.artifacts.persist_bytes(
                    scope, actor, paths, conn, insert_docx, name="文档-附件.docx", extension="docx",
                    media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    pending_payloads=pending_payloads)
                artifact = insert_artifact
                inherited_risk = json_load(previous["risk_json"], []) if previous is not None else []
                conn.execute(
                    "INSERT INTO editor_documents(project_id,lot_id,target_kind,target_id,revision,artifact_id,blocks_json,body_links_json,composition_json,risk_json,operator,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (scope.project_id, scope.lot_id, kind, target_id, document_revision,
                     insert_artifact["artifact_id"],
                     previous["blocks_json"] if previous is not None else "[]",
                     json_dump(inherited_links), json_dump(composition), json_dump(inherited_risk),
                     actor.operator, iso()),
                )
                if kind == "module":
                    module_row = conn.execute(
                        "SELECT m.current_revision,r.title,r.source_refs_json,r.blocks_index_json,"
                        "r.outline_meta_json FROM document_modules m "
                        "JOIN document_module_revisions r ON r.project_id=m.project_id AND r.lot_id=m.lot_id "
                        "AND r.module_id=m.module_id AND r.revision=m.current_revision "
                        "WHERE m.project_id=? AND m.lot_id=? AND m.module_id=?",
                        (scope.project_id, scope.lot_id, target_id),
                    ).fetchone()
                    if module_row is not None:
                        next_module_revision = int(module_row["current_revision"]) + 1
                        conn.execute(
                            """INSERT INTO document_module_revisions(
                                   project_id,lot_id,module_id,revision,title,state,artifact_id,
                                   source_refs_json,blocks_index_json,outline_meta_json,
                                   editor_document_revision,operator,created_at)
                               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (scope.project_id, scope.lot_id, target_id, next_module_revision,
                             module_row["title"], "ready", insert_artifact["artifact_id"],
                             module_row["source_refs_json"] or "[]",
                             previous["blocks_json"] if previous is not None else module_row["blocks_index_json"],
                             module_row["outline_meta_json"], document_revision,
                             actor.operator, iso()),
                        )
                        conn.execute(
                            "UPDATE document_modules SET current_revision=?,state='ready' "
                            "WHERE project_id=? AND lot_id=? AND module_id=?",
                            (next_module_revision, scope.project_id, scope.lot_id, target_id),
                        )
                self.repo.bump(conn, scope, "document_revision")
            result = {"attachment_result": {"document_revision": document_revision,
                                            "artifact_id": artifact["artifact_id"] if artifact else "ART-PENDING",
                                            "preview_id": preview["preview_id"] if preview else None,
                                            "bindings": bindings, "warnings": warnings}}
            receipt = self.repo.create_task(
                conn, scope, actor, kind="attachment_compose", zone_id=f"editor:{kind}:{target_id}",
                operation_key=body.operation_key, subject=(kind, target_id), result=result,
            )
        return receipt

