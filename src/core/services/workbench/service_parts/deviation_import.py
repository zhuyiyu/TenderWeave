"""Deviation import diff and apply methods (S2.09)."""

from __future__ import annotations

from typing import Any

from core.errors import InvalidInputError, InvalidStateError, NotFoundError
from core.models import ActorContext, Scope
from core.services.workbench.deviation import is_safe_import_diff
from core.services.workbench.repository import StaleRevisionError, iso, json_load


class DeviationImportMixin:
    _require_model: Any
    _sync_rag_index: Any
    deviations: Any
    overrides: Any
    repo: Any

    def import_deviation(
        self,
        scope: Scope,
        actor: ActorContext,
        *,
        filename: str,
        data: bytes,
        expected_deviation_revision: int,
        operation_key: str,
        allow_rule_fallback: bool = False,
        domain: str = "technical",
    ) -> dict[str, Any]:
        if allow_rule_fallback:
            raise InvalidInputError("原厂偏离表必须使用真语义比对，不支持规则兜底", field="allow_rule_fallback")
        if domain not in {"technical", "commercial"}:
            raise InvalidInputError("偏离表领域不合法", field="domain")
        from core.services.workbench.deviation.confirmation import require_deviation_write_confirmation
        require_deviation_write_confirmation(self.repo, scope, actor, domain=domain, check_all=True)
        self._require_model("deviation")
        result = self.deviations.import_batch(
            scope,
            actor,
            filename=filename,
            data=data,
            expected_deviation_revision=expected_deviation_revision,
            operation_key=operation_key,
            allow_rule_fallback=allow_rule_fallback,
            domain=domain,
        )
        self._sync_rag_index(scope, actor, f"deviation:{operation_key}")
        return result

    def deviation_import_targets(
        self,
        scope: Scope,
        actor: ActorContext,
        import_id: str,
        *,
        q: str = "",
        cursor: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        return self.deviations.import_targets(scope, actor, import_id, q=q, cursor=cursor, limit=limit)

    @staticmethod
    def _decision_value(item: Any, key: str) -> Any:
        if isinstance(item, dict):
            return item.get(key)
        try:
            return item[key]
        except (KeyError, IndexError, TypeError):
            return getattr(item, key, None)

    def _import_gate_req_ids(self, conn, scope: Scope, import_row: Any, body: Any) -> list[str]:
        req_ids: list[str] = []
        decisions = list(getattr(body, "decisions", None) or [])
        candidates = list(decisions)
        if getattr(body, "mode", None) == "all_safe":
            candidates.extend(self._safe_import_diffs(conn, scope, str(import_row["import_id"]),
                                                      str(import_row["domain"] or "technical")))
        seen_targets: set[str] = set()
        locked: list[str] = []
        for item in candidates:
            row_id = self._decision_value(item, "row_id")
            action = self._decision_value(item, "action")
            if action is not None and action != "accept":
                continue
            target_id = str(row_id) if row_id else ""
            if not target_id:
                diff_id = self._decision_value(item, "diff_id")
                if diff_id:
                    diff = conn.execute(
                        "SELECT row_id FROM deviation_import_diffs WHERE project_id=? AND lot_id=? AND import_id=? AND diff_id=?",
                        (scope.project_id, scope.lot_id, str(import_row["import_id"]), str(diff_id)),
                    ).fetchone()
                    target_id = str(diff["row_id"]) if diff is not None and diff["row_id"] else ""
            if not target_id or target_id in seen_targets:
                continue
            seen_targets.add(target_id)
            info = self.deviations._row(conn, scope, target_id)
            if info is not None and bool(info.get("human_locked")):
                locked.append(target_id)
                continue
            req = (info or {}).get("requirement") or {}
            req_id = req.get("req_id") if isinstance(req, dict) else getattr(req, "req_id", None)
            value = str(req_id) if req_id else target_id
            if value not in req_ids:
                req_ids.append(value)
        if locked:
            raise InvalidStateError(
                "导入目标偏离行已人工锁定，禁止自动覆盖",
                code="HUMAN_LOCKED_CONFLICT", field="row_id",
                details={"locked_row_ids": locked, "row_id": locked[0]},
            )
        return req_ids

    def _safe_import_diffs(self, conn, scope: Scope, import_id: str, import_domain: str) -> list[Any]:
        from collections import Counter

        diffs = conn.execute(
            "SELECT * FROM deviation_import_diffs WHERE project_id=? AND lot_id=? AND import_id=? ORDER BY diff_id",
            (scope.project_id, scope.lot_id, import_id),
        ).fetchall()
        targets = Counter(str(diff["row_id"]) for diff in diffs if diff["row_id"])
        return [
            diff
            for diff in diffs
            if diff["decided_action"] is None
            and diff["row_id"]
            and targets[str(diff["row_id"])] == 1
            and is_safe_import_diff(
                diff=diff,
                proposal=json_load(diff["proposal_json"], {}) or {},
                risks=json_load(diff["risks_json"], []) or [],
                target=self.deviations._row(conn, scope, diff["row_id"]),
                import_domain=import_domain,
            )
        ]

    def deviation_import_view(
        self, scope: Scope, actor: ActorContext, import_id: str, cursor: str | None = None, limit: int = 50
    ) -> dict[str, Any]:
        with self.repo.open(scope, actor) as (_, conn, _repo):
            row = conn.execute(
                "SELECT * FROM deviation_imports WHERE project_id=? AND lot_id=? AND import_id=? "
                "ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, import_id),
            ).fetchone()
            if row is None:
                raise NotFoundError("导入批次不存在", field="import_id")
            items = []
            for item in conn.execute(
                "SELECT * FROM deviation_import_diffs WHERE project_id=? AND lot_id=? AND import_id=? ORDER BY diff_id",
                (scope.project_id, scope.lot_id, import_id),
            ):
                proposal = json_load(item["proposal_json"], {})
                items.append(
                    {
                        "diff_id": item["diff_id"],
                        "row_id": item["row_id"],
                        "expected_row_revision": item["base_row_revision"],
                        "current_text": None,
                        "proposed_text": proposal.get("suggested_response") or proposal.get("text", ""),
                        "match": item["match_state"],
                        "suggested_verdict": "needs_review",
                        "risks": json_load(item["risks_json"], []),
                        "source_anchor": None,
                        "vendor_row_index": proposal.get("vendor_row_index"),
                        "vendor_row_locator": proposal.get("vendor_row_locator"),
                        "matched_requirement_id": proposal.get("matched_requirement_id"),
                        "match_status": proposal.get("match_status"),
                        "risk_summary": proposal.get("risk_summary") or "",
                        "shrinkage_details": proposal.get("shrinkage_details")
                        if isinstance(proposal.get("shrinkage_details"), list)
                        else [],
                        "suggested_response": proposal.get("suggested_response"),
                        "candidate_rows": proposal.get("candidate_rows", []),
                    }
                )
            from core.services.workbench.pagination import paginate

            page, next_cursor = paginate(items, cursor, limit, lambda item: item["diff_id"])
            source_ref = None
            if row["source_doc_id"]:
                source = conn.execute(
                    "SELECT * FROM sources WHERE project_id=? AND lot_id=? AND source_doc_id=?",
                    (scope.project_id, scope.lot_id, row["source_doc_id"]),
                ).fetchone()
                if source is not None:
                    source_ref = {
                        "source_doc_id": source["source_doc_id"],
                        "version": int(row["source_version"] or 1),
                        "sha256": row["source_sha256"] or source["sha256"],
                    }
            return {
                "import_id": import_id,
                "revision": int(row["revision"]),
                "base_deviation_revision": int(row["base_deviation_revision"]),
                "items": page,
                "next_cursor": next_cursor,
                "baseline_revision": int(row["baseline_revision"] or 0),
                "source_ref": source_ref,
                "status": row["status"],
                "domain": row["domain"] or "technical",
                "undecided_count": int(
                    conn.execute(
                        "SELECT COUNT(*) FROM deviation_import_diffs WHERE project_id=? AND lot_id=? "
                        "AND import_id=? AND decided_action IS NULL",
                        (scope.project_id, scope.lot_id, import_id),
                    ).fetchone()[0]
                ),
                "auto_eligible_count": len(
                    self._safe_import_diffs(conn, scope, import_id, str(row["domain"] or "technical"))
                ),
            }

    def apply_deviation_import(self, scope: Scope, actor: ActorContext, import_id: str, body) -> dict[str, Any]:
        from core.services.workbench.deviation.confirmation import require_deviation_write_confirmation
        request = {"import_id": import_id, "body": body.model_dump(mode="json")}
        confirmation_id = getattr(body, "confirmation_id", None)
        with self.repo.open(scope, actor) as (_, conn, _repo):
            previous = self.repo.idempotent(conn, scope, actor, "deviation.import.apply", body.operation_key, request)
            if previous:
                return previous
            import_row = conn.execute(
                "SELECT * FROM deviation_imports WHERE project_id=? AND lot_id=? AND import_id=? "
                "ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, import_id),
            ).fetchone()
            if import_row is None:
                raise NotFoundError("导入批次不存在", field="import_id")
            gate_req_ids = self._import_gate_req_ids(conn, scope, import_row, body)
            require_deviation_write_confirmation(
                self.repo, scope, actor, conn=conn, confirmation_id=confirmation_id,
                domain=str(import_row["domain"] or "technical"), req_ids=gate_req_ids or None)
            if int(import_row["revision"]) != body.expected_revision:
                raise StaleRevisionError(
                    "导入批次已更新，请刷新后重试", details={"current_revision": int(import_row["revision"])}
                )
            state = self.repo.state(conn, scope)
            if body.expected_deviation_revision is not None:
                current_dev = int(state["deviation_revision"])
                if current_dev != body.expected_deviation_revision:
                    raise StaleRevisionError("偏离表已更新，请刷新后重试", details={"current_revision": current_dev})
            if import_row["baseline_revision"] is not None and int(import_row["baseline_revision"]) != int(
                state["baseline_revision"]
            ):
                raise StaleRevisionError(
                    "招标基线已更新，请刷新后重试", details={"current_revision": int(state["baseline_revision"])}
                )
            decisions = list(body.decisions or [])
            if getattr(body, "mode", None) == "all_safe":
                decisions = []
                for diff in self._safe_import_diffs(conn, scope, import_id, str(import_row["domain"] or "technical")):
                    from types import SimpleNamespace

                    decisions.append(
                        SimpleNamespace(
                            diff_id=diff["diff_id"],
                            action="accept",
                            row_id=diff["row_id"],
                            expected_row_revision=int(diff["base_row_revision"]),
                        )
                    )
            overwrite = False
            for decision in decisions:
                if decision.action != "accept":
                    continue
                current = self.deviations._row(conn, scope, decision.row_id) if decision.row_id else None
                if current is not None and current["response_text"].strip():
                    overwrite = True
                    break
        prepared = None
        if overwrite:
            prepared = self.overrides.challenge(
                scope,
                actor,
                action="replace_existing_version",
                target_type="deviation_import",
                target_id=import_id,
                target_revision=body.expected_revision,
                risk_summary="将用导入的原厂偏离表替换已有应答，请核对参数、证据与责任主体未被改弱。",
                risks=[{"code": "REPLACE_EXISTING_DEVIATION", "summary": "覆盖既有偏离应答"}],
                operation_key=body.operation_key,
                request=body.model_dump(mode="json"),
                confirmation=body.confirmation,
            )
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            previous = self.repo.idempotent(conn, scope, actor, "deviation.import.apply", body.operation_key, request)
            if previous:
                return previous
            locked_import = conn.execute(
                "SELECT * FROM deviation_imports WHERE project_id=? AND lot_id=? AND import_id=? "
                "ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, import_id),
            ).fetchone()
            if locked_import is None:
                raise NotFoundError("导入批次不存在", field="import_id")
            locked_req_ids = self._import_gate_req_ids(conn, scope, locked_import, body)
            require_deviation_write_confirmation(
                self.repo, scope, actor, conn=conn, confirmation_id=confirmation_id,
                domain=str(locked_import["domain"] or "technical"), req_ids=locked_req_ids or None)
            locked_state = self.repo.state(conn, scope)
            if (
                locked_import is None
                or int(locked_import["revision"]) != int(body.expected_revision)
                or (
                    locked_import["baseline_revision"] is not None
                    and int(locked_import["baseline_revision"]) != int(locked_state["baseline_revision"])
                )
                or (
                    body.expected_deviation_revision is not None
                    and int(body.expected_deviation_revision) != int(locked_state["deviation_revision"])
                )
            ):
                raise StaleRevisionError("导入批次或招标基线已更新，请刷新后重试")
            if getattr(body, "mode", None) == "all_safe":
                from types import SimpleNamespace

                decisions = [
                    SimpleNamespace(
                        diff_id=diff["diff_id"],
                        action="accept",
                        row_id=diff["row_id"],
                        expected_row_revision=int(diff["base_row_revision"]),
                    )
                    for diff in self._safe_import_diffs(
                        conn, scope, import_id, str(locked_import["domain"] or "technical")
                    )
                ]
                if not decisions:
                    remaining = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM deviation_import_diffs WHERE project_id=? AND lot_id=? "
                            "AND import_id=? AND decided_action IS NULL",
                            (scope.project_id, scope.lot_id, import_id),
                        ).fetchone()[0]
                    )
                    result = {
                        "revision": int(locked_state["deviation_revision"]),
                        "changed": [],
                        "kept_diff_ids": [],
                        "import_revision": int(locked_import["revision"]),
                        "applied_count": 0,
                        "remaining_count": remaining,
                    }
                    self.repo.remember(
                        conn, scope, actor, "deviation.import.apply", body.operation_key, request, result
                    )
                    return result
            changed = []
            kept = []
            seen_diffs: set[str] = set()
            seen_rows: set[str] = set()
            for decision in decisions:
                if decision.diff_id in seen_diffs:
                    raise InvalidInputError("同一差异不能重复确认", field="diff_id")
                seen_diffs.add(decision.diff_id)
                diff = conn.execute(
                    "SELECT * FROM deviation_import_diffs WHERE project_id=? AND lot_id=? AND import_id=? AND diff_id=?",
                    (scope.project_id, scope.lot_id, import_id, decision.diff_id),
                ).fetchone()
                if diff is None:
                    raise NotFoundError("导入差异不存在", field="diff_id")
                if decision.action == "keep":
                    kept.append(decision.diff_id)
                    conn.execute(
                        "UPDATE deviation_import_diffs SET decided_action='keep',operator=?,decided_at=? "
                        "WHERE project_id=? AND lot_id=? AND import_id=? AND diff_id=?",
                        (actor.operator, iso(), scope.project_id, scope.lot_id, import_id, decision.diff_id),
                    )
                    continue
                target_id = decision.row_id or diff["row_id"]
                if not target_id:
                    raise InvalidInputError("接受差异必须指定活动偏离行", field="row_id")
                if target_id in seen_rows:
                    raise InvalidInputError("同一批次不能重复替换同一行", field="row_id")
                seen_rows.add(target_id)
                row = self.deviations._row(conn, scope, target_id)
                if row is None or row["display_no"] is None:
                    raise InvalidInputError("只能合入当前活动偏离行", field="row_id")
                if bool(row.get("human_locked")):
                    raise InvalidStateError(
                        "导入目标偏离行已人工锁定，禁止自动覆盖",
                        code="HUMAN_LOCKED_CONFLICT", field="row_id",
                        details={"locked_row_ids": [target_id], "row_id": target_id},
                    )
                if row["domain"] != (import_row["domain"] or "technical"):
                    raise InvalidInputError(
                        "导入差异只能合入同域活动偏离行", code="DEVIATION_DOMAIN_CONFLICT", field="row_id"
                    )
                if decision.expected_row_revision and row["revision"] != decision.expected_row_revision:
                    raise StaleRevisionError(
                        "偏离行已更新，请刷新后重试", field="row_id", details={"current_revision": row["revision"]}
                    )
                proposal = json_load(diff["proposal_json"], {})
                candidate_id = proposal.get("row_id")
                if candidate_id and target_id != candidate_id and row["response_text"].strip():
                    raise InvalidInputError("只能改配到同域活动空行", field="row_id")
                response = str(proposal.get("suggested_response") or proposal.get("text") or "")
                if not response.strip():
                    raise InvalidInputError("该差异没有可用应答，不能合入", field="suggested_response")
                last = conn.execute(
                    "SELECT * FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? AND row_id=? "
                    "ORDER BY revision DESC LIMIT 1",
                    (scope.project_id, scope.lot_id, target_id),
                ).fetchone()
                body_json = self.deviations._body_of(last)
                body_json.update(
                    {
                        "deviation_flag": "pending_evidence",
                        "readiness_color": "red_pending",
                        "red_reason": "原厂表导入，待核参数与证据",
                    }
                )
                self.deviations._write_row(
                    conn,
                    scope,
                    actor,
                    target_id,
                    last["req_id"],
                    last["requirement_revision"],
                    body_json,
                    response_text=response,
                    verdict="needs_review",
                    evidence_ids=row["evidence_ids"],
                    vendor_anchors=row["vendor_anchors"],
                    normalize_response=False,
                )
                changed.append(self.deviations._row(conn, scope, target_id))
                updated_diff = conn.execute(
                    "UPDATE deviation_import_diffs SET decided_action='accept',decided_row_id=?,operator=?,decided_at=? "
                    "WHERE project_id=? AND lot_id=? AND import_id=? AND diff_id=? AND decided_action IS NULL",
                    (target_id, actor.operator, iso(), scope.project_id, scope.lot_id, import_id, decision.diff_id),
                )
                if updated_diff.rowcount != 1:
                    raise StaleRevisionError("导入差异已被其他操作处理，请刷新后重试", field="diff_id")
            expected_deviation = body.expected_deviation_revision
            if expected_deviation is not None:
                current_state = self.repo.state(conn, scope)
                current_deviation = int(current_state["deviation_revision"])
                updated_state = conn.execute(
                    "UPDATE lot_workbench_state SET deviation_revision=deviation_revision+1,updated_at=? "
                    "WHERE project_id=? AND lot_id=? AND deviation_revision=?",
                    (iso(), scope.project_id, scope.lot_id, int(expected_deviation)),
                )
                if updated_state.rowcount != 1:
                    raise StaleRevisionError(
                        "偏离表已更新，请刷新后重试", details={"current_revision": current_deviation}
                    )
                revision = int(expected_deviation) + 1
            else:
                revision = self.repo.bump(conn, scope, "deviation_revision")
            import_revision = int(import_row["revision"]) + 1
            remaining = int(
                conn.execute(
                    "SELECT COUNT(*) FROM deviation_import_diffs WHERE project_id=? AND lot_id=? "
                    "AND import_id=? AND decided_action IS NULL",
                    (scope.project_id, scope.lot_id, import_id),
                ).fetchone()[0]
            )
            updated_import = conn.execute(
                "UPDATE deviation_imports SET revision=?,status=?,base_deviation_revision=? "
                "WHERE project_id=? AND lot_id=? AND import_id=? AND revision=?",
                (
                    import_revision,
                    "applied" if remaining == 0 else "ready",
                    int(import_row["base_deviation_revision"]),
                    scope.project_id,
                    scope.lot_id,
                    import_id,
                    int(import_row["revision"]),
                ),
            )
            if updated_import.rowcount != 1:
                raise StaleRevisionError("导入批次已被其他操作处理，请刷新后重试", field="import_id")
            result = {
                "revision": revision,
                "changed": changed,
                "kept_diff_ids": kept,
                "import_revision": import_revision,
                "applied_count": len(changed),
                "remaining_count": remaining,
            }
            self.overrides.commit(prepared, scope, actor)
            self.repo.remember(conn, scope, actor, "deviation.import.apply", body.operation_key, request, result)
        return result
