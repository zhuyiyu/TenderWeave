"""Workbench editing methods."""

from __future__ import annotations

from typing import Any
from core.errors import InvalidInputError, InvalidStateError
from core.models import ActorContext, Scope
from core.services.workbench.repository import StaleRevisionError, digest, iso, json_dump, json_load


_OUTLINE_LOCK_CMD = "outline.lock.state"


def _agent_use_work(code: str, msg: str) -> None:
    from core.services.outbound_http import active_engine
    if active_engine() == "agent":
        raise InvalidInputError(msg, code=code)


def outline_lock_state(conn: Any, scope: Scope) -> dict[str, Any]:
    row = conn.execute("SELECT receipt_json FROM workbench_commands WHERE project_id=? AND lot_id=? AND command=? AND operation_key='active' LIMIT 1", (scope.project_id, scope.lot_id, _OUTLINE_LOCK_CMD)).fetchone()
    return json_load(row["receipt_json"], {}) if row is not None else {"locked": False}


class EditingMixin:
    _emit_workspace_event: Any
    assembly: Any
    overrides: Any
    repo: Any

    def outline_view(self, scope: Scope, actor: ActorContext) -> dict[str, Any]:
        view = self.assembly.outline_view(scope, actor)
        with self.repo.open_readonly(scope, actor) as (_, conn, _):
            lock = outline_lock_state(conn, scope)
        return {**view, "locked": bool(lock.get("locked")), "locked_by": lock.get("locked_by"), "locked_at": lock.get("locked_at")}

    def lock_outline(self, scope: Scope, actor: ActorContext, *, locked: bool = True) -> dict[str, Any]:
        with self.repo.transaction(scope, actor) as (_, conn, _):
            rev = int(self.repo.state(conn, scope)["outline_revision"])
            rec = {"locked": bool(locked), "locked_by": actor.operator, "locked_at": iso(), "outline_revision": rev}
            conn.execute("INSERT INTO workbench_commands(project_id,lot_id,actor_subject,command,operation_key,request_digest,receipt_json,task_id,created_at) VALUES(?,?,?,?,?,?,?,NULL,?) ON CONFLICT(project_id,lot_id,actor_subject,command,operation_key) DO UPDATE SET receipt_json=excluded.receipt_json,created_at=excluded.created_at", (scope.project_id, scope.lot_id, "outline_lock", _OUTLINE_LOCK_CMD, "active", digest(rec), json_dump(rec), iso()))
        return {"ok": True, **rec, "revision": rev}

    def generate_outline(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        _agent_use_work("AGENT_OUTLINE_USE_WORK", "零 API（默认 agent）模式下请用 tw work --kind outline.plan 规划大纲（原模型批跑请显式 --engine api）")
        return self.assembly.generate_outline(scope, actor, body)

    def patch_outline(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        with self.repo.open(scope, actor) as (_, conn, _):
            lock = outline_lock_state(conn, scope)
        if lock.get("locked"):
            raise InvalidStateError("大纲已锁定，请由自然人执行 outline lock --unlock 后再修改", code="HUMAN_LOCKED_CONFLICT", details=lock)
        return self.assembly.patch_outline(scope, actor, body)

    def _module_mapped_req_ids(self, scope: Scope, actor: ActorContext, module_id: str,
                               conn: Any = None) -> list[str]:
        def _query(active_conn: Any) -> list[str]:
            rows = active_conn.execute(
                "SELECT m.module_id,m.parent_module_id,m.outline_removed_at,r.outline_meta_json "
                "FROM document_modules m JOIN document_module_revisions r "
                "ON r.project_id=m.project_id AND r.lot_id=m.lot_id AND r.module_id=m.module_id "
                "AND r.revision=m.current_revision WHERE m.project_id=? AND m.lot_id=?",
                (scope.project_id, scope.lot_id)).fetchall()
            metas: dict[str, dict[str, Any]] = {}
            children: dict[str, list[str]] = {}
            removed: set[str] = set()
            for row in rows:
                mid = str(row["module_id"])
                meta = json_load(row["outline_meta_json"], {})
                metas[mid] = meta if isinstance(meta, dict) else {}
                if row["outline_removed_at"]:
                    removed.add(mid)
                if row["parent_module_id"]:
                    children.setdefault(str(row["parent_module_id"]), []).append(mid)
            if module_id not in metas:
                return []
            out: list[str] = []
            queue = [module_id]
            seen: set[str] = set()
            while queue:
                mid = queue.pop(0)
                if mid in seen:
                    continue
                seen.add(mid)
                meta = metas.get(mid) or {}
                raw = meta.get("mapped_requirements")
                if not isinstance(raw, list):
                    raw = meta.get("mapped_requirement_ids")
                if isinstance(raw, list):
                    for item in raw:
                        value = str(item).strip()
                        if value and value not in out:
                            out.append(value)
                queue.extend(child for child in children.get(mid, []) if child not in removed)
            return out
        if conn is not None:
            return _query(conn)
        with self.repo.open_readonly(scope, actor) as (_, ro_conn, _repo):
            return _query(ro_conn)

    def _chapter_request(self, body: Any) -> dict[str, Any]:
        if hasattr(body, "model_dump"):
            return body.model_dump(mode="json")
        return dict(body) if isinstance(body, dict) else {}

    def draft_chapter(self, scope: Scope, actor: ActorContext, module_id: str, body) -> dict[str, Any]:
        from core.services.workbench.deviation.confirmation import require_answer_write_confirmation
        _agent_use_work("AGENT_DRAFT_USE_WORK", "零 API（默认 agent）模式下请用 tw work --kind draft.blocks 撰写分章（原模型批跑请显式 --engine api）")
        request = self._chapter_request(body)
        req_ids = self._module_mapped_req_ids(scope, actor, module_id)
        domain = "commercial" if str(request.get("writing_mode") or getattr(body, "writing_mode", "")) == "commercial_draft" else None
        require_answer_write_confirmation(
            self.repo, scope, actor, confirmation_id=request.get("confirmation_id"), domain=domain,
            req_ids=req_ids or None, requested_scope=request.get("scope"))
        result = self.assembly.draft_chapter(scope, actor, module_id, body)
        self._emit_workspace_event(scope, actor, "draft.updated", "draft", [module_id], {"changed_count": 1})
        return result

    def apply_chapter(self, scope: Scope, actor: ActorContext, module_id: str, task_id: str, body) -> dict[str, Any]:
        from core.services.workbench.deviation.confirmation import require_answer_write_confirmation
        request = self._chapter_request(body)
        req_ids = self._module_mapped_req_ids(scope, actor, module_id)
        cid = request.get("confirmation_id")
        require_answer_write_confirmation(
            self.repo, scope, actor, confirmation_id=cid, req_ids=req_ids or None,
            requested_scope=request.get("scope"))
        prepared = None
        with self.repo.open(scope, actor) as (_, conn, _repo):
            row = conn.execute(
                "SELECT revision,blocks_json FROM editor_documents WHERE project_id=? AND lot_id=? "
                "AND target_kind='module' AND target_id=? ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, module_id),
            ).fetchone()
            existing_blocks = json_load(row["blocks_json"], []) if row is not None else []
            live_doc_rev = int(row["revision"]) if row is not None else 0
            state = self.repo.state(conn, scope)
            mod_row = conn.execute("SELECT current_revision FROM document_modules WHERE project_id=? AND lot_id=? AND module_id=?", (scope.project_id, scope.lot_id, module_id)).fetchone()
            task = conn.execute(
                "SELECT result_json FROM workbench_tasks WHERE project_id=? AND lot_id=? AND task_id=? "
                "AND kind='chapter_draft'",
                (scope.project_id, scope.lot_id, task_id),
            ).fetchone()
        candidate = json_load(task["result_json"], {}) if task is not None else {}
        candidate = candidate.get("chapter_candidate") or {}
        cand_doc_rev = int(candidate.get("document_revision", -1))
        if candidate and (candidate.get("module_revision") != (int(mod_row["current_revision"]) if mod_row is not None else 0) or candidate.get("baseline_revision") != int(state["baseline_revision"]) or candidate.get("outline_revision") != int(state["outline_revision"]) or not (cand_doc_rev in {0, 1} if live_doc_rev == 0 else cand_doc_rev == live_doc_rev)):
            raise StaleRevisionError("起草候选已过期或目标已变化，请重新生成")
        blocking_count = int((candidate.get("rules") or {}).get("blocking_count") or 0)
        if any(str(block.get("text") or "").strip() for block in existing_blocks) or blocking_count:
            risk_summary = (
                "AI 起草候选存在写章红线/阻断项，采纳将写入未经修正的正文，请核对后确认。"
                if blocking_count
                else "AI 起草候选将覆盖当前章节正文，请核对条款映射、数值、责任主体与证据引用。"
            )
            risks = (
                [{"code": "BLOCKING_CHAPTER_TEXT", "summary": "候选存在写章合规阻断项"}]
                if blocking_count
                else [{"code": "REPLACE_AI_TEXT", "summary": "AI 候选覆盖已有章节正文"}]
            )
            prepared = self.overrides.challenge(
                scope,
                actor,
                action="replace_ai_text",
                target_type="module",
                target_id=module_id,
                target_revision=max(1, int(body.expected_document_revision)),
                risk_summary=risk_summary,
                risks=risks,
                operation_key=body.operation_key,
                request={
                    "module_id": module_id,
                    "task_id": task_id,
                    "expected_document_revision": body.expected_document_revision,
                    "expected_module_revision": body.expected_module_revision,
                },
                confirmation=body.confirmation,
            )
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            require_answer_write_confirmation(
                self.repo, scope, actor, conn=conn, confirmation_id=cid,
                req_ids=req_ids or None, requested_scope=request.get("scope"))
            module_row = conn.execute(
                "SELECT human_locked FROM document_modules WHERE project_id=? AND lot_id=? AND module_id=?",
                (scope.project_id, scope.lot_id, module_id)).fetchone()
            if module_row is not None and bool(module_row["human_locked"]):
                raise InvalidStateError("目标章节已人工锁定，拒绝自动发布", code="HUMAN_LOCKED_CONFLICT",
                                        details={"module_id": module_id})
            editor_lock = conn.execute(
                "SELECT human_locked_blocks_json FROM editor_documents WHERE project_id=? AND lot_id=? "
                "AND target_kind='module' AND target_id=? ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, module_id)).fetchone()
            locked_blocks = json_load(editor_lock["human_locked_blocks_json"], []) if editor_lock is not None else []
            if isinstance(locked_blocks, list) and locked_blocks:
                raise InvalidStateError("目标章节存在人工锁定段落，拒绝自动发布", code="HUMAN_LOCKED_CONFLICT",
                                        details={"module_id": module_id,
                                                 "locked_block_ids": [str(item) for item in locked_blocks[:50]]})
            result = self.assembly.apply_chapter(scope, actor, module_id, task_id, body)
            self.overrides.commit(prepared, scope, actor)
        self._emit_workspace_event(scope, actor, "draft.updated", "draft", [module_id], {"changed_count": 1})
        return result

    def attachment_view(
        self, scope: Scope, actor: ActorContext, kind: str, target_id: str, revision: int | None = None
    ) -> dict[str, Any]:
        return self.assembly.attachment_view(scope, actor, kind, target_id, revision)

    def compose_attachments(self, scope: Scope, actor: ActorContext, kind: str, target_id: str, body) -> dict[str, Any]:
        with self.repo.heavy():
            return self.assembly.compose_attachments(scope, actor, kind, target_id, body)

    def patch_attachments(self, scope: Scope, actor: ActorContext, kind: str, target_id: str, body) -> dict[str, Any]:
        with self.repo.heavy():
            return self.assembly.patch_attachments(scope, actor, kind, target_id, body)

    def modules(self, scope: Scope, actor: ActorContext) -> dict[str, Any]:
        return self.assembly.list_modules(scope, actor)

    def assemblies(
        self, scope: Scope, actor: ActorContext, cursor: str | None = None, limit: int = 50
    ) -> dict[str, Any]:
        return self.assembly.list_assemblies(scope, actor, cursor=cursor, limit=limit)

    def assembly_view(
        self, scope: Scope, actor: ActorContext, assembly_id: str, revision: int | None = None
    ) -> dict[str, Any]:
        return self.assembly.get_assembly(scope, actor, assembly_id, revision)

    def create_assembly(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        with self.repo.heavy():
            return self._create_assembly(scope, actor, body)

    def _create_assembly(self, scope: Scope, actor: ActorContext, body) -> dict[str, Any]:
        prepared = None
        if body.mode == "replace":
            self.assembly.get_assembly(scope, actor, body.base.assembly_id, body.base.revision)
            prepared = self.overrides.challenge(
                scope,
                actor,
                action="replace_existing_version",
                target_type="assembly_version",
                target_id=body.base.assembly_id,
                target_revision=body.base.revision,
                risk_summary="将重新生成并覆盖该合稿标签的当前内容，历史快照仍会保留。",
                risks=[{"code": "REPLACE_EXISTING_VERSION", "summary": "覆盖现有合稿版本"}],
                operation_key=body.operation_key,
                request=body.model_dump(mode="json"),
                confirmation=body.confirmation,
            )
        with self.repo.transaction(scope, actor):
            result = self.assembly.create_assembly(scope, actor, body)
            self.overrides.commit(prepared, scope, actor)
        return result

    def editor(
        self, scope: Scope, actor: ActorContext, kind: str, target_id: str, revision: int | None = None, **kwargs
    ) -> dict[str, Any]:
        return self.assembly.get_editor(scope, actor, kind, target_id, revision, **kwargs)

    def save_editor(
        self,
        scope: Scope,
        actor: ActorContext,
        kind: str,
        target_id: str,
        body,
        blocks: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if kind == "assembly":
            with self.repo.heavy():
                return self.assembly.save_editor(scope, actor, kind, target_id, body, blocks)
        return self.assembly.save_editor(scope, actor, kind, target_id, body, blocks)

    def suggest_rewrite(self, scope: Scope, actor: ActorContext, kind: str, target_id: str, body) -> dict[str, Any]:
        _agent_use_work("AGENT_REWRITE_USE_WORK", "零 API（默认 agent）模式下请用 tw work --kind draft.rewrite 改写局部块（原模型批跑请显式 --engine api）")
        return self.assembly.suggest_rewrite(scope, actor, kind, target_id, body)

    def suggestion(
        self, scope: Scope, actor: ActorContext, kind: str, target_id: str, suggestion_id: str
    ) -> dict[str, Any]:
        return self.assembly.get_suggestion(scope, actor, kind, target_id, suggestion_id)

    def apply_rewrite(
        self, scope: Scope, actor: ActorContext, kind: str, target_id: str, suggestion_id: str, body
    ) -> dict[str, Any]:
        if kind == "assembly":
            with self.repo.heavy():
                return self._apply_rewrite(scope, actor, kind, target_id, suggestion_id, body)
        return self._apply_rewrite(scope, actor, kind, target_id, suggestion_id, body)

    def _apply_rewrite(
        self, scope: Scope, actor: ActorContext, kind: str, target_id: str, suggestion_id: str, body
    ) -> dict[str, Any]:
        suggestion = self.assembly.get_suggestion(scope, actor, kind, target_id, suggestion_id)
        prepared = self.overrides.challenge(
            scope,
            actor,
            action="replace_ai_text",
            target_type="rewrite_suggestion",
            target_id=suggestion_id,
            target_revision=body.expected_revision,
            risk_summary="将用 AI 改写结果替换当前正文选区，请核对数值、责任主体与证据引用未被改弱。",
            risks=suggestion.get("risks", []) or [{"code": "REPLACE_AI_TEXT", "summary": "AI 改写覆盖正文"}],
            operation_key=body.operation_key,
            request={"target": target_id, "expected": body.expected_revision, "suggestion_id": suggestion_id},
            confirmation=body.confirmation,
        )
        with self.repo.transaction(scope, actor):
            result = self.assembly.apply_rewrite(scope, actor, kind, target_id, suggestion_id, body)
            self.overrides.commit(prepared, scope, actor)
        return result

    def undo_rewrite(
        self, scope: Scope, actor: ActorContext, kind: str, target_id: str, suggestion_id: str, body
    ) -> dict[str, Any]:
        if kind == "assembly":
            with self.repo.heavy():
                return self.assembly.undo_rewrite(scope, actor, kind, target_id, suggestion_id, body)
        return self.assembly.undo_rewrite(scope, actor, kind, target_id, suggestion_id, body)
