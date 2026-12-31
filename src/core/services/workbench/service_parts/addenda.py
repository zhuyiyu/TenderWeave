"""Addendum, warning and resume/extract delegation methods (S2.06)."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from core.errors import NotFoundError
from core.models import ActorContext, Scope
from core.services.workbench.repository import json_load

DEFAULT_ADDENDUM_APPLY_BATCH_SIZE = 200


def plan_addendum_apply(
    view: Mapping[str, Any],
    *,
    targets: Sequence[str] | None = None,
    timeline_fields: Sequence[str] | None = None,
    batch_size: int = DEFAULT_ADDENDUM_APPLY_BATCH_SIZE,
) -> dict[str, Any]:
    """Plan addendum application: candidate selection, dedupe, full timeline defaults, batches."""
    candidates = [
        item for item in (view.get("changes") or []) if isinstance(item, Mapping) and item.get("state") == "candidate"
    ]
    requested_targets = [str(item).strip() for item in (targets or []) if str(item).strip()]
    if targets:
        wanted = set(str(item) for item in targets)
        candidates = [
            item
            for item in candidates
            if str(item.get("change_id") or "") in wanted or str(item.get("req_id") or "") in wanted
        ]
        if not candidates:
            return {
                "state": "no_targets",
                "error": "指定的补遗变更不存在或已生效",
                "targets": [],
                "timeline_fields": [],
                "batches": [],
            }
    requested_fields = list(timeline_fields or [])
    raw_fields = requested_fields if requested_fields else list(view.get("pending_timeline_fields") or [])
    selected_timeline = list(dict.fromkeys(str(field) for field in raw_fields if str(field).strip()))
    already_effective = bool(not targets and not timeline_fields and view.get("state") == "effective")
    if already_effective:
        return {
            "state": "already_effective",
            "targets": [],
            "timeline_fields": selected_timeline,
            "batches": [],
        }
    all_targets: list[dict[str, Any]] = []
    seen_change_ids: set[str] = set()
    for item in candidates:
        change_id = str(item.get("change_id") or "")
        if not change_id or change_id in seen_change_ids:
            continue
        seen_change_ids.add(change_id)
        all_targets.append(
            {
                "change_id": change_id,
                "req_id": item.get("req_id"),
                "expected_requirement_revision": item.get("old_revision"),
                "action": "apply",
            }
        )
    size = max(1, int(batch_size or DEFAULT_ADDENDUM_APPLY_BATCH_SIZE))
    batches = [all_targets[index : index + size] for index in range(0, len(all_targets), size)] or [[]]
    return {
        "state": "ready",
        "targets": all_targets,
        "timeline_fields": selected_timeline,
        "batches": batches,
        "requested_targets": requested_targets,
    }


class AddendaMixin:
    repo: Any
    tender: Any

    def addendum(self, scope: Scope, actor: ActorContext, addendum_id: str) -> dict[str, Any]:
        with self.repo.open(scope, actor) as (_, conn, _repo):
            rows = conn.execute(
                "SELECT * FROM addendum_changes WHERE project_id=? AND lot_id=? AND addendum_id=?",
                (scope.project_id, scope.lot_id, addendum_id),
            ).fetchall()
            if not rows:
                v12_only = conn.execute(
                    "SELECT * FROM tender_addenda_v12 WHERE project_id=? AND lot_id=? AND addendum_id=? "
                    "ORDER BY revision DESC LIMIT 1",
                    (scope.project_id, scope.lot_id, addendum_id),
                ).fetchone()
                if v12_only is None:
                    raise NotFoundError("补遗不存在", field="addendum_id")
                candidate = self.tender.clean_timeline(json_load(v12_only["timeline_json"], {}))
                return {
                    "addendum_id": addendum_id,
                    "source_ref": json_load(v12_only["source_ref_json"], {}),
                    "revision": int(v12_only["revision"]),
                    "baseline_revision": int(v12_only["baseline_revision"]),
                    "state": v12_only["state"],
                    "changes": [],
                    "timeline": candidate,
                    "timeline_candidates": candidate,
                    "pending_timeline_fields": [
                        field
                        for field in (
                            "clarification_deadline",
                            "bid_deadline",
                            "submission_mode",
                            "presentation_required",
                            "bid_validity_days",
                        )
                        if candidate.get(field) is not None
                    ],
                    "generation_mode": "ai",
                }
            source = conn.execute(
                "SELECT * FROM sources WHERE project_id=? AND lot_id=? AND source_doc_id=?",
                (scope.project_id, scope.lot_id, rows[0]["source_doc_id"]),
            ).fetchone()
            v12 = conn.execute(
                "SELECT * FROM tender_addenda_v12 WHERE project_id=? AND lot_id=? AND addendum_id=? "
                "ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, addendum_id),
            ).fetchone()
            detail_rows = []
            if v12 is not None:
                detail_rows = conn.execute(
                    "SELECT * FROM tender_addendum_change_details WHERE project_id=? AND lot_id=? "
                    "AND addendum_id=? AND revision=?",
                    (scope.project_id, scope.lot_id, addendum_id, int(v12["revision"])),
                ).fetchall()
            from core.services.workbench.tender import _valid_workbench_id

            valid_req_ids = {
                str(item["req_id"])
                for item in conn.execute(
                    "SELECT DISTINCT req_id FROM v11_requirements WHERE project_id=? AND lot_id=?",
                    (scope.project_id, scope.lot_id),
                ).fetchall()
            }
            allowed_states = {"candidate", "effective", "stale", "acknowledged"}
            mapping = {
                "add": "added",
                "modify": "modified",
                "revoke": "withdrawn",
                "clarify": "clarified",
                "conflict": "clarified",
            }
            changes = []
            if detail_rows:
                for index, row in enumerate(detail_rows, start=1):
                    details = json_load(row["details_json"], {})
                    if not isinstance(details, dict):
                        details = {}
                    is_timeline = details.get("target_kind") == "timeline"
                    change_id = _valid_workbench_id(row["change_id"]) or f"AIC-{index:03d}"
                    target_req = (
                        None
                        if is_timeline
                        else _valid_workbench_id(
                            details.get("target_req_id")
                            or details.get("req_id")
                            or details.get("matched_requirement_id")
                        )
                    )
                    if target_req is not None and target_req not in valid_req_ids:
                        target_req = None
                    if not target_req and not is_timeline:
                        code_match = re.search(
                            r"(?<![A-Za-z0-9])[A-Za-z]{2,12}[-_]\d{2,5}(?!\d)",
                            str(row["target_section_path"] or "") + " " + str(row["addendum_quote"] or ""),
                        )
                        if code_match:
                            found = conn.execute(
                                "SELECT req_id FROM v11_requirements WHERE project_id=? AND lot_id=? "
                                "AND is_current=1 AND instr(lower(source_quote), lower(?)) > 0 ORDER BY req_id LIMIT 1",
                                (scope.project_id, scope.lot_id, code_match.group(0)),
                            ).fetchone()
                            target_req = found["req_id"] if found and found["req_id"] in valid_req_ids else None
                    original_locators: list[dict[str, Any]] = []
                    addendum_locators: list[dict[str, Any]] = []
                    if target_req:
                        locators = conn.execute(
                            "SELECT revision,locator_json FROM tender_requirement_locators "
                            "WHERE project_id=? AND lot_id=? AND req_id=? ORDER BY revision",
                            (scope.project_id, scope.lot_id, target_req),
                        ).fetchall()
                        for index, locator in enumerate(locators):
                            value = json_load(locator["locator_json"], {})
                            if not isinstance(value, dict):
                                continue
                            if index == len(locators) - 1:
                                addendum_locators.append(value)
                            else:
                                original_locators.append(value)
                    change_type = str(row["change_type"] or "clarify")
                    if change_type not in mapping:
                        change_type = "clarify"
                    surfaces = json_load(row["affected_surfaces_json"], [])
                    if not isinstance(surfaces, list):
                        surfaces = []
                    state = str(row["state"] or "candidate")
                    changes.append(
                        {
                            "change_id": change_id,
                            "change": mapping.get(change_type, "clarified"),
                            "req_id": target_req,
                            "old_revision": None,
                            "new_quote": row["addendum_quote"],
                            "anchors": [],
                            "match": "unique" if target_req else "unmatched",
                            "change_type": change_type,
                            "target_section_path": row["target_section_path"],
                            "original_quote": row["original_quote"],
                            "addendum_quote": row["addendum_quote"],
                            "impact_summary": row["impact_summary"],
                            "affected_surfaces": surfaces[:20],
                            "original_locators": original_locators,
                            "addendum_locators": addendum_locators,
                            "state": state if state in allowed_states else "candidate",
                        }
                    )
            else:
                changes = []
                for index, row in enumerate(rows, start=1):
                    req_id = _valid_workbench_id(row["req_id"])
                    if req_id is not None and req_id not in valid_req_ids:
                        req_id = None
                    change_kind = str(row["change_kind"] or "clarified")
                    if change_kind not in {"added", "modified", "withdrawn", "clarified"}:
                        change_kind = "clarified"
                    state = str(row["state"] or "candidate")
                    old_revision = row["old_revision"]
                    changes.append(
                        {
                            "change_id": _valid_workbench_id(row["change_id"]) or f"CHG-{index:03d}",
                            "change": change_kind,
                            "req_id": req_id,
                            "old_revision": int(old_revision)
                            if isinstance(old_revision, int) and old_revision >= 1
                            else None,
                            "new_quote": row["new_quote"],
                            "anchors": [],
                            "match": "unique" if req_id else "unmatched",
                            "state": state if state in allowed_states else "candidate",
                        }
                    )
            candidate = self.tender.clean_timeline(json_load(v12["timeline_json"], {})) if v12 is not None else {}
            ext = json_load(source["ext_json"], {}) if source is not None else {}
            if not isinstance(ext, dict):
                ext = {}
            generation_mode = ext.get("generation_mode")
            if not isinstance(generation_mode, str) or generation_mode not in {"ai", "rule_only", "legacy"}:
                generation_mode = "legacy"
            return {
                "addendum_id": addendum_id,
                "source_ref": {
                    "source_doc_id": rows[0]["source_doc_id"],
                    "version": 1,
                    "sha256": source["sha256"] if source else "0" * 64,
                },
                "revision": int(v12["revision"]) if v12 is not None else 1,
                "baseline_revision": int(rows[0]["baseline_revision"]),
                "state": (
                    v12["state"]
                    if v12 is not None and v12["state"] in {"candidate", "effective", "stale"}
                    else (rows[0]["state"] if rows[0]["state"] in {"candidate", "effective", "stale"} else "candidate")
                ),
                "changes": changes,
                "timeline": candidate,
                "timeline_candidates": candidate,
                "pending_timeline_fields": [
                    field
                    for field in (
                        "clarification_deadline",
                        "bid_deadline",
                        "submission_mode",
                        "presentation_required",
                        "bid_validity_days",
                    )
                    if candidate.get(field) is not None
                ],
                "generation_mode": generation_mode,
            }

    def addendum_apply_plan(
        self,
        view: Mapping[str, Any],
        *,
        targets: Sequence[str] | None = None,
        timeline_fields: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        return plan_addendum_apply(view, targets=targets, timeline_fields=timeline_fields)

    def apply_addendum(self, scope: Scope, actor: ActorContext, addendum_id: str, body) -> dict[str, Any]:
        return self.tender.addendum_apply(scope, actor, addendum_id, body)

    def compute_addendum_impact(
        self, scope: Scope, actor: ActorContext, addendum_id: str | None = None
    ) -> dict[str, Any]:
        return self.tender.compute_addendum_impact(scope, actor, addendum_id)

    def apply_addendum_impact(
        self,
        scope: Scope,
        actor: ActorContext,
        *,
        impact_id: str | None = None,
        addendum_id: str | None = None,
        force_unlock_ids: list[str] | None = None,
        operation_key: str | None = None,
    ) -> dict[str, Any]:
        return self.tender.apply_addendum_impact(
            scope,
            actor,
            impact_id=impact_id,
            addendum_id=addendum_id,
            force_unlock_ids=force_unlock_ids,
            operation_key=operation_key,
        )

    def list_warnings(
        self,
        scope: Scope,
        actor: ActorContext,
        *,
        state: str = "open",
        importance_level: str | None = None,
        baseline_revision: int | None = None,
    ) -> dict[str, Any]:
        return self.tender.list_warnings(
            scope, actor, state=state, importance_level=importance_level, baseline_revision=baseline_revision
        )

    def resolve_warning(self, scope: Scope, actor: ActorContext, warning_id: str, body: Any) -> dict[str, Any]:
        return self.tender.resolve_warning(scope, actor, warning_id, body)

    def resume_ingest(
        self,
        scope: Scope,
        actor: ActorContext,
        *,
        checkpoint_id: str | None = None,
        bypass_cache: bool = False,
        operation_key: str,
        enqueue: bool = False,
    ) -> dict[str, Any]:
        return self.tender.resume_ingest(
            scope,
            actor,
            checkpoint_id=checkpoint_id,
            bypass_cache=bypass_cache,
            operation_key=operation_key,
            enqueue=enqueue,
        )

    def extract_chapter(
        self, scope: Scope, actor: ActorContext, chapter_id: str, *, operation_key: str, bypass_cache: bool = False
    ) -> dict[str, Any]:
        return self.tender.extract_chapter(
            scope, actor, chapter_id, operation_key=operation_key, bypass_cache=bypass_cache
        )
