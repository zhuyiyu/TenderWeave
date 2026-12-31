"""REQ-08 layered rubric checklist audit: 4 checklist items, zero scores, <=2 rounds."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from core.errors import InvalidInputError, NotFoundError
from core.models import ActorContext, Scope
from core.services.workbench.llm_client import CallContext, ChatMessage
from core.services.workbench.repository import WorkbenchRepository, iso, json_dump, json_load, new_id
from core.contracts.receipt import anomaly

_CRITERIA = (
    "scoring_point_grounded", "no_generic_boilerplate",
    "cross_module_consistency", "no_ungrounded_fabrication",
)


class _RubricItemOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    criterion_id: Literal[
        "scoring_point_grounded", "no_generic_boilerplate",
        "cross_module_consistency", "no_ungrounded_fabrication",
    ]
    status: Literal["pass", "shallow", "missing"]
    block_id: str | None = None
    scoring_ref: str | None = None
    finding: str = ""
    strengthen_hint: str = ""


class _RubricChecklistOut(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[_RubricItemOut] = Field(default_factory=list, max_length=4)


class RubricAuditService:
    def __init__(self, core: Any, *, repo: WorkbenchRepository | None = None) -> None:
        self.core = core
        self.repo = repo or WorkbenchRepository(core.projects_root, getattr(core, "storage_backend", None))

    def _validate_rounds(self, max_rounds: int) -> int:
        if type(max_rounds) is not int or max_rounds < 1 or max_rounds > 2:
            raise InvalidInputError("--max-rounds 仅允许 1 或 2（防空转硬上限）", field="max_rounds")
        return max_rounds

    def get_module_rubric(self, scope: Scope, actor: ActorContext, module_id: str) -> dict[str, Any]:
        import re
        if not str(module_id or "").strip():
            raise InvalidInputError("缺少 module_id", field="module_id")
        with self.repo.open_readonly(scope, actor) as (_paths, conn, _repo):
            module = conn.execute(
                "SELECT module_id,current_revision FROM document_modules "
                "WHERE project_id=? AND lot_id=? AND module_id=? AND outline_removed_at IS NULL",
                (scope.project_id, scope.lot_id, module_id)).fetchone()
            if module is None:
                raise NotFoundError("章节不存在", field="module_id")
            editor = conn.execute(
                "SELECT revision,blocks_json FROM editor_documents "
                "WHERE project_id=? AND lot_id=? AND target_kind='module' AND target_id=? "
                "ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, module_id)).fetchone()
            revision = int(editor["revision"]) if editor is not None else 0
            blocks = json_load(editor["blocks_json"], []) if editor is not None else []
            latest = conn.execute(
                "SELECT audit_id,round_no,quality_gate,checklist_json,circuit_breaker_tripped,created_at "
                "FROM rubric_audit_runs WHERE project_id=? AND lot_id=? AND module_id=? "
                "ORDER BY created_at DESC, round_no DESC LIMIT 1",
                (scope.project_id, scope.lot_id, module_id)).fetchone()
            req_count_row = conn.execute(
                "SELECT COUNT(*) AS c FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1",
                (scope.project_id, scope.lot_id)).fetchone()
            requirement_count = int(req_count_row["c"] or 0) if req_count_row is not None else 0
        if latest is not None:
            checklist = json_load(latest["checklist_json"], []) or []
            if isinstance(checklist, dict):
                checklist = checklist.get("items") or checklist.get("checklist") or []
            items = [dict(item) for item in checklist if isinstance(item, dict)]
            return {
                "module_id": module_id, "document_revision": revision, "has_audit": True,
                "audit_id": latest["audit_id"], "round_no": int(latest["round_no"]),
                "quality_gate": latest["quality_gate"],
                "circuit_breaker_tripped": bool(latest["circuit_breaker_tripped"]),
                "items": items, "checklist": items,
            }
        block_text = "\n".join(str(item.get("text") or "") for item in blocks
                               if isinstance(item, dict)).strip()
        has_blocks = bool(block_text)
        has_placeholder = bool(re.search(r"\{\{[^}]+\}\}|\[待填|TODO|待补充", block_text))
        items = [
            {"criterion_id": "completeness",
             "status": "pass" if has_blocks and requirement_count else ("shallow" if has_blocks else "missing"),
             "block_id": None, "scoring_ref": None,
             "finding": "章节已有正文且存在可对照招标要求" if has_blocks and requirement_count else (
                 "章节正文尚未绑定招标要求，请核对评分点落地" if has_blocks else "章节暂无正文"),
             "strengthen_hint": "逐项对照评分点补充量化响应与出处"},
            {"criterion_id": "consistency", "status": "pass" if has_blocks else "missing",
             "block_id": None, "scoring_ref": None,
             "finding": "正文已就绪，等待与偏离表口径核对" if has_blocks else "章节暂无正文",
             "strengthen_hint": "核对型号、参数、工期与偏离表一致性"},
            {"criterion_id": "format",
             "status": "missing" if has_placeholder else ("pass" if has_blocks else "missing"),
             "block_id": None, "scoring_ref": None,
             "finding": "检出待填占位或红字残留，请清理" if has_placeholder else (
                 "未检出待填占位与红字残留" if has_blocks else "章节暂无正文"),
             "strengthen_hint": "清理占位符并统一版式"},
            {"criterion_id": "style", "status": "pass" if has_blocks else "missing",
             "block_id": None, "scoring_ref": None,
             "finding": "正文已就绪，等待风格规则复核" if has_blocks else "章节暂无正文",
             "strengthen_hint": "按生效风格规则检查措辞与句式"},
        ]
        return {
            "module_id": module_id, "document_revision": revision, "has_audit": False,
            "audit_id": None, "round_no": 0, "quality_gate": "warn",
            "circuit_breaker_tripped": False, "items": items, "checklist": items,
        }

    def audit_module(self, scope: Scope, actor: ActorContext, module_id: str, *,
                     max_rounds: int = 2, operation_key: str | None = None) -> dict[str, Any]:
        from core.services.outbound_http import active_engine
        if active_engine() == "agent":
            raise InvalidInputError("零 API（默认 agent）模式下请用 tw work --kind draft.rubric 复核评分覆盖（原模型路径请显式 --engine api）", code="AGENT_RUBRIC_USE_WORK")
        max_rounds = self._validate_rounds(max_rounds)
        with self.repo.open(scope, actor) as (_paths, conn, _repo):
            module = conn.execute(
                "SELECT m.module_id,m.current_revision,r.title,r.outline_meta_json "
                "FROM document_modules m JOIN document_module_revisions r "
                "ON r.project_id=m.project_id AND r.lot_id=m.lot_id AND r.module_id=m.module_id "
                "AND r.revision=m.current_revision WHERE m.project_id=? AND m.lot_id=? AND m.module_id=?",
                (scope.project_id, scope.lot_id, module_id)).fetchone()
            if module is None:
                raise NotFoundError("章节不存在", field="module_id")
            editor = conn.execute(
                "SELECT revision,blocks_json,inline_placeholders_json FROM editor_documents "
                "WHERE project_id=? AND lot_id=? AND target_kind='module' AND target_id=? "
                "ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, module_id)).fetchone()
            blocks = json_load(editor["blocks_json"], []) if editor is not None else []
            document_revision = int(editor["revision"]) if editor is not None else 0
            meta = json_load(module["outline_meta_json"], {}) or {}
            mapped = list(meta.get("mapped_requirements") or meta.get("mapped_requirement_ids") or [])
            reqs = []
            for req in conn.execute(
                    "SELECT req_id,title,source_quote,score_points,requirement_level,body_json "
                    "FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1 "
                    "ORDER BY COALESCE(source_order,2147483647),req_id",
                    (scope.project_id, scope.lot_id)).fetchall():
                if mapped and str(req["req_id"]) not in {str(item) for item in mapped}:
                    continue
                reqs.append({
                    "req_id": str(req["req_id"]), "title": str(req["title"] or ""),
                    "source_quote": str(req["source_quote"] or "")[:600],
                    "score_points": req["score_points"],
                    "requirement_level": str(req["requirement_level"] or "normal"),
                })
            previous = conn.execute(
                "SELECT MAX(round_no) AS max_round FROM rubric_audit_runs "
                "WHERE project_id=? AND lot_id=? AND module_id=? AND document_revision=?",
                (scope.project_id, scope.lot_id, module_id, document_revision)).fetchone()
            prev_round = int(previous["max_round"] or 0) if previous is not None else 0
            round_no = min(2, max(1, prev_round + 1))

        block_lines = []
        for block in blocks if isinstance(blocks, list) else []:
            if not isinstance(block, dict):
                continue
            block_lines.append(
                f"[{block.get('block_id') or 'BLK'}] {block.get('kind') or 'paragraph'}: "
                f"{str(block.get('text') or '')[:1200]}")
        user_payload = (
            "<TENDER_EXPLICIT_REQUIREMENTS>\n"
            + "\n".join(f"- {item['req_id']} {item['title']} 评分:{item['score_points']} "
                        f"{item['source_quote']}" for item in reqs[:20])
            + "\n</TENDER_EXPLICIT_REQUIREMENTS>\n<TARGET_ARTIFACT_SNAPSHOT>\n"
            + "\n".join(block_lines[:80])
            + "\n</TARGET_ARTIFACT_SNAPSHOT>\n"
            "请严格按 4 项清单输出状态 pass|shallow|missing；严禁输出任何数字分数、评分或评级。"
        )
        messages = [
            ChatMessage("system", "你是受控的评分细则清单审查器。只输出 4 项清单状态，绝不打分。"),
            ChatMessage("user", user_payload[:24000]),
        ]
        context = CallContext(
            scope=scope, actor=actor, request_id=operation_key or new_id("OP"),
            task_call_kind="draft_audit_rubric",
        )
        response = self.core.workbench.llm.chat_json_sync(
            "bid_review", messages, _RubricChecklistOut, context=context, max_output_tokens=None)
        value = getattr(response, "value", response)
        if isinstance(value, dict):
            value = _RubricChecklistOut.model_validate(value)
        def _as_dict(item: Any) -> dict[str, Any]:
            if hasattr(item, "model_dump"):
                return item.model_dump()
            if isinstance(item, dict):
                return dict(item)
            if hasattr(item, "__dict__"):
                return dict(vars(item))
            return {}
        raw_items = [_as_dict(item) for item in (value.items if hasattr(value, "items") else [])]
        # Enforce all four canonical criteria, no scores, max 4 entries.
        by_criterion = {str(item.get("criterion_id")): item for item in raw_items}
        checklist: list[dict[str, Any]] = []
        for criterion in _CRITERIA:
            item = by_criterion.get(criterion)
            if item is None:
                item = {"criterion_id": criterion, "status": "missing", "block_id": None,
                        "scoring_ref": None, "finding": "模型未返回该项审查结果",
                        "strengthen_hint": "请重新补强该评分点或人工复核"}
            cleaned = {
                "criterion_id": criterion, "status": item.get("status", "missing"),
                "block_id": item.get("block_id"), "scoring_ref": item.get("scoring_ref"),
                "finding": str(item.get("finding") or "")[:500],
                "strengthen_hint": str(item.get("strengthen_hint") or "")[:500],
            }
            checklist.append(cleaned)
        unresolved = [item for item in checklist if item["status"] in {"shallow", "missing"}]
        circuit = bool(unresolved) and round_no >= max_rounds
        quality_gate = "pass" if not unresolved else "warn"
        log_id = str(getattr(getattr(response, "invocation", None), "log_id", "") or "")
        audit_id = new_id("RUB")
        now = iso()
        anomalies = []
        next_actions: list[dict[str, Any]] = []
        if unresolved:
            first = unresolved[0]
            anomalies.append(anomaly(
                "RUBRIC_SHALLOW_OR_MISSING", target_id=str(first.get("block_id") or module_id),
                evidence=f"第 {round_no} 轮仍有 {len(unresolved)} 项 shallow/missing："
                         f"{','.join(item['criterion_id'] for item in unresolved)}"))
            if circuit:
                next_actions.append({
                    "actor": "human",
                    "command": f"人工复核章节 {module_id} 的评分细则清单",
                    "reason": "连续 2 轮仍有 shallow/missing，熔断停机交人工决策",
                })
            else:
                next_actions.append({
                    "actor": "agent",
                    "command": f"tw draft rewrite --module {module_id}",
                    "reason": "按 strengthen_hint 定点补强评分细则落地点后再次 audit-rubric",
                })
        with self.repo.transaction(scope, actor) as (_paths, conn, _repo):
            conn.execute(
                "INSERT INTO rubric_audit_runs(org_id,project_id,lot_id,audit_id,module_id,"
                "document_revision,round_no,max_rounds,quality_gate,checklist_json,invocation_log_id,"
                "circuit_breaker_tripped,created_by,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (str(getattr(scope, "org_id", "default") or "default"), scope.project_id, scope.lot_id,
                 audit_id, module_id, document_revision, round_no, max_rounds, quality_gate,
                 json_dump(checklist), log_id or None, 1 if circuit else 0,
                 actor.operator, now),
            )
        return {
            "audit_id": audit_id, "module_id": module_id, "document_revision": document_revision,
            "round_no": round_no, "max_rounds": max_rounds, "quality_gate": quality_gate,
            "checklist": checklist, "circuit_breaker_tripped": circuit,
            "anomalies": anomalies, "next_actions": next_actions,
            "invocation_log_ids": [log_id] if log_id else [],
            "task_call_kind": "draft_audit_rubric",
            "exit_code": 5 if quality_gate == "warn" else 0,
        }

    def save_agent_audit(self, conn: Any, scope: Scope, actor: ActorContext, module_id: str, checklist: list[dict[str, Any]], *, coverage: list[dict[str, Any]] | None = None, max_rounds: int = 2) -> dict[str, Any]:
        """Persist a host-reviewed zero-API checklist into rubric_audit_runs on caller's transaction."""
        max_rounds = self._validate_rounds(max_rounds)
        editor = conn.execute("SELECT revision FROM editor_documents WHERE project_id=? AND lot_id=? AND target_kind='module' AND target_id=? ORDER BY revision DESC LIMIT 1", (scope.project_id, scope.lot_id, module_id)).fetchone()
        document_revision = int(editor["revision"]) if editor is not None else 0
        by_criterion = {str(item.get("criterion_id")): item for item in checklist if isinstance(item, dict)}
        clean = []
        for criterion in _CRITERIA:
            item = by_criterion.get(criterion) or {}
            status = str(item.get("status") or "missing")
            clean.append({"criterion_id": criterion, "status": status if status in {"pass", "shallow", "missing"} else "missing", "block_id": item.get("block_id"), "scoring_ref": item.get("scoring_ref"), "finding": str(item.get("finding") or "")[:500], "strengthen_hint": str(item.get("strengthen_hint") or "")[:500]})
        unresolved = [item for item in clean if item["status"] in {"shallow", "missing"}]
        previous = conn.execute("SELECT MAX(round_no) AS max_round FROM rubric_audit_runs WHERE project_id=? AND lot_id=? AND module_id=? AND document_revision=?", (scope.project_id, scope.lot_id, module_id, document_revision)).fetchone()
        round_no = min(2, max(1, (int(previous["max_round"] or 0) if previous is not None else 0) + 1))
        circuit, quality_gate, audit_id = bool(unresolved) and round_no >= max_rounds, "pass" if not unresolved else "warn", new_id("RUB")
        conn.execute("INSERT INTO rubric_audit_runs(org_id,project_id,lot_id,audit_id,module_id,document_revision,round_no,max_rounds,quality_gate,checklist_json,invocation_log_id,circuit_breaker_tripped,created_by,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (str(getattr(scope, "org_id", "default") or "default"), scope.project_id, scope.lot_id, audit_id, module_id, document_revision, round_no, max_rounds, quality_gate, json_dump(clean), None, 1 if circuit else 0, actor.operator, iso()))
        return {"audit_id": audit_id, "module_id": module_id, "document_revision": document_revision, "round_no": round_no, "max_rounds": max_rounds, "quality_gate": quality_gate, "checklist": clean, "coverage": coverage or [], "circuit_breaker_tripped": circuit, "invocation_log_ids": [], "generation_mode": "agent"}
    def audit_core_modules(self, scope: Scope, actor: ActorContext, *,
                           module_ids: list[str] | None = None,
                           max_rounds: int = 2) -> dict[str, Any]:
        max_rounds = self._validate_rounds(max_rounds)
        with self.repo.open(scope, actor) as (_paths, conn, _repo):
            if module_ids:
                ids = list(module_ids)
            else:
                rows = conn.execute(
                    "SELECT m.module_id,r.outline_meta_json FROM document_modules m "
                    "JOIN document_module_revisions r ON r.project_id=m.project_id AND r.lot_id=m.lot_id "
                    "AND r.module_id=m.module_id AND r.revision=m.current_revision "
                    "WHERE m.project_id=? AND m.lot_id=? AND m.outline_removed_at IS NULL "
                    "ORDER BY m.ordinal,m.module_id",
                    (scope.project_id, scope.lot_id)).fetchall()
                ids = [str(row["module_id"]) for row in rows]
        if not ids:
            return {"items": [], "quality_gate": "pass", "anomalies": [], "next_actions": [],
                    "exit_code": 0}
        results: list[dict[str, Any] | None] = [None] * len(ids)

        def _work(index: int, mid: str) -> tuple[int, dict[str, Any]]:
            return index, self.audit_module(scope, actor, mid, max_rounds=max_rounds)

        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(_work, index, mid) for index, mid in enumerate(ids)]
            for future in futures:
                index, value = future.result()
                results[index] = value
        items = [item for item in results if item is not None]
        anomalies = [anom for item in items for anom in item.get("anomalies") or []]
        actions = [act for item in items for act in item.get("next_actions") or []]
        gate = "fail" if any(item["quality_gate"] == "fail" for item in items) else (
            "warn" if any(item["quality_gate"] == "warn" for item in items) else "pass")
        return {"items": items, "quality_gate": gate, "anomalies": anomalies,
                "next_actions": actions, "exit_code": 5 if gate == "warn" else 0}
