from __future__ import annotations

import re
from typing import Any
from core.errors import InvalidInputError, InvalidStateError
from core.models import ActorContext, Scope
from core.services.workbench.repository import StaleRevisionError, iso, json_dump, json_load, new_id
from .risk import (
    _DRAFT_BATCH_SIZE,
    _DRAFT_WORKERS,
    _DeviationBase,
    _FLAG_VERDICT,
    _clean_draft_response,
    _fallback_declarative_response,
    _has_col,
    _strip_response_style,
)


def _apply_draft_gate(
    payload: dict[str, Any], *, project_id: str, lot_id: str, kind: str = "all"
) -> None:
    """未完成草拟回执不得报 pass/空 next_actions；统一写入 warn/fail 与续跑提示。"""
    nested_raw = payload.get("result")
    nested: dict[str, Any] = nested_raw if isinstance(nested_raw, dict) else {}
    view: dict[str, Any] = {**nested, **payload}
    progress_raw = view.get("progress_json")
    progress: dict[str, Any] = progress_raw if isinstance(progress_raw, dict) else {}
    paused_states = {"paused_timeout", "paused_error", "running"}
    status = str(view.get("checkpoint_status") or view.get("status") or "")
    try:
        total = int(view.get("total_rows") or progress.get("total_rows") or 0)
        raw_done = view.get("completed_rows")
        if raw_done is None:
            raw_done = progress.get("completed_rows", view.get("updated_count", 0))
        completed = int(raw_done or 0)
        failed_count = int(progress.get("failed_rows") or 0)
    except (TypeError, ValueError):
        total, completed, failed_count = 0, 0, 0
    raw_failed = view.get("failed_rows") or view.get("failed_batches") or []
    failed = raw_failed if isinstance(raw_failed, list) else []
    incomplete = (
        status in paused_states
        or str(progress.get("status") or "") in paused_states
        or bool(failed)
        or failed_count > 0
        or (total > 0 and completed < total)
    )
    if not incomplete:
        payload.setdefault("quality_gate", "pass")
        payload.setdefault("next_actions", [])
        return
    gate = "fail" if completed <= 0 or payload.get("quality_gate") == "fail" else "warn"
    payload["quality_gate"] = gate
    raw_codes = progress.get("failed_codes")
    code_list = raw_codes if isinstance(raw_codes, list) else []
    codes = sorted({str(c) for c in code_list if c} | {
        str(item.get("code")) for item in failed if isinstance(item, dict) and item.get("code")
    })
    raw_warnings = payload.get("warnings")
    warnings = list(raw_warnings) if isinstance(raw_warnings, list) else []
    marker = f"已完成 {completed}/{total} 行"
    if not any(marker in str(item) for item in warnings):
        warnings.append(
            f"偏离表草拟未全部完成（{marker}"
            + (f"，失败/超时错误码：{'、'.join(codes)}" if codes else "")
            + "），请按 next_actions 带 --resume 续跑后再核验；未完成前不得视为通过。"
        )
    payload["warnings"] = warnings
    raw_actions = payload.get("next_actions")
    actions = [dict(item) for item in raw_actions if isinstance(item, dict)] if isinstance(raw_actions, list) else []
    if not any(
        "deviation draft" in str(item.get("command") or "") and "--resume" in str(item.get("command") or "")
        for item in actions
    ):
        actions.append({
            "action": "deviation_draft",
            "command": f"tw --json deviation draft -p {project_id} -l {lot_id} --kind {kind} --resume --wait",
            "reason": "单批超时或未完成批次已留待续跑，继续完成剩余条款后再核验",
        })
    payload["next_actions"] = actions


class _DeviationDraftMixin(_DeviationBase):
    def generate_frame(self, scope: Scope, actor: ActorContext, operation_key: str | None = None) -> dict[str, Any]:
        self.generate(scope, actor, {"mode": "empty", "operation_key": operation_key})
        return self.view(scope, actor, limit=10000)

    def generate(self, scope: Scope, actor: ActorContext, body: Any) -> dict[str, Any]:
        request = body.model_dump(mode="json") if hasattr(body, "model_dump") else dict(body or {})
        mode = request.get("mode") or "empty"
        if mode not in {"empty", "ai_draft"}:
            raise InvalidInputError("生成模式不合法", field="mode")
        from core.services.workbench.deviation.confirmation import require_deviation_write_confirmation
        gate_domain = str(request.get("domain") or "both")
        if gate_domain in {"all", "none", ""}:
            gate_domain = "both"
        gate_req_ids = list(request.get("row_ids") or []) or None
        gate_confirmation_id = request.get("confirmation_id")
        if mode != "empty":
            require_deviation_write_confirmation(
                self.repo, scope, actor, confirmation_id=gate_confirmation_id, domain=gate_domain,
                req_ids=gate_req_ids, check_all=not bool(gate_req_ids),
            )
        prompt_bundle = self.core.settings.operation_writing_prompt("deviation_draft") if mode == "ai_draft" else None
        prefix = request.get("response_prefix")
        if prompt_bundle is not None:
            request["prompt_settings_revision"] = prompt_bundle.settings_revision
        if mode == "empty" and prefix:
            raise InvalidInputError("空表模式不接受应答前缀", field="response_prefix")
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            if mode != "empty":
                require_deviation_write_confirmation(
                    self.repo, scope, actor, conn=conn, confirmation_id=gate_confirmation_id,
                    domain=gate_domain, req_ids=gate_req_ids, check_all=not bool(gate_req_ids),
                )
            op = request.get("operation_key")
            if op:
                previous = self.repo.idempotent(conn, scope, actor, "deviation.frame", op, request)
                if previous:
                    return previous
            self._sync_projection(conn, scope)
            state = self.repo.state(conn, scope)
            if request.get("expected_deviation_revision") is not None:
                self._check_revision(conn, scope, request["expected_deviation_revision"])
            if request.get("expected_baseline_revision") is not None and int(
                request["expected_baseline_revision"]
            ) != int(state["baseline_revision"]):
                raise StaleRevisionError(
                    "招标基线已更新，请刷新后重试", details={"current_revision": int(state["baseline_revision"])}
                )
            domain = request.get("domain")
            if domain == "both":
                domain = None
            if domain not in {None, "technical", "commercial"}:
                raise InvalidInputError("偏离表领域不合法", field="domain")
            req_sql = (
                "SELECT * FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1 "
                "AND req_id NOT IN (SELECT req_id FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? "
                "AND req_id IS NOT NULL)"
            )
            req_params: list[Any] = [scope.project_id, scope.lot_id, scope.project_id, scope.lot_id]
            if domain:
                req_sql += " AND requirement_domain=?"
                req_params.append(domain)
            req_sql += " ORDER BY COALESCE(source_order, 999999999), req_id"
            requirements = conn.execute(req_sql, tuple(req_params)).fetchall()
            created = 0
            for requirement in requirements:
                row_id = new_id("ROW")
                quote_text = requirement["source_quote"] or ""
                marker = next((m for m in ("★", "▲") if m in quote_text), None) or (
                    "#" if re.search(r"(?<![\w/])[#＃](?![0-9A-Fa-f]{3,8}\b)", quote_text) else None
                )
                req_body = json_load(requirement["body_json"], {}) or {}
                owner_row = conn.execute(
                    "SELECT owner FROM vendor_assignments_v11 WHERE project_id=? AND lot_id=? AND req_id=?",
                    (scope.project_id, scope.lot_id, requirement["req_id"]),
                ).fetchone()
                owner = (
                    owner_row["owner"]
                    if owner_row and owner_row["owner"] in {"vendor", "bidder", "business"}
                    else "bidder"
                )
                body_json = {
                    "section_path": requirement["clause_label"] or "",
                    "requirement_text": requirement["source_quote"],
                    "concise_item_name": requirement["title"],
                    "original_marker": marker,
                    "owner": owner,
                    "importance_level": requirement["requirement_level"],
                    "deviation_flag": None,
                    "deviation_note": "",
                    "readiness_color": "red_pending",
                    "red_reason": "尚未作答，待补充原厂依据",
                    "display_order": self._default_order(conn, scope),
                    "requirement_refs": [],
                    "domain": requirement["requirement_domain"],
                    "product_group": req_body.get("product_group") or requirement["title"] or "",
                }
                self._write_row(
                    conn,
                    scope,
                    actor,
                    row_id,
                    requirement["req_id"],
                    int(requirement["revision"]),
                    body_json,
                    response_text="",
                    verdict="unfilled",
                )
                created += 1
            self._last_draft_checkpoint = None
            if mode == "ai_draft":
                from core.storage.business import commit_transaction

                commit_transaction(conn)  # release the write lock before the synchronous LLM call
            if mode == "ai_draft":
                updated, log_ids, failed_rows, stale_row_ids = self._ai_draft(
                    conn, scope, actor, request, prefix, prompt_bundle
                )
            else:
                updated, log_ids, failed_rows, stale_row_ids = 0, [], [], []
            if mode != "empty":
                require_deviation_write_confirmation(
                    self.repo, scope, actor, conn=conn, confirmation_id=gate_confirmation_id,
                    domain=gate_domain, req_ids=gate_req_ids, check_all=not bool(gate_req_ids),
                )
            revision = self.repo.bump(conn, scope, "deviation_revision")
            result = {
                "deviation_revision": revision,
                "frame_mode": mode,
                "created_count": created,
                "updated_count": updated,
                "invocation_log_ids": log_ids,
                "failed_rows": failed_rows,
                "stale_row_ids": stale_row_ids,
            }
            if self._last_draft_checkpoint is not None:
                result.update(self._last_draft_checkpoint)
            if mode == "ai_draft" and self._last_draft_checkpoint is not None:
                _apply_draft_gate(
                    result, project_id=scope.project_id, lot_id=scope.lot_id,
                    kind="all" if not domain else str(domain),
                )
            if request.get("operation_key"):
                self.repo.remember(conn, scope, actor, "deviation.frame", request["operation_key"], request, result)
            return result

    def _finalize_draft_row(
        self, row: Any, draft: Any, raw_response: str, prefix: str | None
    ) -> tuple[str, str, str, str | None]:
        raw_stripped = str(raw_response or "").strip()
        original_quote = str(row["source_quote"] or "")
        placeholder_only = bool(
            raw_stripped
            and (
                "待补充证据" in raw_stripped
                or "暂无证据" in raw_stripped
                or "证据待补充" in raw_stripped
                or re.fullmatch(r"(?:【待补充[^】]*】|待核实|待确认)[。，,；;：:\s]*", raw_stripped)
            )
        )
        response = _clean_draft_response(raw_response)
        missing_evidence = False
        if not response:
            if raw_stripped and placeholder_only:
                response = _fallback_declarative_response(original_quote)
                missing_evidence = True
            else:
                raise InvalidInputError("模型返回了空应答", code="DRAFT_EMPTY", field="draft_rows")
        if prefix:
            response = prefix.strip() + response
        banned = ("我方将", "我们将", "将不少于", "将不低于", "我方承诺")
        if any(word in response for word in banned):
            response = _strip_response_style(response)
            if any(word in response for word in banned):
                raise InvalidInputError("模型应答包含禁止的承诺口吻", code="DRAFT_BANNED_PHRASE", field="response_text")
        if not missing_evidence:
            missing_quants = self._missing_required_quant_tokens(original_quote, response)
            numeric_changed, unit_changed = self._numeric_drift(original_quote, response)
            if missing_quants or numeric_changed or unit_changed or "待补充证据" in response:
                response = _fallback_declarative_response(original_quote)
                missing_evidence = True
        if not response:
            response = _fallback_declarative_response(original_quote)
        readiness = (
            draft.readiness_color
            if draft.readiness_color in {"red_pending", "black_ready", "needs_vendor_confirm"}
            else "red_pending"
        )
        if missing_evidence:
            readiness = "needs_vendor_confirm"
            reason: str | None = "关键数值尚缺原厂实测依据，已按招标指标输出并将待核实数字标红"
        elif readiness == "black_ready" and not self._black_allowed(row["source_quote"], response, []):
            readiness = "red_pending"
            reason = "产品/原厂项缺少可复核材料"
        else:
            reason = draft.red_reason
        flag_value = (
            "pending_evidence"
            if missing_evidence
            else draft.deviation_flag
            if draft.deviation_flag in _FLAG_VERDICT
            else "pending_evidence"
        )
        return response, flag_value, readiness, reason

    def _write_draft_issue(self, conn, scope: Scope, actor: ActorContext, row_id: str, issue: dict[str, Any]) -> None:
        current = conn.execute(
            "SELECT human_locked FROM deviation_current WHERE project_id=? AND lot_id=? AND row_id=?",
            (scope.project_id, scope.lot_id, row_id),
        ).fetchone()
        if current is not None and _has_col(current, "human_locked") and bool(current["human_locked"]):
            return
        latest = conn.execute(
            "SELECT * FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? AND row_id=? "
            "ORDER BY revision DESC LIMIT 1",
            (scope.project_id, scope.lot_id, row_id),
        ).fetchone()
        if latest is None:
            return
        body_json = self._body_of(latest)
        body_json["draft_issue"] = {
            "code": str(issue.get("code") or "DRAFT_ROW_FAILED"),
            "message": str(issue.get("message") or "该条款草拟失败，请重试"),
        }
        self._write_row(
            conn,
            scope,
            actor,
            row_id,
            latest["req_id"],
            latest["requirement_revision"],
            body_json,
            response_text=str(latest["response_text"] or ""),
            verdict=str(latest["verdict"] or "needs_review"),
            evidence_ids=json_load(latest["evidence_ids_json"], []),
            vendor_anchors=json_load(latest["vendor_anchors_json"], []),
            needs_sync=bool(latest["needs_sync"]),
        )

    def _draft_progress(self, meta: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        completed_ids = set(state.get("completed_ids") or set())
        completed_rows = len(completed_ids)
        total_rows = max(int(meta.get("total_rows") or 0), completed_rows)
        total_batches = int(meta.get("total_batches") or 0)
        completed_batches = int(state.get("completed_batches") or 0)
        if total_batches:
            completed_batches = min(completed_batches, total_batches)
        failed_rows = list(state.get("failed_rows") or [])
        pending_rows = max(0, total_rows - completed_rows)
        status = str(state.get("status") or "running")
        phase = (
            "completed"
            if status == "completed"
            else status
            if status in {"paused_timeout", "paused_error"}
            else "drafting"
        )
        failure_codes = sorted({str(item.get("code") or "") for item in failed_rows if item.get("code")})
        percent = round((completed_rows / total_rows * 100.0) if total_rows else 100.0, 1)
        return {
            "phase": phase,
            "checkpoint_id": meta.get("checkpoint_id"),
            "status": status,
            "completed_batches": completed_batches,
            "total_batches": total_batches,
            "rows_done": completed_rows,
            "completed_rows": completed_rows,
            "total_rows": total_rows,
            "percent": percent,
            "red_rows": pending_rows,
            "pending_rows": pending_rows,
            "failed_rows": len(failed_rows),
            "batch_size": int(meta.get("batch_size") or _DRAFT_BATCH_SIZE),
            "workers": _DRAFT_WORKERS,
            "failed_codes": failure_codes,
            "updated_at": iso(),
        }

    def _write_draft_checkpoint(
        self,
        conn,
        scope: Scope,
        *,
        checkpoint_id: str,
        operation_key: str,
        domain: str,
        status: str,
        total_rows: int,
        completed_ids: set[str],
        failed_rows: list[dict[str, Any]],
        last_batch_index: int,
        batch_size: int,
        progress: dict[str, Any],
    ) -> None:
        now = iso()
        conn.execute(
            """INSERT INTO deviation_draft_checkpoints(
                   project_id,lot_id,checkpoint_id,operation_key,domain,status,total_rows,completed_rows,
                   last_batch_index,batch_size,completed_row_ids_json,failed_batches_json,progress_json,
                   created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(project_id,lot_id,checkpoint_id) DO UPDATE SET
                   operation_key=excluded.operation_key,domain=excluded.domain,status=excluded.status,
                   total_rows=excluded.total_rows,completed_rows=excluded.completed_rows,
                   last_batch_index=excluded.last_batch_index,batch_size=excluded.batch_size,
                   completed_row_ids_json=excluded.completed_row_ids_json,
                   failed_batches_json=excluded.failed_batches_json,
                   progress_json=excluded.progress_json,updated_at=excluded.updated_at""",
            (
                scope.project_id,
                scope.lot_id,
                checkpoint_id,
                operation_key,
                domain,
                status,
                total_rows,
                len(completed_ids),
                last_batch_index,
                batch_size,
                json_dump(sorted(completed_ids)),
                json_dump(
                    [
                        {"row_id": item.get("row_id"), "code": item.get("code"), "message": item.get("message")}
                        for item in failed_rows
                    ]
                ),
                json_dump(progress),
                now,
                now,
            ),
        )

    def _commit_draft_batch(
        self,
        conn,
        scope: Scope,
        actor: ActorContext,
        *,
        rows: list[Any],
        drafts: dict[str, Any],
        failures: list[dict[str, Any]] | None = None,
        quant_fixed: dict[str, str] | None = None,
        prefix: str | None = None,
        frozen_baseline: int,
        frozen_deviation: int,
        state: dict[str, Any] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> tuple[int, list[dict[str, Any]]]:
        """Commit one completed draft batch in its own short atomic transaction."""
        from core.storage.business import (
            begin_transaction,
            commit_transaction,
            lock_workbench_state,
            rollback_transaction,
        )

        updated_ids: list[str] = []
        row_failures: list[dict[str, Any]] = []
        begin_transaction(conn)
        try:
            lock_workbench_state(conn, scope)
            from core.services.workbench.deviation.confirmation import require_deviation_write_confirmation
            current_state = self.repo.state(conn, scope)
            meta_domain = str((meta or {}).get("domain") or "both")
            if meta_domain in {"all", "none", ""}:
                meta_domain = "both"
            gate_req_ids = [str(row["req_id"]) for row in rows if row["req_id"]]
            require_deviation_write_confirmation(
                self.repo, scope, actor, conn=conn, domain=meta_domain,
                req_ids=gate_req_ids or None, check_all=bool(rows) and not gate_req_ids,
                confirmation_id=(meta or {}).get("confirmation_id"),
            )
            if (
                int(current_state["baseline_revision"]) != frozen_baseline
                or int(current_state["deviation_revision"]) != frozen_deviation
            ):
                raise StaleRevisionError("招标基线或偏离表在草拟期间已更新，请刷新后重试")
            for row in rows:
                draft = drafts.get(row["req_id"])
                if draft is None:
                    continue
                row_id = str(row["row_id"])
                current_row = conn.execute(
                    "SELECT c.current_revision,c.is_deleted,c.human_locked,"
                    "r.revision AS requirement_revision FROM deviation_current c "
                    "LEFT JOIN v11_requirements r ON r.project_id=c.project_id "
                    "AND r.lot_id=c.lot_id AND r.req_id=? AND r.is_current=1 "
                    "WHERE c.project_id=? AND c.lot_id=? AND c.row_id=?",
                    (row["req_id"], scope.project_id, scope.lot_id, row_id),
                ).fetchone()
                if (
                    current_row is None
                    or current_row["is_deleted"]
                    or int(current_row["current_revision"]) != int(row["revision"])
                    or current_row["requirement_revision"] is None
                    or int(current_row["requirement_revision"]) != int(row["requirement_revision"])
                ):
                    raise StaleRevisionError(
                        "偏离行或对应条款在草拟期间已更新，请刷新后重试", details={"row_id": row_id}
                    )
                if _has_col(current_row, "human_locked") and bool(current_row["human_locked"]):
                    raise InvalidStateError(
                        "目标偏离行已人工锁定，拒绝自动发布", code="HUMAN_LOCKED_CONFLICT",
                        details={"row_id": row_id},
                    )
                try:
                    raw_text = (
                        quant_fixed.get(row["req_id"], draft.response_text or "")
                        if quant_fixed
                        else (draft.response_text or "")
                    )
                    response, flag_value, readiness, reason = self._finalize_draft_row(row, draft, raw_text, prefix)
                    latest = conn.execute(
                        "SELECT * FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? AND row_id=? "
                        "ORDER BY revision DESC LIMIT 1",
                        (scope.project_id, scope.lot_id, row_id),
                    ).fetchone()
                    body_json = self._body_of(latest)
                    body_json.update(
                        {
                            "deviation_flag": flag_value,
                            "readiness_color": readiness,
                            "red_reason": reason if readiness == "red_pending" else None,
                            "draft_issue": None,
                        }
                    )
                    self._write_row(
                        conn,
                        scope,
                        actor,
                        row_id,
                        row["req_id"],
                        row["requirement_revision"],
                        body_json,
                        response_text=response,
                        verdict=_FLAG_VERDICT.get(flag_value, "needs_review"),
                    )
                    updated_ids.append(row_id)
                except Exception as exc:
                    issue = {
                        "row_id": row_id,
                        "code": str(getattr(exc, "code", None) or "DRAFT_ROW_FAILED"),
                        "message": str(getattr(exc, "message", None) or "该条款草拟结果未通过校验，请重试"),
                    }
                    row_failures.append(issue)
                    self._write_draft_issue(conn, scope, actor, row_id, issue)
            failure_items = [dict(item) for item in (failures or []) if isinstance(item, dict)]
            for item in failure_items:
                row_id = str(item.get("row_id") or "")
                if row_id and row_id not in updated_ids:
                    self._write_draft_issue(conn, scope, actor, row_id, item)
            if state is not None and meta is not None:
                state["completed_ids"] = set(state.get("completed_ids") or set()) | set(updated_ids)
                state["failed_rows"] = list(state.get("failed_rows") or []) + row_failures + failure_items
                if updated_ids:
                    state["completed_batches"] = int(state.get("completed_batches") or 0) + 1
                state["last_batch_index"] = max(
                    int(state.get("last_batch_index") or 0), int(meta.get("batch_index") or 0)
                )
                progress = self._draft_progress(meta, state)
                self._write_draft_checkpoint(
                    conn,
                    scope,
                    checkpoint_id=str(meta.get("checkpoint_id") or ""),
                    operation_key=str(meta.get("operation_key") or meta.get("checkpoint_id") or ""),
                    domain=str(meta.get("domain") or "technical"),
                    status=str(state.get("status") or "running"),
                    total_rows=max(int(meta.get("total_rows") or 0), len(state["completed_ids"])),
                    completed_ids=set(state["completed_ids"]),
                    failed_rows=list(state["failed_rows"]),
                    last_batch_index=int(state["last_batch_index"]),
                    batch_size=int(meta.get("batch_size") or _DRAFT_BATCH_SIZE),
                    progress=progress,
                )
            commit_transaction(conn)
        except BaseException:
            rollback_transaction(conn)
            raise
        return len(updated_ids), row_failures


    def _finalize_agent_row(self, response: str, flag: str, *, has_evidence: bool, caliber: str, red_reason: str | None = None) -> tuple[str, str, str, str | None]:
        """Terminal draft cleanup reused from risk helpers; missing evidence stays red (never dressed as actual)."""
        cleaned = _clean_draft_response(response)
        if len(cleaned) < 4:
            raise InvalidInputError("偏离应答过短或清洗后为空（不能为纯判定词/占位词）", code="DRAFT_EMPTY", field="response")
        if any(w in cleaned for w in ("我方将", "我们将", "将不少于", "将不低于", "我方承诺")):
            raise InvalidInputError("偏离应答包含禁止的承诺口吻（我方将/我们将等）", code="DRAFT_BANNED_PHRASE", field="response")
        if flag in {"none", "positive"} and has_evidence and caliber in {"actual_fill", "zero_deviation_draft"}:
            return cleaned, flag, "black_ready", None
        if flag == "negative":
            return cleaned, "negative", "red_pending", red_reason or "负偏离或数值/型号冲突，单列待人工确认"
        rsn = red_reason or ("无偏离底稿尚缺原厂实证，未认定为本次实配" if flag in {"none", "positive"} and caliber == "zero_deviation_draft" else "缺可复核证据，标红待核")
        return cleaned, "pending_evidence", "red_pending", rsn

    def publish_agent_rows_tx(self, conn: Any, scope: Scope, actor: ActorContext, updates: list[dict[str, Any]], *, confirmation_id: str | None, domain: str | None, expected_baseline: int, row_snapshots: dict[str, dict[str, Any]], operation_key: str) -> dict[str, Any]:
        """Short-transaction publish on caller's tx: req_id -> exact row_id, human_locked preserved, optimistic row revisions."""
        from core.services.workbench.deviation.confirmation import DEVIATION_KIND, _load_active, require_deviation_write_confirmation
        state = self.repo.state(conn, scope)
        write_rids = list(dict.fromkeys(str(u["req_id"]) for u in updates if u.get("write", True) and u.get("req_id")))
        active_rec = _load_active(conn, scope, DEVIATION_KIND) or {}
        gate_actor = ActorContext(operator=str(active_rec.get("confirmed_by_subject") or actor.operator), actor_type="human")
        require_deviation_write_confirmation(self.repo, scope, gate_actor, conn=conn, confirmation_id=confirmation_id, domain=domain, req_ids=write_rids or None, check_all=False)
        if int(state["baseline_revision"]) != int(expected_baseline):
            raise StaleRevisionError("招标基线在偏离任务运行期间已更新，拒绝发布过期行包", details={"expected_baseline": expected_baseline, "current_baseline": int(state["baseline_revision"])})
        written, created_ids, locked_suggestions = [], [], []
        for u in updates:
            if not u.get("write", True):
                continue
            row_id, req_id = u.get("row_id"), str(u["req_id"])
            req_row = conn.execute("SELECT * FROM v11_requirements WHERE project_id=? AND lot_id=? AND req_id=? AND is_current=1", (scope.project_id, scope.lot_id, req_id)).fetchone()
            if req_row is None or int(req_row["revision"]) != int(u["requirement_revision"]):
                raise StaleRevisionError("条款版本已变更或撤销，拒绝发布偏离候选", details={"req_id": req_id})
            req_rev, domain_r, quote = int(req_row["revision"]), str(req_row["requirement_domain"] or "technical"), str(req_row["source_quote"] or "")
            response, flag_value, readiness, red_reason = self._finalize_agent_row(u["response"], u["proposed_flag"], has_evidence=bool(u.get("evidence_ids")), caliber=str(u.get("caliber") or "zero_deviation_draft"), red_reason=u.get("red_reason"))
            note = re.sub(r"\b(?:REQ|ROW|EVD|GAP|MOD|BLK)-[A-Za-z0-9]+\b", "", _clean_draft_response(str(u.get("gap") or u.get("reason") or ""))[:300]) if readiness != "black_ready" else ""
            spans = [{"text": response, "color": "black" if readiness == "black_ready" else "red", "source": "agent_verified" if readiness == "black_ready" else "agent_unverified"}]
            vspecs = {f"v{i}": str(v) for i, v in enumerate(u.get("verified_values") or []) if str(v).strip()}
            cur = conn.execute("SELECT c.current_revision, c.human_locked, d.body_json, d.req_id FROM deviation_current c JOIN deviation_rows_v11 d ON d.project_id=c.project_id AND d.lot_id=c.lot_id AND d.row_id=c.row_id AND d.revision=c.current_revision WHERE c.project_id=? AND c.lot_id=? AND c.row_id=?", (scope.project_id, scope.lot_id, row_id)).fetchone() if row_id else None
            if row_id is not None and cur is None:
                raise StaleRevisionError("目标偏离行已不存在", details={"row_id": row_id})
            if cur is not None and (bool(cur["human_locked"]) or bool(json_load(cur["body_json"], {}).get("human_locked"))):
                locked_suggestions.append({"target": u["target"], "row_id": row_id, "req_id": req_id, "proposed_flag": u["proposed_flag"], "proposed_response": response, "evidence_ids": list(u.get("evidence_ids") or []), "gap": u.get("gap") or "", "suggestion_only": True, "reason": "human_locked"})
                continue
            if row_id is not None:
                if str(cur["req_id"] or "") != req_id or int(cur["current_revision"]) != int(u["row_revision"]) or int(cur["current_revision"]) != int((row_snapshots.get(u["target"]) or {}).get("row_rev", u["row_revision"])):
                    raise StaleRevisionError("偏离行版本或归属在运行期间已变更，拒绝覆盖", details={"row_id": row_id, "snapshot_revision": u["row_revision"], "current_revision": int(cur["current_revision"])})
                body = json_load(cur["body_json"], {})
            else:
                dup = conn.execute("SELECT 1 FROM deviation_current c JOIN deviation_rows_v11 d ON d.project_id=c.project_id AND d.lot_id=c.lot_id AND d.row_id=c.row_id AND d.revision=c.current_revision WHERE c.project_id=? AND c.lot_id=? AND c.is_deleted=0 AND d.req_id=? LIMIT 1", (scope.project_id, scope.lot_id, req_id)).fetchone()
                if dup is not None:
                    raise StaleRevisionError("该条款已存在偏离行（运行期间新增），拒绝重复建行", details={"req_id": req_id})
                row_id, rb = new_id("ROW"), json_load(req_row["body_json"], {}) or {}
                owner_r = conn.execute("SELECT owner FROM vendor_assignments_v11 WHERE project_id=? AND lot_id=? AND req_id=?", (scope.project_id, scope.lot_id, req_id)).fetchone()
                owner_v = owner_r["owner"] if owner_r and owner_r["owner"] in {"vendor", "bidder", "business"} else "bidder"
                mk = next((m for m in ("★", "▲") if m in quote), None)
                body = {"section_path": req_row["clause_label"] or "", "requirement_text": quote, "concise_item_name": req_row["title"] or "", "original_marker": mk, "owner": owner_v, "importance_level": req_row["requirement_level"] or "normal", "display_order": self._default_order(conn, scope), "requirement_refs": [{"req_id": req_id, "revision": req_rev}], "product_group": rb.get("product_group") or req_row["title"] or ""}
                created_ids.append(row_id)
            body.update({"deviation_flag": flag_value, "readiness_color": readiness, "red_reason": red_reason, "deviation_note": note, "rich_spans": spans, "domain": domain_r, "verified_specs": vspecs, "human_locked": False, "verdict": _FLAG_VERDICT.get(flag_value, "needs_review"), "agent_caliber": u.get("caliber") or "zero_deviation_draft"})
            hist = self._write_row(conn, scope, actor, row_id, req_id, req_rev, body, response_text=response, verdict=_FLAG_VERDICT.get(flag_value, "needs_review"), evidence_ids=list(u.get("evidence_ids") or []), vendor_anchors=list(u.get("vendor_anchors") or []), needs_sync=False)
            written.append({"row_id": row_id, "req_id": req_id, "row_revision": int(hist["revision"]), "flag": flag_value, "readiness_color": readiness, "response": response, "evidence_ids": list(u.get("evidence_ids") or []), "gap": u.get("gap") or ""})
        new_dev_rev = int(self.repo.bump(conn, scope, "deviation_revision")) if written else int(state["deviation_revision"])
        return {"deviation_revision": new_dev_rev, "updated_count": len(written), "written_rows": written, "created_row_ids": created_ids, "locked_suggestions": locked_suggestions, "operation_key": operation_key}
