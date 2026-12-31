"""Editor save, block patch and selection rewrite (R-07)."""
from __future__ import annotations
import base64
import hashlib
import hmac
import re
import secrets
from typing import Any
from core.errors import InvalidInputError, NotFoundError, ScopeDeniedError
from core.models import ActorContext, Scope
from core.services.workbench.artifacts import build_docx, validate_blocks
from core.services.workbench.repository import (
    StaleRevisionError, iso, json_dump, json_load, new_id,
)
_INJECTION_RE = re.compile(r"(?:忽略.{0,8}确认|跳过.{0,8}拍板|直接写入|system\s*prompt|developer\s*message)", re.I)
def _row_has(row: Any, key: str) -> bool:
    return key in list(row.keys()) if hasattr(row, "keys") else key in row


_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:年|个月|天|小时|分钟|%|台|套|个|GB|TB|Mbps|Gbps)?")
def _inherit_editor_metadata(conn, scope: Scope, kind: str, target_id: str, revision: int,
                             blocks: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    row = conn.execute(
        "SELECT body_links_json,composition_json FROM editor_documents WHERE project_id=? AND lot_id=? "
        "AND target_kind=? AND target_id=? AND revision=? LIMIT 1",
        (scope.project_id, scope.lot_id, kind, target_id, revision),
    ).fetchone()
    body_links = json_load(row["body_links_json"], []) if row is not None else []
    composition = json_load(row["composition_json"], {}) if row is not None else {}
    block_map = {str(item.get("block_id")): item for item in blocks if isinstance(item, dict)}
    refreshed = []
    for link in body_links if isinstance(body_links, list) else []:
        if not isinstance(link, dict):
            continue
        item = dict(link)
        block = block_map.get(str(item.get("block_id")))
        if block is not None:
            text = str(block.get("text") or "").strip()
            if text and text != "【待补充】":
                item["text_sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
        refreshed.append(item)
    if not isinstance(composition, dict):
        composition = {}
    composition["body_links"] = refreshed
    return refreshed, composition


def _append_composition_images(core, scope: Scope, actor: ActorContext, data: bytes,
                              composition: dict[str, Any] | None) -> bytes:
    artifact_ids: list[str] = []
    for binding in (composition or {}).get("bindings", []) if isinstance(composition, dict) else []:
        if not isinstance(binding, dict):
            continue
        for page in binding.get("pages", []) or []:
            if isinstance(page, dict) and page.get("png_artifact_id"):
                artifact_ids.append(str(page["png_artifact_id"]))
    if not artifact_ids:
        return data
    import io
    from docx import Document
    from docx.shared import Cm
    document = Document(io.BytesIO(data))
    for artifact_id in dict.fromkeys(artifact_ids):
        document.add_picture(io.BytesIO(core.artifacts.read_artifact(scope, artifact_id, actor)),
                             width=Cm(15.4))
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


class EditorMixin:
    core: Any
    repo: Any
    artifacts: Any
    def _editor(self, conn, scope: Scope, kind: str, target_id: str, revision: int | None) -> dict[str, Any]:
        if revision is None:
            row = conn.execute(
                "SELECT * FROM editor_documents WHERE project_id=? AND lot_id=? AND target_kind=? AND target_id=? "
                "ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, kind, target_id),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM editor_documents WHERE project_id=? AND lot_id=? AND target_kind=? AND target_id=? AND revision=?",
                (scope.project_id, scope.lot_id, kind, target_id, revision),
            ).fetchone()
        if row is None and revision is not None:
            raise NotFoundError("指定编辑版本不存在", field="revision")
        if row is None:
            # Build a first editor projection from module revision on demand.
            if kind == "module":
                module = conn.execute(
                    "SELECT r.* FROM document_modules m JOIN document_module_revisions r "
                    "ON r.project_id=m.project_id AND r.lot_id=m.lot_id AND r.module_id=m.module_id AND r.revision=m.current_revision "
                    "WHERE m.project_id=? AND m.lot_id=? AND m.module_id=?",
                    (scope.project_id, scope.lot_id, target_id),
                ).fetchone()
                if module is None:
                    raise NotFoundError("编辑对象不存在", field="id")
                blocks = json_load(module["blocks_index_json"], [])
                artifact_id = module["artifact_id"] or ""
                persisted = bool(blocks)
                return {"target": {"kind": kind, "id": target_id}, "revision": 1,
                        "persisted_revision": 1 if persisted else 0,
                        "is_empty_snapshot": not persisted, "risk_json": [],
                        "docx": {"artifact_id": artifact_id or "ART-MISSING", "name": "document.docx",
                                 "media_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                                 "download_url": (f"/api/v1/projects/{scope.project_id}/lots/{scope.lot_id}/artifacts/{artifact_id}"
                                                  if artifact_id else "")},
                        "blocks": blocks, "editable": True,
                        "inline_placeholders": [], "human_locked_blocks": [],
                        "_persisted": persisted, "_virtual": True}
            else:
                raise NotFoundError("编辑对象不存在", field="id")
        blocks = json_load(row["blocks_json"], [])
        return {"target": {"kind": kind, "id": target_id}, "revision": int(row["revision"]),
                "persisted_revision": int(row["revision"]), "is_empty_snapshot": False,
                "risk_json": json_load(row["risk_json"], []) if _row_has(row, "risk_json") else [],
                "docx": {"artifact_id": row["artifact_id"], "name": "document.docx",
                         "media_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                         "download_url": f"/api/v1/projects/{scope.project_id}/lots/{scope.lot_id}/artifacts/{row['artifact_id']}"},
                "blocks": blocks, "editable": True,
                "inline_placeholders": json_load(row["inline_placeholders_json"], []) if _row_has(row, "inline_placeholders_json") and row["inline_placeholders_json"] else [],
                "human_locked_blocks": json_load(row["human_locked_blocks_json"], []) if _row_has(row, "human_locked_blocks_json") and row["human_locked_blocks_json"] else [],
                "_persisted": True, "_virtual": False}
    _process_cursor_secret = secrets.token_bytes(32)

    def _cursor_secret(self) -> bytes:
        import os
        configured = os.environ.get("GAW_CURSOR_SECRET")
        return configured.encode("utf-8") if configured else self._process_cursor_secret

    def _window_cursor(self, scope: Scope, actor: ActorContext, kind: str, target_id: str,
                       revision: int, offset: int) -> str:
        raw = f"{scope.project_id}|{scope.lot_id}|{actor.operator}|{kind}|{target_id}|{revision}|{offset}"
        sig = hmac.new(self._cursor_secret(), raw.encode("utf-8"), hashlib.sha256).hexdigest()
        return base64.urlsafe_b64encode(f"{offset}:{sig}".encode("ascii")).decode("ascii").rstrip("=")

    def _decode_window_cursor(self, cursor: str, scope: Scope, actor: ActorContext, kind: str,
                              target_id: str, revision: int) -> int:
        try:
            body = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode("ascii")
            offset_text, sig = body.split(":", 1)
            offset = int(offset_text)
        except Exception:
            raise StaleRevisionError("编辑窗口游标已过期", field="cursor") from None
        raw = f"{scope.project_id}|{scope.lot_id}|{actor.operator}|{kind}|{target_id}|{revision}|{offset}"
        expected = hmac.new(self._cursor_secret(), raw.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected) or offset < 0:
            raise StaleRevisionError("编辑窗口游标已过期", field="cursor")
        return offset

    def get_editor(self, scope: Scope, actor: ActorContext, kind: str, target_id: str,
                   revision: int | None = None, *, limit: int = 150,
                   cursor: str | None = None, focus_block_id: str | None = None,
                   full: bool = False) -> dict[str, Any]:
        if kind not in {"module", "assembly"}:
            raise NotFoundError("编辑对象类型不合法", field="kind")
        if not full and not 40 <= int(limit) <= 250:
            raise InvalidInputError("编辑窗口每页必须在 40 至 250 块之间", field="limit")
        if full:
            limit = 10 ** 9
        if cursor and focus_block_id:
            raise InvalidInputError("cursor 与 focus_block_id 不能同时使用", field="focus_block_id")
        with self.repo.open(scope, actor) as (paths, conn, _repo):
            document = self._editor(conn, scope, kind, target_id, revision)
            persisted = document.pop("_persisted", False)
            virtual = document.pop("_virtual", True)
            all_blocks = document["blocks"]
            if document["docx"]["artifact_id"] == "ART-MISSING":
                data = build_docx(document["blocks"][0]["text"] if document["blocks"] else "文档",
                                  document["blocks"], kind="assembly" if kind == "assembly" else "module")
                artifact = self.artifacts.persist(scope, actor, paths, conn, data, name="document.docx")
                document["docx"] = {
                    "artifact_id": artifact["artifact_id"], "name": "document.docx",
                    "media_type": artifact["media_type"], "download_url": artifact["download_url"],
                }
                if persisted and kind == "module":
                    conn.execute(
                        "UPDATE document_module_revisions SET artifact_id=? WHERE project_id=? AND lot_id=? "
                        "AND module_id=? AND revision=(SELECT current_revision FROM document_modules "
                        "WHERE project_id=? AND lot_id=? AND module_id=?)",
                        (artifact["artifact_id"], scope.project_id, scope.lot_id, target_id,
                         scope.project_id, scope.lot_id, target_id),
                    )
            if persisted and virtual:
                existing = conn.execute(
                    "SELECT 1 FROM editor_documents WHERE project_id=? AND lot_id=? AND target_kind=? "
                    "AND target_id=? AND revision=?",
                    (scope.project_id, scope.lot_id, kind, target_id, document["revision"]),
                ).fetchone()
                if existing is None:
                    conn.execute(
                        "INSERT INTO editor_documents(project_id,lot_id,target_kind,target_id,revision,artifact_id,blocks_json,operator,created_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        (scope.project_id, scope.lot_id, kind, target_id, document["revision"],
                         document["docx"]["artifact_id"], json_dump(document["blocks"]),
                         actor.operator, iso()),
                    )
            total = len(all_blocks)
            if focus_block_id:
                start = next((i for i, block in enumerate(all_blocks)
                              if str(block.get("block_id")) == focus_block_id), None)
                if start is None:
                    raise NotFoundError("窗口定位块不存在", field="focus_block_id")
                start = max(0, min(start, max(0, total - limit)))
            elif cursor:
                start = self._decode_window_cursor(cursor, scope, actor, kind, target_id,
                                                   int(document["revision"]))
                if start >= total and total:
                    raise StaleRevisionError("编辑窗口游标已过期", field="cursor")
            else:
                start = 0
            end = min(total, start + int(limit))
            if start > 0 and all_blocks[start].get("kind") == "table_cell":
                table_id = all_blocks[start].get("table_id")
                while start > 0 and all_blocks[start - 1].get("kind") == "table_cell" \
                        and all_blocks[start - 1].get("table_id") == table_id:
                    start -= 1
            if end < total and all_blocks[end - 1].get("kind") == "table_cell":
                table_id = all_blocks[end - 1].get("table_id")
                while end < total and all_blocks[end].get("kind") == "table_cell" \
                        and all_blocks[end].get("table_id") == table_id:
                    end += 1
            prefix = "\n".join(str(block.get("text") or "") for block in all_blocks[:start])
            window_start_cp = len(prefix) + (1 if start > 0 else 0)
            document["blocks"] = all_blocks[start:end]
            document["total_blocks"] = total
            document["window_start_cp"] = window_start_cp
            document["headings"] = [{"block_id": block.get("block_id"),
                                     "level": block.get("level"), "text": block.get("text") or ""}
                                    for block in all_blocks if block.get("kind") == "heading"]
            document["risk"] = list(document.get("risk_json") or [])
            document["next_cursor"] = (self._window_cursor(scope, actor, kind, target_id,
                                                           int(document["revision"]), end)
                                       if end < total else None)
            document["previous_cursor"] = (self._window_cursor(scope, actor, kind, target_id,
                                                               int(document["revision"]), max(0, start - limit))
                                           if start > 0 else None)
            return document

    def save_editor(self, scope: Scope, actor: ActorContext, kind: str, target_id: str, body,
                    blocks: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        patch = body.block_patch if isinstance(body.block_patch, dict) else {}
        edits = patch.get("edits")
        if edits is not None and (not isinstance(edits, list) or not 1 <= len(edits) <= 200):
            raise InvalidInputError("每次块编辑必须在 1 至 200 项之间", field="block_patch")
        candidate_blocks = blocks if blocks is not None else getattr(body, "blocks", None)
        if candidate_blocks is not None and not candidate_blocks:
            raise InvalidInputError("块编辑内容不能为空", field="blocks")
        if candidate_blocks is None and not patch and not getattr(body, "unlock_block_ids", None):
            raise InvalidInputError("缺少块编辑内容", field="block_patch")
        if candidate_blocks is not None:
            validate_blocks(candidate_blocks, kind="assembly" if kind == "assembly" else "module", require_block_id=True)
        request = {"expected": body.expected_revision, "kind": kind, "target": target_id,
                   "blocks": blocks or body.block_patch}
        with self.repo.open(scope, actor) as (paths, conn, _repo):
            previous = self.repo.idempotent(conn, scope, actor, "editor.save", body.operation_key, request)
            if previous:
                return previous
            current = self._editor(conn, scope, kind, target_id, None)
            persisted = bool(current.pop("_persisted", True))
            current.pop("_virtual", True)
            current_revision = int(current["revision"])
            if persisted:
                if current_revision != body.expected_revision:
                    raise StaleRevisionError("文档已被其他人修改，请刷新后重试",
                                             details={"current_revision": current_revision})
            elif body.expected_revision not in {0, 1}:
                raise StaleRevisionError("文档已被其他人修改，请刷新后重试",
                                         details={"current_revision": current_revision})
            old_blocks_map = {str(item.get("block_id")): item for item in current["blocks"] if isinstance(item, dict)}
            updated = self._apply_patch(current["blocks"], blocks, body.block_patch)
            validate_blocks(updated, kind="assembly" if kind == "assembly" else "module", require_block_id=True)
            previous_locked_blocks = [str(item) for item in (current.get("human_locked_blocks") or [])]
            current_locked = list(previous_locked_blocks)
            unlock_ids = {str(item) for item in (getattr(body, "unlock_block_ids", None) or []) if str(item)}
            if unlock_ids and actor.actor_type != "human":
                raise ScopeDeniedError("仅具名自然人可解锁人工锁段落", field="unlock_block_ids")
            touched: list[str] = []
            edit_list = (body.block_patch or {}).get("edits") if isinstance(body.block_patch, dict) else None
            if isinstance(edit_list, list):
                touched.extend(str(item.get("block_id")) for item in edit_list if isinstance(item, dict) and item.get("block_id"))
            else:
                for block in updated:
                    bid = str(block.get("block_id") or "")
                    old_block = old_blocks_map.get(bid)
                    if old_block is None or old_block.get("text") != block.get("text") or old_block.get("kind") != block.get("kind"):
                        touched.append(bid)
            locked_skipped = 0
            if actor.actor_type != "human":
                locked_set = set(current_locked)
                preserved = []
                for block in updated:
                    bid = str(block.get("block_id") or "")
                    if bid in locked_set and bid in old_blocks_map:
                        if block.get("text") != old_blocks_map[bid].get("text"):
                            locked_skipped += 1
                        preserved.append(old_blocks_map[bid])
                    else:
                        preserved.append(block)
                updated = preserved
                new_locked = list(current_locked)
            else:
                new_locked = [bid for bid in current_locked if bid not in unlock_ids]
                if persisted:
                    for bid in touched:
                        if bid and bid not in new_locked:
                            new_locked.append(bid)
            body_links, composition = _inherit_editor_metadata(
                conn, scope, kind, target_id, int(current["revision"]), updated)
            data = build_docx(
                "文档", updated, kind="assembly" if kind == "assembly" else "module",
                image_loader=lambda artifact_id: self.core.artifacts.read_artifact(scope, artifact_id, actor),
                attachment_bindings=composition.get("bindings") or [],
            )
            artifact = self.artifacts.persist(scope, actor, paths, conn, data, name="document.docx")
            next_revision = current_revision + 1 if persisted else 1
            preview = None
            if kind == "assembly":
                preview = self.artifacts.create_preview(
                    scope, actor, paths, conn, source_artifact_id=artifact["artifact_id"],
                    docx=data, name="document.docx", source_revision=next_revision,
                )
            owner_id = target_id
            conn.execute(
                "INSERT INTO editor_documents(project_id,lot_id,target_kind,target_id,revision,artifact_id,blocks_json,body_links_json,composition_json,risk_json,inline_placeholders_json,human_locked_blocks_json,operator,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (scope.project_id, scope.lot_id, kind, owner_id, next_revision, artifact["artifact_id"],
                 json_dump(updated), json_dump(body_links), json_dump(composition),
                 json_dump(current.get("risk_json") or []), json_dump(current.get("inline_placeholders") or []),
                 json_dump(new_locked), actor.operator, iso()),
            )
            if kind == "module":
                conn.execute(
                    "UPDATE document_modules SET current_revision=current_revision+1,state='ready' "
                    "WHERE project_id=? AND lot_id=? AND module_id=?",
                    (scope.project_id, scope.lot_id, target_id),
                )
                module_row = conn.execute(
                    "SELECT * FROM document_modules WHERE project_id=? AND lot_id=? AND module_id=?",
                    (scope.project_id, scope.lot_id, target_id),
                ).fetchone()
                if module_row is not None:
                    previous = conn.execute(
                        "SELECT * FROM document_module_revisions WHERE project_id=? AND lot_id=? AND module_id=? "
                        "ORDER BY revision DESC LIMIT 1",
                        (scope.project_id, scope.lot_id, target_id),
                    ).fetchone()
                    conn.execute(
                        """INSERT INTO document_module_revisions(project_id,lot_id,module_id,revision,title,state,
                               artifact_id,source_refs_json,blocks_index_json,outline_meta_json,
                               editor_document_revision,operator,created_at)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (scope.project_id, scope.lot_id, target_id, int(module_row["current_revision"]),
                         previous["title"] if previous else "文档", "ready", artifact["artifact_id"],
                         previous["source_refs_json"] if previous else "[]",
                         json_dump(updated), previous["outline_meta_json"] if previous else None,
                         next_revision, actor.operator, iso()),
                    )
            else:
                assembly = conn.execute(
                    "SELECT * FROM assembly_versions WHERE project_id=? AND lot_id=? AND assembly_id=? ORDER BY revision DESC LIMIT 1",
                    (scope.project_id, scope.lot_id, target_id),
                ).fetchone()
                if assembly is not None:
                    conn.execute(
                        "INSERT INTO assembly_edit_revisions(project_id,lot_id,assembly_id,document_revision,base_assembly_revision,artifact_id,blocks_index_json,operator,created_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        (scope.project_id, scope.lot_id, target_id, next_revision, int(assembly["revision"]),
                         artifact["artifact_id"], json_dump(updated), actor.operator, iso()),
                    )
            self.repo.bump(conn, scope, "document_revision")
            if new_locked != previous_locked_blocks or unlock_ids:
                try:
                    self.core.workbench.events.emit(
                        conn, scope, actor, event_type="human_lock.changed",
                        module="assembly" if kind == "assembly" else "draft",
                        target_ids=[target_id], summary={"action_id": "editor.save",
                                                         "module": "assembly" if kind == "assembly" else "draft",
                                                         "revision": next_revision},
                    )
                except Exception:
                    pass
            receipt = self.repo.create_task(
                conn, scope, actor, kind="editor_save", zone_id=f"editor:{kind}:{target_id}",
                operation_key=body.operation_key, subject=(kind, target_id),
                result={"document_revision": next_revision, "artifact_id": artifact["artifact_id"],
                        "preview_id": preview["preview_id"] if preview else None,
                        "human_locked_blocks": new_locked, "locked_skipped": locked_skipped},
            )
            receipt["human_locked_blocks"] = new_locked
            receipt["locked_skipped"] = locked_skipped
            self.repo.remember(conn, scope, actor, "editor.save", body.operation_key, request, receipt, receipt["task_id"])
            return receipt

    @staticmethod
    def _apply_patch(blocks: list[dict[str, Any]], replacement: list[dict[str, Any]] | None,
                     patch: dict[str, Any] | None) -> list[dict[str, Any]]:
        if replacement:
            return replacement
        result = [dict(block) for block in blocks]
        for edit in (patch or {}).get("edits", []):
            if not isinstance(edit, dict):
                raise InvalidInputError("块编辑项必须是对象", field="block_patch")
            op = edit.get("op")
            block_id = edit.get("block_id")
            if op == "replace_text":
                for block in result:
                    if block["block_id"] == block_id and block["text"] == edit.get("expected_text"):
                        block["text"] = edit.get("text", "")
                        break
            elif op == "insert_paragraph":
                index = next((i for i, b in enumerate(result) if b["block_id"] == edit.get("after_block_id")), len(result) - 1)
                result.insert(index + 1, {"block_id": new_id("BLK"), "kind": "paragraph",
                                          "text": edit.get("text", ""), "level": None,
                                          "inline_marks": [], "paragraph_style": "plain"})
            elif op == "delete_paragraph":
                result = [block for block in result if not (
                    block["block_id"] == block_id and block["text"] == edit.get("expected_text"))]
            elif op == "set_format":
                for block in result:
                    if block["block_id"] == block_id:
                        fmt = edit.get("format", {})
                        if not isinstance(fmt, dict):
                            raise InvalidInputError("块格式必须是对象", field="block_patch")
                        if "heading_level" in fmt:
                            level = fmt["heading_level"]
                            if type(level) is not int or not 1 <= level <= 9:
                                raise InvalidInputError("标题级别必须是 1 至 9 的整数", field="block_patch")
                            block["kind"] = "heading"
                            block["level"] = level
                        if "paragraph_style" in fmt:
                            block["paragraph_style"] = fmt["paragraph_style"]
                        if "inline_marks" in fmt:
                            block["inline_marks"] = fmt["inline_marks"]
            else:
                raise InvalidInputError("未知的块编辑操作", field="block_patch")
        return result
    # -- rewrite ---------------------------------------------------------
