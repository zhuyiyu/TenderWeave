"""Addendum confirmation, deterministic BFS dirty propagation and rerun plans."""

from __future__ import annotations

import json
from pathlib import Path

from core.errors import InvalidInputError, InvalidStateError
from core.models import ActorContext, ConfirmAddendum, RerunPlanItem, RerunPlanView
from core.services.common import find_idempotent, load_repo, request_digest
from core.storage.db import new_plan_id, transaction
from core.storage.lock import lot_lock


class AddendumService:
    def __init__(self, projects_root: Path) -> None:
        self.projects_root = projects_root.resolve()

    def confirm_addendum(self, req: ConfirmAddendum, actor: ActorContext) -> RerunPlanView:
        paths, conn, repo = load_repo(self.projects_root, req.scope, actor)
        digest = request_digest(req.model_dump(mode="json"))
        try:
            existing = find_idempotent(
                repo,
                req.scope,
                event_type="addendum_confirmed",
                operation_key=req.operation_key,
                actor=actor,
                digest=digest,
            )
            if existing is not None:
                details = json.loads(existing["details_json"])
                return repo.plan_view(req.scope, details["plan_id"])
            addendum = repo.get_source(req.scope, req.addendum_source_doc_id)
            if addendum["source_kind"] != "addendum":
                raise InvalidInputError("只有 addendum 类型来源可以提交补遗确认", field="addendum_source_doc_id")
            units = repo.get_units(req.scope, req.addendum_source_doc_id)
            if not units:
                raise InvalidStateError("补遗没有可索引文本")
            explicit_targets = bool(req.targets)
            if explicit_targets:
                if not req.addendum_source_version or not req.addendum_source_sha256:
                    raise InvalidInputError(
                        "逐条绑定补标必须同时提供来源版本与 SHA-256",
                        field="addendum_source_version",
                    )
                if (
                    addendum["version_label"] != req.addendum_source_version
                    or addendum["sha256"] != req.addendum_source_sha256
                ):
                    from core.errors import StaleSourceVersionError

                    raise StaleSourceVersionError("补遗来源业务版次(version_label)或 SHA-256 已变化")
                if {target.req_id for target in req.targets} != set(req.target_req_ids):
                    raise InvalidInputError(
                        "targets 必须逐条覆盖 target_req_ids，不得重复或遗漏",
                        field="targets",
                    )
                valid_unit_ids = {str(row["unit_id"]) for row in units}
                for target in req.targets:
                    if not set(target.unit_ids) <= valid_unit_ids:
                        raise InvalidInputError(
                            f"{target.req_id} 存在不属于当前补遗版本的切片",
                            field="unit_ids",
                        )
            plan_id = new_plan_id()
            affected: list[RerunPlanItem] = []
            directives: dict[str, dict[str, object]] = {}
            seed_ids: list[str] = []
            with lot_lock(paths, req.scope.lot_id):
                with transaction(conn):
                    target_map = {target.req_id: target for target in req.targets}
                    for req_id in req.target_req_ids:
                        row = repo.current_item(req.scope, req_id)
                        if row is None or row["item_kind"] != "requirement":
                            raise InvalidInputError(
                                f"目标条款不存在或不是条款: {req_id}", field="target_req_ids"
                            )
                        target = target_map.get(req_id)
                        if target is not None:
                            if int(row["revision"]) != target.expected_revision:
                                from core.errors import StaleRevisionError

                                raise StaleRevisionError(
                                    f"{req_id} revision 已变化", field="expected_revision"
                                )
                            unit = next(
                                (candidate for candidate in units
                                 if str(candidate["unit_id"]) in set(target.unit_ids)),
                                None,
                            )
                        else:
                            unit = next(
                                (candidate for candidate in units if req_id in candidate["raw_text"]),
                                units[0],
                            )
                        previous_body = json.loads(row["body_json"])
                        old_anchor = previous_body.get("anchor", {})
                        if target is None:
                            # Legacy `--target` shape keeps its historical source
                            # update, but MUST still persist a directive so a
                            # second rerun of the same plan cannot fall back to
                            # the already-refreshed trigger as "old".
                            repo.update_current_item(
                                scope=req.scope,
                                item_id=req_id,
                                source_doc_id=req.addendum_source_doc_id,
                                source_unit_id=int(unit["unit_id"]),
                            )
                        directives[req_id] = {
                            "req_id": req_id,
                            "expected_revision": int(row["revision"]),
                            "addendum_source_doc_id": req.addendum_source_doc_id,
                            "addendum_source_version": req.addendum_source_version or addendum["version_label"],
                            "addendum_source_sha256": req.addendum_source_sha256 or addendum["sha256"],
                            "unit_ids": list(target.unit_ids) if target is not None else [str(unit["unit_id"])],
                            "supersedes_source_doc_id": row["source_doc_id"],
                            "supersedes_source_version": old_anchor.get("doc_version"),
                            "old_trigger_verbatim": previous_body.get("time_start_trigger"),
                            "old_trigger_key": previous_body.get("time_trigger_key"),
                            "confirmation_receipt_id": plan_id,
                        }
                        if unit is None:
                            raise InvalidInputError(
                                f"{req_id} 的补标切片不唯一或不存在",
                                field="unit_ids",
                            )
                        repo.mark_stale(
                            req.scope,
                            req_id,
                            reason=req.reason,
                            addendum_doc_id=req.addendum_source_doc_id,
                        )
                        repo.update_current_item(
                            scope=req.scope,
                            item_id=req_id,
                            ext_patch={
                                "previous_source_doc_id": row["source_doc_id"],
                                "previous_version": previous_body.get("anchor", {}).get("doc_version"),
                                "previous_condition": previous_body.get("time_start_trigger"),
                                "pending_addendum_unit": unit["page_or_section"],
                            },
                        )
                        seed_ids.append(req_id)
                        affected.append(
                            RerunPlanItem(
                                stage=row["stage"],
                                item_id=req_id,
                                expected_revision=row["revision"],
                                action="refresh",
                            )
                        )
                    queue = list(seed_ids)
                    visited = set(seed_ids)
                    while queue:
                        prerequisite = queue.pop(0)
                        for dependent_id in repo.dependent_current_ids(req.scope, prerequisite):
                            if dependent_id in visited:
                                continue
                            dependent = repo.current_item(req.scope, dependent_id)
                            if dependent is None:
                                continue
                            visited.add(dependent_id)
                            queue.append(dependent_id)
                            affected.append(
                                RerunPlanItem(
                                    stage=dependent["stage"],
                                    item_id=dependent_id,
                                    expected_revision=dependent["revision"],
                                    action="refresh",
                                )
                            )
                            repo.mark_stale(
                                req.scope,
                                dependent_id,
                                reason=req.reason,
                                addendum_doc_id=req.addendum_source_doc_id,
                            )
                    affected.sort(key=lambda item: (item.stage, item.item_id))
                    earliest = min(item.stage for item in affected)
                    repo.insert_plan(
                        scope=req.scope,
                        plan_id=plan_id,
                        cause_source_doc_id=req.addendum_source_doc_id,
                        earliest_stage=earliest,
                        operator=actor.operator,
                        items=affected,
                    )
                    for req_id, directive in directives.items():
                        repo.conn.execute(
                            """UPDATE rerun_plan_items SET confirmed_addendum_directive=?
                               WHERE project_id=? AND lot_id=? AND plan_id=? AND stage=2 AND item_id=?""",
                            (json.dumps(directive, ensure_ascii=False), req.scope.project_id,
                             req.scope.lot_id, plan_id, req_id),
                        )
                    repo.mark_checkpoints_stale_for_items(
                        req.scope, [item.item_id for item in affected]
                    )
                    repo.conn.execute(
                        """UPDATE workflow_runs SET status='superseded'
                           WHERE project_id=? AND lot_id=? AND status IN ('queued','running','waiting_review')""",
                        (req.scope.project_id, req.scope.lot_id),
                    )
                    repo.append_audit(
                        scope=req.scope,
                        event_type="addendum_confirmed",
                        target_type="rerun_plan",
                        target_id=plan_id,
                        operator=actor.operator,
                        operation_key=req.operation_key,
                        request_digest=digest,
                        details={
                            "plan_id": plan_id,
                            "addendum_source_doc_id": req.addendum_source_doc_id,
                            "target_req_ids": req.target_req_ids,
                            "affected": [item.model_dump(mode="json") for item in affected],
                            "earliest_stage": earliest,
                            "confirmed_addendum_directives": directives,
                        },
                    )
            return repo.plan_view(req.scope, plan_id)
        finally:
            conn.close()
