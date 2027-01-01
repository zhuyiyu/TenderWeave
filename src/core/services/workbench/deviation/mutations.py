from __future__ import annotations

from typing import Any, cast
from core.errors import InvalidInputError, InvalidStateError, NotFoundError, ScopeDeniedError
from core.models import ActorContext, Scope
from core.services.workbench.repository import StaleRevisionError, iso, json_load, new_id
from .calibration import assess_text_claims, extract_model_codes, extract_model_pairs
from .risk import _DeviationBase, _FLAG_VERDICT, _RANK, _sanitize_pipe_artifacts, _strip_response_style


def _active_bound_evidence(conn, scope: Scope, ids: list[str]) -> list[tuple[str, dict[str, Any], str]]:
    if not ids:
        return []
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"SELECT evidence_id, source_quote, locator_json FROM evidences WHERE project_id=? AND lot_id=? "
        f"AND evidence_id IN ({placeholders})",
        (scope.project_id, scope.lot_id, *ids),
    ).fetchall()
    by_id: dict[str, tuple[str, dict[str, Any], str]] = {}
    for row in rows:
        loc = json_load(row["locator_json"], {}) or {}
        if loc.get("active", True):
            by_id[str(row["evidence_id"])] = (str(row["evidence_id"]), loc, str(row["source_quote"] or ""))
    return [by_id[str(eid)] for eid in ids if str(eid) in by_id]


def _patch_evidence_conflict(
    response_text: str, evidence_texts: list[str], evidence_models: list[str]
) -> dict[str, Any]:
    ev_codes: set[str] = set()
    for model in evidence_models:
        if str(model or "").strip():
            ev_codes |= extract_model_codes(str(model))
    if ev_codes:
        extra = extract_model_codes(response_text) - ev_codes
        if extra:
            disp = next((d for d, c in extract_model_pairs(response_text) if c in extra), next(iter(extra)))
            return {
                "conflict": True,
                "code": "model_mismatch",
                "reason": f"应答型号 {disp} 与现有原厂证据型号不一致，不能把其他型号的证明用在当前型号上",
                "user_message": (
                    f"你填写的应答中型号（{disp}）与现有原厂证据中的型号不一致，不能把其他型号的证明用在当前型号上，本次保持待核；"
                    "请核对并改为与证据一致的型号，或补充对应型号的原厂证明材料后再解除待核。"
                ),
            }
    assessment = assess_text_claims(response_text, evidence_texts)
    if not assessment["ok"]:
        return {
            "conflict": True,
            "code": str(assessment["code"]),
            "reason": str(assessment["reason"]),
            "user_message": str(assessment["user_message"]),
        }
    return {"conflict": False, "code": "none", "reason": "", "user_message": ""}

class _DeviationMutationMixin(_DeviationBase):
    def unmerge(self, scope: Scope, actor: ActorContext, body: Any) -> dict[str, Any]:
        request = body.model_dump(mode="json") if hasattr(body, "model_dump") else dict(body)
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            previous = self.repo.idempotent(conn, scope, actor, "deviation.unmerge", request["operation_key"], request)
            if previous:
                return previous
            self._check_revision(conn, scope, request.get("expected_deviation_revision"))
            target = self._row(conn, scope, request["row_id"])
            if target is None or target["domain"] != request.get("domain", "technical"):
                raise NotFoundError("合并行不存在或不属于当前领域", field="row_id")
            if target["revision"] != request.get("expected_revision"):
                raise StaleRevisionError("合并行已被修改，请刷新后重试")
            children = conn.execute(
                "SELECT h.* FROM deviation_rows_v11 h JOIN (SELECT row_id,MAX(revision) AS revision "
                "FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? GROUP BY row_id) x "
                "ON x.row_id=h.row_id AND x.revision=h.revision WHERE h.project_id=? AND h.lot_id=? "
                "AND json_extract(h.body_json,'$.merged_into')=?",
                (scope.project_id, scope.lot_id, scope.project_id, scope.lot_id, target["row_id"]),
            ).fetchall()
            if not children:
                raise InvalidInputError("该行没有可解除的合并关系", field="row_id")
            restored = []
            target_body = self._body_of(
                conn.execute(
                    "SELECT * FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? AND row_id=? "
                    "ORDER BY revision DESC LIMIT 1",
                    (scope.project_id, scope.lot_id, target["row_id"]),
                ).fetchone()
            )
            target_snapshot = target_body.pop("_merge_snapshot", None)
            if target_snapshot:
                self._write_row(
                    conn,
                    scope,
                    actor,
                    target["row_id"],
                    target["requirement"]["req_id"] if target["requirement"] else None,
                    target["requirement"]["revision"] if target["requirement"] else None,
                    target_snapshot.get("body") or target_body,
                    response_text=str(target_snapshot.get("response_text") or ""),
                    verdict=str(target_snapshot.get("verdict") or "needs_review"),
                    evidence_ids=target_snapshot.get("evidence_ids") or [],
                    vendor_anchors=target_snapshot.get("vendor_anchors") or [],
                )
                restored.append(target["row_id"])
            for child in children:
                body_json = self._body_of(child)
                child_snapshot = body_json.pop("_merge_snapshot", None)
                if child_snapshot:
                    body_json = child_snapshot.get("body") or body_json
                    child_response = str(child_snapshot.get("response_text") or "")
                    child_verdict = str(child_snapshot.get("verdict") or "needs_review")
                    child_evidence = child_snapshot.get("evidence_ids") or []
                    child_anchors = child_snapshot.get("vendor_anchors") or []
                else:
                    child_response = child["response_text"]
                    child_verdict = child["verdict"]
                    child_evidence = self._json_list(child["evidence_ids_json"])
                    child_anchors = self._json_dict_list(child["vendor_anchors_json"])
                body_json.pop("merged_into", None)
                body_json.pop("deleted_at", None)
                body_json.pop("deleted_batch_id", None)
                self._write_row(
                    conn,
                    scope,
                    actor,
                    child["row_id"],
                    child["req_id"],
                    child["requirement_revision"],
                    body_json,
                    response_text=child_response,
                    verdict=child_verdict,
                    evidence_ids=child_evidence,
                    vendor_anchors=child_anchors,
                )
                restored.append(child["row_id"])
            revision = self.repo.bump(conn, scope, "deviation_revision")
            self._audit(conn, scope, actor, target["row_id"], "row.unmerge", {"restored": restored})
            result = {"deviation_revision": revision, "restored_row_ids": restored}
            self.repo.remember(conn, scope, actor, "deviation.unmerge", request["operation_key"], request, result)
            return result

    def patch(self, scope: Scope, actor: ActorContext, row_id: str, body: Any) -> dict[str, Any]:
        request = body.model_dump(mode="json", exclude_unset=True) if hasattr(body, "model_dump") else dict(body)
        op = request.get("operation_key")
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            if op:
                previous = self.repo.idempotent(conn, scope, actor, "deviation.row.patch", op, request)
                if previous:
                    return previous
            current = self._row(conn, scope, row_id)
            if current is None:
                raise NotFoundError("偏离行不存在", field="row_id")
            if current["revision"] != request.get("expected_revision"):
                raise StaleRevisionError(
                    "偏离行已被修改，请刷新后重试", details={"current_revision": current["revision"]}
                )
            self._check_revision(conn, scope, request.get("expected_deviation_revision"))
            mutable = {
                "response_text",
                "verdict",
                "evidence_ids",
                "section_path",
                "requirement_text",
                "deviation_note",
                "deviation_flag",
                "readiness_color",
                "importance_level",
                "red_reason",
                "domain",
                "bid_section_ref",
            }
            if not (mutable & set(request)) and "human_locked" not in request:
                raise InvalidInputError("至少需要修改一个偏离字段", field="changes")
            requested_lock = request.get("human_locked")
            if requested_lock is False and actor.actor_type != "human":
                raise ScopeDeniedError("仅具名自然人可解锁人工锁行", field="human_locked")
            rtext = str(
                request.get("requirement_text")
                if request.get("requirement_text") is not None
                else current["requirement_text"] or ""
            )
            response = str(
                request.get("response_text")
                if request.get("response_text") is not None
                else current["response_text"] or ""
            )
            readiness = request.get("readiness_color") or current["readiness_color"]
            evidence = (
                request.get("evidence_ids") if request.get("evidence_ids") is not None else current["evidence_ids"]
            )
            response_changed = response.strip() != str(current["response_text"] or "").strip()
            conflict_report: dict[str, Any] = {"conflict": False, "code": "none", "reason": "", "user_message": ""}
            if response_changed:
                active_ev = _active_bound_evidence(
                    conn, scope, [str(item) for item in (evidence or []) if str(item).strip()]
                )
                if not active_ev:
                    has_refs = bool(evidence)
                    conflict_report = {
                        "conflict": True,
                        "code": "missing_evidence",
                        "reason": "当前行绑定证据已撤销或失效" if has_refs else "当前行尚未绑定有效原厂证据",
                        "user_message": (
                            "当前行绑定的原厂证据已撤销或失效，无法支持你修改后的应答，本次保持待核；"
                            "请补充有效原厂证明后再解除待核。"
                            if has_refs
                            else "当前行还没有绑定有效的原厂证据，无法支持你修改后的应答，本次保持待核；"
                            "请先绑定对应原厂证明后再解除待核。"
                        ),
                    }
                else:
                    ev_texts = [
                        str(item[1].get(k) or "")
                        for item in active_ev
                        for k in ("actual", "value")
                        if item[1].get(k) is not None
                    ] + [item[2] for item in active_ev]
                    ev_models = [
                        str(item[1].get("model") or "") for item in active_ev if str(item[1].get("model") or "").strip()
                    ]
                    conflict_report = _patch_evidence_conflict(response, ev_texts, ev_models)
            conflict_message = ""
            if conflict_report.get("conflict"):
                conflict_message = (
                    f"{conflict_report.get('user_message') or '新应答与原厂证据不一致，不能标为已举证。'}"
                    "已保留你的修改并锁定为红字待核，不会转为无偏离黑字；请按上述提示核对或补充原厂证明后再解除待核。"
                )
                readiness = "red_pending"
            if readiness == "black_ready" and not self._black_allowed(rtext, response, evidence):
                raise InvalidInputError("该行缺少可复核证据，不能直接标为黑字已坐实", field="readiness_color")
            flag_value = request.get("deviation_flag", current["deviation_flag"])
            if response.strip() and flag_value is None:
                flag_value = "pending_evidence"
            explicit_verdict = request.get("verdict")
            if explicit_verdict is not None:
                flag, verdict = self._flag(flag_value, explicit_verdict)
            else:
                flag = flag_value if isinstance(flag_value, str) and flag_value in _FLAG_VERDICT else None
                verdict = _FLAG_VERDICT.get(flag or "", current["verdict"])
            if readiness == "black_ready" and verdict in {"unfilled", "needs_review"}:
                if flag in {None, "pending_evidence"}:
                    flag = "none"
                verdict = _FLAG_VERDICT.get(flag or "none", "no_deviation")
            if conflict_message:
                flag = "pending_evidence"
                verdict = "needs_review"
            old_body = self._body_of(
                conn.execute(
                    "SELECT * FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? AND row_id=? "
                    "ORDER BY revision DESC LIMIT 1",
                    (scope.project_id, scope.lot_id, row_id),
                ).fetchone()
            )
            body_json = {
                **old_body,
                "section_path": request.get("section_path", current["section_path"]),
                "requirement_text": rtext,
                "concise_item_name": request.get("concise_item_name", current["concise_item_name"]),
                "original_marker": request.get("original_marker", current["original_marker"]),
                "owner": request.get("owner", current["owner"]),
                "importance_level": request.get("importance_level", current["importance_level"]),
                "deviation_flag": flag,
                "deviation_note": request.get("deviation_note", current["deviation_note"]),
                "readiness_color": readiness,
                "red_reason": (
                    conflict_message
                    if conflict_message
                    else (request.get("red_reason", current["red_reason"]) if readiness == "red_pending" else None)
                ),
                "verdict": verdict,
                "domain": request.get("domain", current.get("domain")),
                "bid_section_ref": request.get("bid_section_ref", current.get("bid_section_ref")),
            }
            if conflict_message:
                body_json["user_message"] = conflict_message
                normalized_response = _strip_response_style(_sanitize_pipe_artifacts(str(response)))
                body_json["rich_spans"] = (
                    [{"text": normalized_response, "color": "red", "source": "human_edit_unverified",
                      "asset_id": None, "vendor_id": None}]
                    if normalized_response else []
                )
            previous_locked = bool(current.get("human_locked"))
            if actor.actor_type == "human":
                if requested_lock is False:
                    new_locked = False
                elif requested_lock is True or bool(mutable & set(request)):
                    new_locked = True
                else:
                    new_locked = previous_locked
            else:
                new_locked = previous_locked
            if conflict_message:
                new_locked = True
            body_json["human_locked"] = new_locked
            history = conn.execute(
                "SELECT * FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? AND row_id=? "
                "ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, row_id),
            ).fetchone()
            self._write_row(
                conn,
                scope,
                actor,
                row_id,
                history["req_id"],
                history["requirement_revision"],
                body_json,
                response_text=str(response),
                verdict=str(verdict or ""),
                evidence_ids=evidence,
                vendor_anchors=current["vendor_anchors"],
                needs_sync=False,
            )
            conn.execute(
                "UPDATE deviation_current SET human_locked=?,human_locked_at=?,human_locked_by=? "
                "WHERE project_id=? AND lot_id=? AND row_id=?",
                (1 if new_locked else 0, iso() if new_locked else None,
                 actor.operator if new_locked else None, scope.project_id, scope.lot_id, row_id),
            )
            revision = self.repo.bump(conn, scope, "deviation_revision")
            self._audit(conn, scope, actor, row_id, "row.patch", {"after": body_json})
            if new_locked != previous_locked:
                try:
                    self.core.workbench.events.emit(
                        conn, scope, actor, event_type="human_lock.changed", module="deviation",
                        target_ids=[row_id], summary={"action_id": "deviation.patch", "module": "deviation",
                                                      "revision": revision},
                    )
                except Exception:
                    pass
            result = {**cast(dict[str, Any], self._row(conn, scope, row_id)), "deviation_revision": revision}
            if conflict_message:
                result["user_message"] = conflict_message
                result["warnings"] = [{
                    "code": "DEVIATION_EDIT_EVIDENCE_PENDING_REVIEW",
                    "severity": "warning",
                    "row_id": row_id,
                    "user_message": conflict_message,
                }]
            if op:
                self.repo.remember(conn, scope, actor, "deviation.row.patch", op, request, result)
            return result

    def delete_rows(self, scope: Scope, actor: ActorContext, body: Any) -> dict[str, Any]:
        request = body.model_dump(mode="json") if hasattr(body, "model_dump") else dict(body)
        op = request.get("operation_key")
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            if op:
                previous = self.repo.idempotent(conn, scope, actor, "deviation.row.delete", op, request)
                if previous:
                    return previous
            self._sync_projection(conn, scope)
            self._check_revision(conn, scope, request.get("expected_deviation_revision"))
            ids = request.get("row_ids") or []
            if not ids or len(ids) != len(set(ids)):
                raise InvalidInputError("删除行 ID 不能为空且不能重复", field="row_ids")
            req_domain = request.get("domain")
            current_rows = []
            for row_id in ids:
                current = self._row(conn, scope, row_id)
                if current is None or current["display_no"] is None:
                    raise InvalidInputError("只能删除当前活动偏离行", field="row_ids")
                if req_domain is not None and current["domain"] != req_domain:
                    raise InvalidInputError("只能删除当前偏离表域的活动行", field="row_ids")
                current_rows.append(current)
            state = self.repo.state(conn, scope)
            target = int(state["deviation_revision"]) + 1
            batch_id = self._batch(
                conn,
                scope,
                actor,
                "delete",
                op or new_id("OP"),
                int(state["deviation_revision"]),
                target,
                [
                    {
                        "row_id": row["row_id"],
                        "rank": _RANK[row["importance_level"]],
                        "display_order": row["display_order"],
                    }
                    for row in current_rows
                ],
                request.get("reason"),
            )
            now = iso()
            for row in current_rows:
                body_json = self._body_of(
                    conn.execute(
                        "SELECT * FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? AND row_id=? "
                        "ORDER BY revision DESC LIMIT 1",
                        (scope.project_id, scope.lot_id, row["row_id"]),
                    ).fetchone()
                )
                body_json.update({"deleted_at": now, "deleted_batch_id": batch_id})
                history = conn.execute(
                    "SELECT * FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? AND row_id=? "
                    "ORDER BY revision DESC LIMIT 1",
                    (scope.project_id, scope.lot_id, row["row_id"]),
                ).fetchone()
                self._write_row(
                    conn,
                    scope,
                    actor,
                    row["row_id"],
                    history["req_id"],
                    history["requirement_revision"],
                    body_json,
                    response_text=row["response_text"],
                    verdict=row["verdict"],
                    evidence_ids=row["evidence_ids"],
                    vendor_anchors=row["vendor_anchors"],
                )
            revision = self.repo.bump(conn, scope, "deviation_revision")
            for row in current_rows:
                self._audit(conn, scope, actor, row["row_id"], "row.delete", {"batch_id": batch_id})
            result = {"deviation_revision": revision, "deleted_batch_id": batch_id, "deleted_count": len(current_rows)}
            if op:
                self.repo.remember(conn, scope, actor, "deviation.row.delete", op, request, result)
            return result

    def restore_rows(self, scope: Scope, actor: ActorContext, body: Any) -> dict[str, Any]:
        request = body.model_dump(mode="json") if hasattr(body, "model_dump") else dict(body)
        op = request.get("operation_key")
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            if op:
                previous = self.repo.idempotent(conn, scope, actor, "deviation.row.restore", op, request)
                if previous:
                    return previous
            self._check_revision(conn, scope, request.get("expected_deviation_revision"))
            batch = conn.execute(
                "SELECT * FROM deviation_edit_batches WHERE project_id=? AND lot_id=? AND batch_id=?",
                (scope.project_id, scope.lot_id, request.get("deleted_batch_id")),
            ).fetchone()
            if batch is None or batch["kind"] != "delete":
                raise NotFoundError("删除批次不存在", field="deleted_batch_id")
            members = json_load(batch["members_json"], [])
            if members and all(
                (self._row(conn, scope, member["row_id"]) or {}).get("display_no") is not None for member in members
            ):
                raise InvalidStateError("该删除批次已经撤销，不能重复使用", code="BATCH_ALREADY_RESTORED")
            req_domain = request.get("domain")
            if req_domain is not None:
                for member in members:
                    member_row = self._row(conn, scope, member["row_id"])
                    if member_row is not None and member_row["domain"] != req_domain:
                        raise InvalidInputError("不能跨偏离表域撤销删除批次", field="deleted_batch_id")
            restored = 0
            for member in members:
                row = self._row(conn, scope, member["row_id"])
                if row is None:
                    continue
                if row["display_no"] is not None:
                    continue
                last = conn.execute(
                    "SELECT * FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? AND row_id=? "
                    "ORDER BY revision DESC LIMIT 1",
                    (scope.project_id, scope.lot_id, member["row_id"]),
                ).fetchone()
                body_json = self._body_of(last)
                body_json.pop("deleted_at", None)
                body_json.pop("deleted_batch_id", None)
                body_json["display_order"] = int(member.get("display_order") or 999999)
                self._write_row(
                    conn,
                    scope,
                    actor,
                    member["row_id"],
                    last["req_id"],
                    last["requirement_revision"],
                    body_json,
                    response_text=row["response_text"],
                    verdict=row["verdict"],
                    evidence_ids=row["evidence_ids"],
                    vendor_anchors=row["vendor_anchors"],
                )
                restored += 1
            revision = self.repo.bump(conn, scope, "deviation_revision")
            result = {"deviation_revision": revision, "restored_count": restored}
            if op:
                self.repo.remember(conn, scope, actor, "deviation.row.restore", op, request, result)
            return result

    def merge_rows(self, scope: Scope, actor: ActorContext, body: Any) -> dict[str, Any]:
        request = body.model_dump(mode="json") if hasattr(body, "model_dump") else dict(body)
        op = request.get("operation_key")
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            if op:
                previous = self.repo.idempotent(conn, scope, actor, "deviation.row.merge", op, request)
                if previous:
                    return previous
            self._sync_projection(conn, scope)
            self._check_revision(conn, scope, request.get("expected_deviation_revision"))
            left_id, right_id = request["left"]["row_id"], request["right"]["row_id"]
            left, right = self._row(conn, scope, left_id), self._row(conn, scope, right_id)
            if left is None or right is None or left["display_no"] is None or right["display_no"] is None:
                raise InvalidInputError("只能合并两个活动偏离行", field="row_id")
            if left["domain"] != right["domain"]:
                raise InvalidInputError("只能合并同一偏离表域的相邻两行", field="right")
            req_domain = request.get("domain")
            if req_domain is not None and left["domain"] != req_domain:
                raise InvalidInputError("只能合并当前偏离表域的活动行", field="row_id")
            if (
                left["revision"] != request["left"]["expected_revision"]
                or right["revision"] != request["right"]["expected_revision"]
            ):
                raise StaleRevisionError("偏离行已被修改，请刷新后重试")
            if right["display_no"] != left["display_no"] + 1:
                raise InvalidInputError("只能合并当前排序相邻的两行，左行在前", field="right")
            merged = request.get("merged_fields") or {}
            if (
                merged.get("section_path") is None
                and left["section_path"] != right["section_path"]
                and right["section_path"]
            ):
                raise InvalidInputError("两行章节路径不同，请显式选择合并后的章节", field="merged_fields")
            if merged.get("requirement_text") is None:
                req_text = left["requirement_text"]
                if right["requirement_text"] and right["requirement_text"] not in req_text:
                    req_text = f"{req_text}\n{right['requirement_text']}"
            else:
                req_text = merged["requirement_text"]
            response = merged.get("response_text")
            if response is None:
                if left["response_text"] and right["response_text"] and left["response_text"] != right["response_text"]:
                    raise InvalidInputError("两行应答不同，请显式选择合并后的应答", field="merged_fields")
                response = left["response_text"] or right["response_text"]
            left_flag = left["deviation_flag"]
            right_flag = right["deviation_flag"]
            risk_order = {"none": 0, "positive": 1, "pending_evidence": 2, "negative": 3}
            flag = max(
                (left_flag or "pending_evidence", right_flag or "pending_evidence"),
                key=lambda item: risk_order.get(item, 2),
            )
            if flag not in _FLAG_VERDICT:
                flag = "pending_evidence"
            left_snapshot = {
                "body": self._body_of(
                    conn.execute(
                        "SELECT * FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? AND row_id=? "
                        "ORDER BY revision DESC LIMIT 1",
                        (scope.project_id, scope.lot_id, left_id),
                    ).fetchone()
                ),
                "response_text": left["response_text"],
                "verdict": left["verdict"],
                "evidence_ids": left["evidence_ids"],
                "vendor_anchors": left["vendor_anchors"],
            }
            right_snapshot = {
                "body": self._body_of(
                    conn.execute(
                        "SELECT * FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? AND row_id=? "
                        "ORDER BY revision DESC LIMIT 1",
                        (scope.project_id, scope.lot_id, right_id),
                    ).fetchone()
                ),
                "response_text": right["response_text"],
                "verdict": right["verdict"],
                "evidence_ids": right["evidence_ids"],
                "vendor_anchors": right["vendor_anchors"],
            }
            body_json = {
                "section_path": merged.get("section_path", left["section_path"] or right["section_path"]),
                "requirement_text": req_text,
                "concise_item_name": merged.get(
                    "concise_item_name", left["concise_item_name"] or right["concise_item_name"]
                ),
                "original_marker": left["original_marker"] or right["original_marker"],
                "owner": merged.get("owner", left["owner"]),
                "importance_level": left["importance_level"]
                if _RANK[left["importance_level"]] <= _RANK[right["importance_level"]]
                else right["importance_level"],
                "deviation_flag": flag,
                "deviation_note": merged.get("deviation_note", left["deviation_note"] or right["deviation_note"]),
                "readiness_color": "red_pending",
                "red_reason": "合并后待重新核验证据",
                "domain": left["domain"],
                "display_order": left["display_order"],
                "requirement_refs": left["requirement_refs"]
                + [ref for ref in right["requirement_refs"] if ref not in left["requirement_refs"]],
                "_merge_snapshot": left_snapshot,
            }
            history = conn.execute(
                "SELECT * FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? AND row_id=? "
                "ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, left_id),
            ).fetchone()
            self._write_row(
                conn,
                scope,
                actor,
                left_id,
                history["req_id"],
                history["requirement_revision"],
                body_json,
                response_text=response,
                verdict="needs_review",
                evidence_ids=[item for item in left["evidence_ids"] if item in right["evidence_ids"]],
                vendor_anchors=left["vendor_anchors"],
            )
            right_last = conn.execute(
                "SELECT * FROM deviation_rows_v11 WHERE project_id=? AND lot_id=? AND row_id=? "
                "ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, right_id),
            ).fetchone()
            right_body = self._body_of(right_last)
            right_body.update(
                {
                    "merged_into": left_id,
                    "deleted_at": iso(),
                    "deleted_batch_id": None,
                    "_merge_snapshot": right_snapshot,
                }
            )
            self._write_row(
                conn,
                scope,
                actor,
                right_id,
                right_last["req_id"],
                right_last["requirement_revision"],
                right_body,
                response_text=right["response_text"],
                verdict=right["verdict"],
                evidence_ids=right["evidence_ids"],
                vendor_anchors=right["vendor_anchors"],
            )
            revision = self.repo.bump(conn, scope, "deviation_revision")
            self._audit(conn, scope, actor, left_id, "row.merge", {"left": left_id, "right": right_id})
            result = {"deviation_revision": revision, "row": self._row(conn, scope, left_id), "merged_row_id": right_id}
            if op:
                self.repo.remember(conn, scope, actor, "deviation.row.merge", op, request, result)
            return result
