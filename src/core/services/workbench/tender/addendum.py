from __future__ import annotations

import re
from typing import Any
from core.errors import InvalidInputError, NotFoundError
from core.models import ActorContext, Scope
from core.services.workbench.repository import StaleRevisionError, iso, json_dump, json_load, new_id
from .chapter_map import _hidden_commercial
from .schemas import _CLAUSE_CODE_RE, _COMMERCIAL_HINTS, _REQ_ID_RE, _TenderBase, _marker_level, _row_get, _valid_workbench_id
from .warnings_and_resume import _rollover_open_warnings

class _TenderAddendumMixin(_TenderBase):
    def compute_addendum_impact(self, scope: Scope, actor: ActorContext,
                                addendum_id: str | None = None) -> dict[str, Any]:
        with self.repo.transaction(scope, actor) as (_paths, conn, _repo):
            resolved = str(addendum_id or "").strip()
            if resolved:
                exists = conn.execute(
                    "SELECT 1 FROM tender_addendum_change_details WHERE project_id=? AND lot_id=? AND addendum_id=? "
                    "UNION SELECT 1 FROM addendum_changes WHERE project_id=? AND lot_id=? AND addendum_id=? "
                    "UNION SELECT 1 FROM tender_addenda_v12 WHERE project_id=? AND lot_id=? AND addendum_id=? "
                    "LIMIT 1",
                    (scope.project_id, scope.lot_id, resolved, scope.project_id, scope.lot_id, resolved,
                     scope.project_id, scope.lot_id, resolved)).fetchone()
                if exists is None:
                    by_source = conn.execute(
                        "SELECT addendum_id FROM addendum_changes WHERE project_id=? AND lot_id=? AND source_doc_id=? "
                        "UNION SELECT addendum_id FROM tender_addenda_v12 WHERE project_id=? AND lot_id=? "
                        "AND json_extract(source_ref_json,'$.source_doc_id')=? LIMIT 1",
                        (scope.project_id, scope.lot_id, resolved, scope.project_id, scope.lot_id, resolved)).fetchone()
                    if by_source is not None:
                        resolved = str(by_source["addendum_id"])
            if not resolved:
                latest = conn.execute(
                    "SELECT addendum_id FROM tender_addenda_v12 WHERE project_id=? AND lot_id=? "
                    "ORDER BY created_at DESC, revision DESC LIMIT 1",
                    (scope.project_id, scope.lot_id)).fetchone()
                if latest is None:
                    latest = conn.execute(
                        "SELECT addendum_id FROM addendum_changes WHERE project_id=? AND lot_id=? LIMIT 1",
                        (scope.project_id, scope.lot_id)).fetchone()
                resolved = str(latest["addendum_id"]) if latest is not None else ""
            if not resolved:
                raise NotFoundError("补遗不存在", field="addendum_id")
            rows, source_ref = self._addendum_rows_for_plan(conn, scope, resolved)
            if not rows:
                raise NotFoundError("补遗变更不存在", field="addendum_id")
            affected_reqs: list[str] = []
            affected_rows: list[str] = []
            affected_modules: list[str] = []
            locked_conflicts: list[dict[str, Any]] = []
            resolved_changes: list[dict[str, Any]] = []
            for change in rows:
                ctype = str(change["change_type"] or "clarify")
                if ctype not in {"add", "modify", "revoke", "clarify"}:
                    ctype = "clarify"
                quote = str(change.get("addendum_quote") or "")
                req_id = str(change.get("req_id") or "")
                if ctype in {"modify", "revoke"} and not req_id and change.get("original_quote"):
                    found = conn.execute(
                        "SELECT req_id FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1 "
                        "AND instr(lower(source_quote), lower(?)) > 0 ORDER BY req_id LIMIT 1",
                        (scope.project_id, scope.lot_id, str(change['original_quote'])[:30])).fetchone()
                    req_id = str(found["req_id"]) if found is not None else ""
                if ctype in {"add", "modify", "revoke"} and req_id and req_id not in affected_reqs:
                    affected_reqs.append(req_id)
                if req_id:
                    for drow in conn.execute(
                        "SELECT c.row_id,c.human_locked,d.requirement_revision,d.response_text "
                        "FROM deviation_current c JOIN deviation_rows_v11 d ON d.project_id=c.project_id "
                        "AND d.lot_id=c.lot_id AND d.row_id=c.row_id AND d.revision=c.current_revision "
                        "LEFT JOIN v11_requirements r ON r.project_id=c.project_id AND r.lot_id=c.lot_id "
                        "AND r.req_id=d.req_id AND r.is_current=1 "
                        "WHERE c.project_id=? AND c.lot_id=? AND c.is_deleted=0 "
                        "AND (d.req_id=? OR r.req_id=?)",
                        (scope.project_id, scope.lot_id, req_id, req_id)).fetchall():
                        row_id = str(drow["row_id"])
                        if row_id not in affected_rows:
                            affected_rows.append(row_id)
                        if bool(_row_get(drow, "human_locked", 0)):
                            locked_conflicts.append({
                                "type": "deviation_row", "row_id": row_id, "req_id": req_id,
                                "reason": "human_locked",
                                "old_requirement": str(change.get("original_quote") or ""),
                                "new_requirement": quote,
                            })
                # Editor modules linked to this requirement (metadata or block links or old quote).
                for mod in conn.execute(
                    "SELECT m.module_id,m.human_locked,r.outline_meta_json FROM document_modules m "
                    "JOIN document_module_revisions r ON r.project_id=m.project_id AND r.lot_id=m.lot_id "
                    "AND r.module_id=m.module_id AND r.revision=m.current_revision "
                    "WHERE m.project_id=? AND m.lot_id=? AND m.outline_removed_at IS NULL",
                    (scope.project_id, scope.lot_id)).fetchall():
                    mid = str(mod["module_id"])
                    meta_text = str(mod["outline_meta_json"] or "")
                    editor_row = conn.execute(
                        "SELECT blocks_json,human_locked_blocks_json FROM editor_documents "
                        "WHERE project_id=? AND lot_id=? AND target_kind='module' AND target_id=? "
                        "ORDER BY revision DESC LIMIT 1",
                        (scope.project_id, scope.lot_id, mid)).fetchone()
                    blocks_text = str(editor_row["blocks_json"] or "") if editor_row is not None else ""
                    old_quote = str(change.get("original_quote") or "")
                    linked = bool(req_id and (req_id in meta_text or req_id in blocks_text))
                    if old_quote and old_quote[:30] in blocks_text:
                        linked = True
                    if not linked:
                        continue
                    if mid not in affected_modules:
                        affected_modules.append(mid)
                    locked_blocks = json_load(editor_row["human_locked_blocks_json"], []) if editor_row is not None and "human_locked_blocks_json" in list(editor_row.keys()) else []
                    if bool(_row_get(mod, "human_locked", 0)) or locked_blocks:
                        locked_conflicts.append({
                            "type": "editor_module", "module_id": mid, "req_id": req_id,
                            "locked_blocks": locked_blocks, "reason": "human_locked_block",
                            "old_requirement": old_quote, "new_requirement": quote,
                        })
                resolved_changes.append({
                    "change_id": str(change["change_id"]), "change_type": ctype,
                    "req_id": req_id, "target_section_path": str(change.get("target_section_path") or ""),
                    "original_quote": str(change.get("original_quote") or ""),
                    "addendum_quote": quote, "impact_summary": str(change.get("impact_summary") or ""),
                    "state": str(change.get("state") or "candidate"),
                })
            state = self.repo.state(conn, scope)
            impact_id = new_id("IMP")
            now = iso()
            summary = {
                "addendum_id": resolved, "change_count": len(resolved_changes),
                "added": sum(1 for item in resolved_changes if item["change_type"] == "add"),
                "modified": sum(1 for item in resolved_changes if item["change_type"] == "modify"),
                "withdrawn": sum(1 for item in resolved_changes if item["change_type"] == "revoke"),
                "locked_conflict_count": len(locked_conflicts),
            }
            conn.execute(
                "INSERT INTO tender_addendum_impacts(project_id,lot_id,impact_id,addendum_doc_id,"
                "baseline_revision,affected_req_ids_json,affected_deviation_row_ids_json,"
                "affected_module_ids_json,locked_conflicts_json,diff_summary_json,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (scope.project_id, scope.lot_id, impact_id,
                 str(source_ref.get("source_doc_id") or resolved), int(state["baseline_revision"]),
                 json_dump(affected_reqs), json_dump(affected_rows), json_dump(affected_modules),
                 json_dump(locked_conflicts), json_dump({**summary, "changes": resolved_changes}), now),
            )
            return {
                "impact_id": impact_id, "addendum_id": resolved,
                "addendum_doc_id": str(source_ref.get("source_doc_id") or resolved),
                "baseline_revision": int(state["baseline_revision"]),
                "affected_req_ids": affected_reqs,
                "affected_deviation_row_ids": affected_rows,
                "affected_module_ids": affected_modules,
                "locked_conflicts": locked_conflicts,
                "diff_summary": summary, "changes": resolved_changes,
            }
    def apply_addendum_impact(self, scope: Scope, actor: ActorContext, *,
                              impact_id: str | None = None, addendum_id: str | None = None,
                              force_unlock_ids: list[str] | None = None,
                              operation_key: str | None = None) -> dict[str, Any]:
        force_ids = {str(item) for item in (force_unlock_ids or []) if str(item).strip()}
        op_key = operation_key or new_id("OP")
        # Resolve or compute impact outside the write transaction when needed.
        impact: dict[str, Any] | None = None
        if impact_id:
            with self.repo.open(scope, actor) as (_paths, conn, _repo):
                row = conn.execute(
                    "SELECT * FROM tender_addendum_impacts WHERE project_id=? AND lot_id=? AND impact_id=?",
                    (scope.project_id, scope.lot_id, impact_id)).fetchone()
                if row is None:
                    raise NotFoundError("补遗影响清单不存在", field="impact_id")
                impact = {
                    "impact_id": str(row["impact_id"]), "addendum_id": "",
                    "addendum_doc_id": str(row["addendum_doc_id"]),
                    "baseline_revision": int(row["baseline_revision"]),
                    "affected_req_ids": json_load(row["affected_req_ids_json"], []) or [],
                    "affected_deviation_row_ids": json_load(row["affected_deviation_row_ids_json"], []) or [],
                    "affected_module_ids": json_load(row["affected_module_ids_json"], []) or [],
                    "locked_conflicts": json_load(row["locked_conflicts_json"], []) or [],
                    "diff_summary": json_load(row["diff_summary_json"], {}) or {},
                    "changes": (json_load(row["diff_summary_json"], {}) or {}).get("changes") or [],
                }
        if impact is None:
            impact = self.compute_addendum_impact(scope, actor, addendum_id)
        resolved_addendum = str(impact.get("addendum_id") or addendum_id or "")
        if not resolved_addendum and impact.get("addendum_doc_id"):
            with self.repo.open(scope, actor) as (_paths, conn, _repo):
                found = conn.execute(
                    "SELECT addendum_id FROM addendum_changes WHERE project_id=? AND lot_id=? AND source_doc_id=? "
                    "UNION SELECT addendum_id FROM tender_addenda_v12 WHERE project_id=? AND lot_id=? "
                    "AND json_extract(source_ref_json,'$.source_doc_id')=? LIMIT 1",
                    (scope.project_id, scope.lot_id, impact["addendum_doc_id"],
                     scope.project_id, scope.lot_id, impact["addendum_doc_id"])).fetchone()
                resolved_addendum = str(found["addendum_id"]) if found is not None else impact["addendum_doc_id"]
        changes = list(impact.get("changes") or [])
        result: dict[str, Any] = {
            "impact_id": impact["impact_id"], "addendum_id": resolved_addendum,
            "applied_req_ids": [], "updated_row_ids": [], "updated_modules": [],
            "locked_conflicts": list(impact.get("locked_conflicts") or []),
            "deleted_requirement_ids": [], "baseline_revision": 0,
        }
        import copy
        from core.services.workbench.artifacts import build_docx
        from core.services.workbench.repository import new_id as _new_id
        with self.repo.transaction(scope, actor) as (paths, conn, _repo):
            previous = self.repo.idempotent(conn, scope, actor, "tender.addendum.impact", op_key,
                                            {"impact_id": impact["impact_id"], "force": sorted(force_ids)})
            if previous:
                return previous
            state = self.repo.state(conn, scope)
            baseline = int(state["baseline_revision"])
            # Resolve target req ids and update only affected requirements.
            req_updates: list[dict[str, Any]] = []
            for change in changes:
                ctype = str(change.get("change_type") or "clarify")
                if ctype not in {"add", "modify", "revoke", "clarify"}:
                    continue
                req_id = str(change.get("req_id") or "")
                old_quote = str(change.get("original_quote") or "")
                new_quote = str(change.get("addendum_quote") or "")
                if "修订为" in new_quote:
                    new_quote = new_quote.split("修订为", 1)[1].strip(" 『』")
                if ctype in {"modify", "revoke"} and not req_id and old_quote:
                    found = conn.execute(
                        "SELECT req_id FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1 "
                        "AND instr(lower(source_quote), lower(?)) > 0 ORDER BY req_id LIMIT 1",
                        (scope.project_id, scope.lot_id, old_quote[:30])).fetchone()
                    req_id = str(found["req_id"]) if found is not None else ""
                if ctype == "add":
                    if not req_id:
                        max_num = conn.execute(
                            "SELECT COALESCE(MAX(CAST(SUBSTR(req_id,5) AS INTEGER)),0) FROM v11_requirements "
                            "WHERE project_id=? AND lot_id=?", (scope.project_id, scope.lot_id)).fetchone()[0]
                        req_id = f"REQ-{int(max_num) + 1:03d}"
                    if not new_quote:
                        continue
                    title = re.sub(r"^(?:★|▲|#)?\s*[A-Za-z]{2,12}[-_]\d{2,5}\s*", "", new_quote)[:28] or req_id
                    level = _marker_level(new_quote) or "normal"
                    domain = "commercial" if any(tok in new_quote for tok in _COMMERCIAL_HINTS) else "technical"
                    body = {"section_path": change.get("target_section_path") or "",
                            "requirement_text": new_quote[:500], "owner": "bidder"}
                    conn.execute(
                        """INSERT INTO v11_requirements(
                               project_id,lot_id,req_id,revision,requirement_level,original_marker,
                               clause_label,title,source_doc_id,source_version,source_sha256,source_quote,
                               score_points,level_needs_review,change_kind,is_current,body_json,operator,created_at,
                               chapter_path,requirement_domain,product_group,material_kind)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (scope.project_id, scope.lot_id, req_id, 1, level,
                         next((mark for mark in ("★", "▲", "#") if mark in new_quote), None),
                         str(change.get("target_section_path") or "")[:64], title,
                         str(impact.get("addendum_doc_id") or resolved_addendum), 1,
                         str((impact.get("diff_summary") or {}).get("source_sha256") or "0" * 64),
                         new_quote[:500], None, 0, "added", 1, json_dump(body), actor.operator, iso(),
                         str(change.get("target_section_path") or "")[:200], domain, title, None),
                    )
                    result["applied_req_ids"].append(req_id)
                    req_updates.append({"req_id": req_id, "change_type": "add", "old_quote": old_quote,
                                        "new_quote": new_quote, "title": title, "domain": domain})
                    continue
                if not req_id:
                    continue
                current = conn.execute(
                    "SELECT * FROM v11_requirements WHERE project_id=? AND lot_id=? AND req_id=? "
                    "AND is_current=1 LIMIT 1",
                    (scope.project_id, scope.lot_id, req_id)).fetchone()
                if current is None:
                    continue
                if ctype == "revoke":
                    conn.execute(
                        "UPDATE v11_requirements SET is_current=0 WHERE project_id=? AND lot_id=? "
                        "AND req_id=? AND revision=?",
                        (scope.project_id, scope.lot_id, req_id, int(current["revision"])))
                    result["deleted_requirement_ids"].append(req_id)
                    req_updates.append({"req_id": req_id, "change_type": "revoke",
                                        "old_quote": old_quote or str(current["source_quote"] or ""),
                                        "new_quote": new_quote})
                    continue
                if ctype != "modify" or not new_quote:
                    continue
                new_revision = int(current["revision"]) + 1
                conn.execute(
                    "UPDATE v11_requirements SET is_current=0 WHERE project_id=? AND lot_id=? "
                    "AND req_id=? AND revision=?",
                    (scope.project_id, scope.lot_id, req_id, int(current["revision"])))
                body = json_load(current["body_json"], {}) or {}
                body["requirement_text"] = new_quote[:500]
                conn.execute(
                    """INSERT INTO v11_requirements(
                           project_id,lot_id,req_id,revision,requirement_level,original_marker,
                           clause_label,title,source_doc_id,source_version,source_sha256,source_quote,
                           score_points,level_needs_review,change_kind,is_current,body_json,operator,created_at,
                           chapter_id,chapter_path,requirement_domain,product_group,vendor_scope,material_kind,
                           source_order,domain_needs_review)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (scope.project_id, scope.lot_id, req_id, new_revision,
                     _marker_level(new_quote) or str(current["requirement_level"] or "normal"),
                     next((mark for mark in ("★", "▲", "#") if mark in new_quote), current["original_marker"]),
                     str(change.get("target_section_path") or current["clause_label"] or "")[:64],
                     str(current["title"] or "")[:28],
                     str(impact.get("addendum_doc_id") or current["source_doc_id"] or resolved_addendum),
                     1, str(current["source_sha256"] or "0" * 64), new_quote[:500],
                     current["score_points"], int(current["level_needs_review"] or 0), "modified", 1,
                     json_dump(body), actor.operator, iso(),
                     current["chapter_id"], current["chapter_path"], current["requirement_domain"],
                     current["product_group"], current["vendor_scope"], current["material_kind"],
                     current["source_order"], 0),
                )
                result["applied_req_ids"].append(req_id)
                req_updates.append({"req_id": req_id, "change_type": "modify", "old_quote": old_quote,
                                    "new_quote": new_quote, "requirement_revision": new_revision,
                                    "title": str(current["title"] or "")})
            # Local deviation row update: only affected requirements; locked rows skipped.
            for update in req_updates:
                req_id = update["req_id"]
                ctype = update["change_type"]
                rows = conn.execute(
                    "SELECT c.row_id,c.current_revision,c.human_locked,d.req_id,d.requirement_revision,"
                    "d.response_text,d.verdict,d.body_json,d.evidence_ids_json,d.vendor_anchors_json,"
                    "d.needs_sync,d.revision AS row_revision FROM deviation_current c "
                    "JOIN deviation_rows_v11 d ON d.project_id=c.project_id AND d.lot_id=c.lot_id "
                    "AND d.row_id=c.row_id AND d.revision=c.current_revision "
                    "WHERE c.project_id=? AND c.lot_id=? AND c.is_deleted=0 AND d.req_id=?",
                    (scope.project_id, scope.lot_id, req_id)).fetchall()
                if not rows and ctype == "add":
                    req_rev = conn.execute(
                        "SELECT revision FROM v11_requirements WHERE project_id=? AND lot_id=? AND req_id=? "
                        "AND is_current=1", (scope.project_id, scope.lot_id, req_id)).fetchone()
                    if req_rev is not None:
                        row_id = _new_id("ROW")
                        new_body = {
                            "section_path": "", "requirement_text": update["new_quote"][:500],
                            "concise_item_name": update["title"], "deviation_flag": None,
                            "deviation_note": "", "readiness_color": "red_pending",
                            "red_reason": "条款新增，待同步应答", "owner": "bidder",
                            "importance_level": "normal", "domain": update.get("domain") or "technical",
                            "product_group": update["title"], "display_order": 999999,
                        }
                        self.core.workbench.deviations._write_row(
                            conn, scope, actor, row_id, req_id, int(req_rev["revision"]),
                            new_body, response_text="", verdict="unfilled", needs_sync=True)
                        result["updated_row_ids"].append(row_id)
                    continue
                for row in rows:
                    row_id = str(row["row_id"])
                    if bool(_row_get(row, "human_locked", 0)) and row_id not in force_ids:
                        result["locked_conflicts"].append({
                            "type": "deviation_row", "row_id": row_id, "req_id": req_id,
                            "reason": "human_locked",
                            "old_requirement": update.get("old_quote") or "",
                            "new_requirement": update.get("new_quote") or "",
                        })
                        continue
                    if bool(_row_get(row, "human_locked", 0)) and row_id in force_ids:
                        from core.services.workbench.repository import digest as _digest
                        self.repo.audit_append(
                            conn, scope, actor,
                            challenge_id=f"FORCE-ROW-{row_id}-{op_key}"[:120],
                            action="replace_existing_version",
                            target_type="deviation_row_human_lock", target_id=row_id,
                            target_revision=int(row["current_revision"] or 1),
                            risk_summary="补遗应用显式强制解锁偏离行手改锁",
                            statement_text="本人确认使用 --force-unlock-ids 解锁并覆写已锁偏离行",
                            request_digest=_digest({"op": op_key, "impact": impact["impact_id"],
                                                    "row_id": row_id}),
                            note="force-unlock-ids",
                        )
                        conn.execute(
                            "UPDATE deviation_current SET human_locked=0,human_locked_at=NULL,human_locked_by=? "
                            "WHERE project_id=? AND lot_id=? AND row_id=?",
                            (actor.operator, scope.project_id, scope.lot_id, row_id))
                    if ctype == "revoke":
                        new_body = json_load(row["body_json"], {}) or {}
                        new_body.update({"deviation_note": "补遗条款已撤销", "needs_sync": True})
                        self.core.workbench.deviations._write_row(
                            conn, scope, actor, row_id, req_id, int(row["requirement_revision"] or 1),
                            new_body, response_text=str(row["response_text"] or ""),
                            verdict=str(row["verdict"] or "needs_review"),
                            evidence_ids=json_load(row["evidence_ids_json"], []) or [],
                            vendor_anchors=json_load(row["vendor_anchors_json"], []) or [],
                            needs_sync=True)
                        result["updated_row_ids"].append(row_id)
                    else:
                        req_rev = conn.execute(
                            "SELECT revision FROM v11_requirements WHERE project_id=? AND lot_id=? AND req_id=? "
                            "AND is_current=1", (scope.project_id, scope.lot_id, req_id)).fetchone()
                        if req_rev is None:
                            continue
                        new_body = json_load(row["body_json"], {}) or {}
                        new_body["requirement_text"] = update["new_quote"][:500]
                        self.core.workbench.deviations._write_row(
                            conn, scope, actor, row_id, req_id, int(req_rev["revision"]),
                            new_body, response_text=str(row["response_text"] or ""),
                            verdict=str(row["verdict"] or "needs_review"),
                            evidence_ids=json_load(row["evidence_ids_json"], []) or [],
                            vendor_anchors=json_load(row["vendor_anchors_json"], []) or [],
                            needs_sync=True)
                        result["updated_row_ids"].append(row_id)
            # Local editor block redraw: only affected modules and unlocked blocks.
            quote_updates = [item for item in req_updates if item.get("old_quote")]
            for mid in list(impact.get("affected_module_ids") or []):
                mod = conn.execute(
                    "SELECT m.human_locked,m.current_revision,r.title FROM document_modules m JOIN document_module_revisions r "
                    "ON r.project_id=m.project_id AND r.lot_id=m.lot_id AND r.module_id=m.module_id "
                    "AND r.revision=m.current_revision WHERE m.project_id=? AND m.lot_id=? AND m.module_id=?",
                    (scope.project_id, scope.lot_id, mid)).fetchone()
                if mod is None:
                    continue
                if bool(_row_get(mod, "human_locked", 0)) and mid in force_ids:
                    from core.services.workbench.repository import digest as _digest
                    self.repo.audit_append(
                        conn, scope, actor,
                        challenge_id=f"FORCE-MOD-{mid}-{op_key}"[:120],
                        action="replace_existing_version",
                        target_type="document_module_human_lock", target_id=mid,
                        target_revision=max(1, int(mod["current_revision"] or 1)),
                        risk_summary="补遗应用显式强制解锁整章手改锁",
                        statement_text="本人确认使用 --force-unlock-ids 解锁并覆写已锁整章",
                        request_digest=_digest({"op": op_key, "impact": impact["impact_id"],
                                                "module_id": mid}),
                        note="force-unlock-ids",
                    )
                    conn.execute(
                        "UPDATE document_modules SET human_locked=0,human_locked_at=NULL,human_locked_by=? "
                        "WHERE project_id=? AND lot_id=? AND module_id=?",
                        (actor.operator, scope.project_id, scope.lot_id, mid))
                latest = conn.execute(
                    "SELECT * FROM editor_documents WHERE project_id=? AND lot_id=? AND target_kind='module' "
                    "AND target_id=? ORDER BY revision DESC LIMIT 1",
                    (scope.project_id, scope.lot_id, mid)).fetchone()
                if latest is None:
                    continue
                blocks = copy.deepcopy(json_load(latest["blocks_json"], []) or [])
                inline = copy.deepcopy(json_load(latest["inline_placeholders_json"], []) or [])
                locked_blocks = list(json_load(latest["human_locked_blocks_json"], []) or [])
                changed = False
                for update in quote_updates:
                    old_quote = str(update.get("old_quote") or "")
                    new_quote = str(update.get("new_quote") or "")
                    if not old_quote or not new_quote:
                        continue
                    for block in blocks:
                        if not isinstance(block, dict):
                            continue
                        text = str(block.get("text") or "")
                        if old_quote[:30] not in text and old_quote not in text:
                            continue
                        block_id = str(block.get("block_id") or "")
                        if (mid in force_ids or block_id in force_ids) and block_id in locked_blocks:
                            from core.services.workbench.repository import digest as _digest
                            self.repo.audit_append(
                                conn, scope, actor,
                                challenge_id=f"FORCE-BLK-{block_id}-{op_key}"[:120],
                                action="replace_existing_version",
                                target_type="editor_block_human_lock", target_id=block_id,
                                target_revision=int(latest["revision"]),
                                risk_summary="补遗应用显式强制解锁正文块手改锁",
                                statement_text="本人确认使用 --force-unlock-ids 解锁并覆写已锁正文块",
                                request_digest=_digest({"op": op_key, "impact": impact["impact_id"],
                                                        "module_id": mid, "block_id": block_id}),
                                note="force-unlock-ids",
                            )
                            locked_blocks = [item for item in locked_blocks if str(item) != block_id]
                        if bool(_row_get(mod, "human_locked", 0)) and mid not in force_ids:
                            result["locked_conflicts"].append({
                                "type": "editor_module", "module_id": mid, "block_id": block_id,
                                "req_id": update["req_id"], "reason": "human_locked_block",
                                "old_requirement": old_quote, "new_requirement": new_quote})
                            continue
                        if block_id in {str(item) for item in locked_blocks}:
                            result["locked_conflicts"].append({
                                "type": "editor_block", "module_id": mid, "block_id": block_id,
                                "req_id": update["req_id"], "reason": "human_locked_block",
                                "old_requirement": old_quote, "new_requirement": new_quote})
                            continue
                        block["text"] = text.replace(old_quote, new_quote)
                        changed = True
                if not changed:
                    continue
                title = str(mod["title"] or "章节")
                artifact_data = build_docx(title, blocks, kind="module", inline_placeholders=inline,
                                           image_loader=lambda aid: self.core.artifacts.read_artifact(
                                               scope, aid, actor))
                artifact = self.core.workbench.artifacts.persist(
                    scope, actor, paths, conn, artifact_data, name="document.docx")
                new_rev = int(latest["revision"]) + 1
                conn.execute(
                    "INSERT INTO editor_documents(project_id,lot_id,target_kind,target_id,revision,"
                    "artifact_id,blocks_json,body_links_json,composition_json,risk_json,"
                    "inline_placeholders_json,human_locked_blocks_json,operator,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (scope.project_id, scope.lot_id, "module", mid, new_rev, artifact["artifact_id"],
                     json_dump(blocks), latest["body_links_json"], latest["composition_json"],
                     latest["risk_json"], json_dump(inline), json_dump(locked_blocks),
                     actor.operator, iso()))
                conn.execute(
                    "UPDATE document_modules SET current_revision=current_revision+1,state='ready' "
                    "WHERE project_id=? AND lot_id=? AND module_id=?",
                    (scope.project_id, scope.lot_id, mid))
                prev_mod = conn.execute(
                    "SELECT * FROM document_module_revisions WHERE project_id=? AND lot_id=? AND module_id=? "
                    "ORDER BY revision DESC LIMIT 1", (scope.project_id, scope.lot_id, mid)).fetchone()
                mod_row = conn.execute(
                    "SELECT current_revision FROM document_modules WHERE project_id=? AND lot_id=? AND module_id=?",
                    (scope.project_id, scope.lot_id, mid)).fetchone()
                if mod_row is not None:
                    conn.execute(
                        "INSERT INTO document_module_revisions(project_id,lot_id,module_id,revision,title,state,"
                        "artifact_id,source_refs_json,blocks_index_json,outline_meta_json,"
                        "editor_document_revision,operator,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (scope.project_id, scope.lot_id, mid, int(mod_row["current_revision"]), title, "ready",
                         artifact["artifact_id"],
                         prev_mod["source_refs_json"] if prev_mod is not None else "[]",
                         json_dump(blocks),
                         prev_mod["outline_meta_json"] if prev_mod is not None else None,
                         new_rev, actor.operator, iso()))
                result["updated_modules"].append(mid)
            if result["updated_modules"]:
                self.repo.bump(conn, scope, "document_revision")
            if result["applied_req_ids"] or result["updated_row_ids"]:
                result["baseline_revision"] = self.repo.bump(conn, scope, "baseline_revision")
            else:
                result["baseline_revision"] = baseline
            conn.execute(
                "UPDATE tender_addendum_impacts SET applied_at=?,applied_by=? "
                "WHERE project_id=? AND lot_id=? AND impact_id=?",
                (iso(), actor.operator, scope.project_id, scope.lot_id, impact["impact_id"]))
            # Mark selected addendum changes effective where applicable.
            for item in changes:
                if not item.get("change_id"):
                    continue
                try:
                    conn.execute(
                        "UPDATE addendum_changes SET state='effective',approver=? WHERE project_id=? AND lot_id=? "
                        "AND addendum_id=? AND change_id=?",
                        (actor.approver or actor.operator, scope.project_id, scope.lot_id,
                         resolved_addendum, item["change_id"]))
                except Exception:
                    pass
            # Deduplicate locked conflicts while preserving order.
            seen_conflict: set[str] = set()
            unique_conflicts = []
            for conflict in result["locked_conflicts"]:
                key = json_dump(conflict)
                if key in seen_conflict:
                    continue
                seen_conflict.add(key)
                unique_conflicts.append(conflict)
            result["locked_conflicts"] = unique_conflicts
            self.repo.remember(conn, scope, actor, "tender.addendum.impact", op_key,
                               {"impact_id": impact["impact_id"], "force": sorted(force_ids)}, result)
            return result
    def addendum_apply(self, scope: Scope, actor: ActorContext, addendum_id: str, body) -> dict[str, Any]:
        with self.repo.open(scope, actor) as (_, conn, _repo):
            state = self.repo.state(conn, scope)
            if body.expected_baseline_revision != int(state["baseline_revision"]):
                raise StaleRevisionError("招标基线已更新，请刷新后再核定补遗",
                                         details={"current_revision": int(state["baseline_revision"])})
            changes = conn.execute(
                "SELECT * FROM addendum_changes WHERE project_id=? AND lot_id=? AND addendum_id=?",
                (scope.project_id, scope.lot_id, addendum_id),
            ).fetchall()
            v12_current = conn.execute(
                "SELECT revision FROM tender_addenda_v12 WHERE project_id=? AND lot_id=? "
                "AND addendum_id=? ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, addendum_id),
            ).fetchone()
            if not changes and v12_current is None:
                raise NotFoundError("补遗不存在", field="addendum_id")
            if v12_current is not None and int(v12_current["revision"]) != body.expected_revision:
                raise StaleRevisionError("补遗候选已更新，请刷新后重试",
                                         details={"current_revision": int(v12_current["revision"])})
            target_ids = [target.change_id for target in body.targets]
            if len(target_ids) != len(set(target_ids)):
                raise InvalidInputError("补遗变更项不能重复", field="targets")
            selected = set(target_ids)
            detail_ids = {row["change_id"] for row in conn.execute(
                "SELECT change_id FROM tender_addendum_change_details WHERE project_id=? AND lot_id=? "
                "AND addendum_id=?",
                (scope.project_id, scope.lot_id, addendum_id),
            )}
            if selected - ({row["change_id"] for row in changes} | detail_ids):
                raise InvalidInputError("补遗变更项不匹配", field="targets")
            v12_timeline = conn.execute(
                "SELECT timeline_json FROM tender_addenda_v12 WHERE project_id=? AND lot_id=? "
                "AND addendum_id=? ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, addendum_id),
            ).fetchone()
            candidate = (self.clean_timeline(json_load(v12_timeline["timeline_json"], {}))
                         if v12_timeline is not None else {})
            source_timeline = self._timeline_source_row(conn, scope, int(state["baseline_revision"]))
            manual = json_load(source_timeline["manual_json"], {}) if source_timeline is not None else {}
            for field in body.timeline_fields:
                if field in candidate and candidate[field] is not None:
                    manual[field] = candidate[field]
            extra_conflicts = candidate.get("conflicts") if isinstance(candidate, dict) else []
            if not isinstance(extra_conflicts, list):
                extra_conflicts = []
            detail_ids = {row["change_id"] for row in conn.execute(
                "SELECT change_id FROM tender_addendum_change_details WHERE project_id=? AND lot_id=? "
                "AND addendum_id=?",
                (scope.project_id, scope.lot_id, addendum_id),
            )}
            selected_details = set(selected) & detail_ids
            if not selected_details and selected & {row["change_id"] for row in changes}:
                for index, row in enumerate(changes, start=1):
                    if row["change_id"] in selected:
                        selected_details.add(f"AIC-{index:03d}")
            all_details_effective = bool(detail_ids) and detail_ids <= selected_details
            conn.execute(
                "UPDATE tender_addenda_v12 SET state=? WHERE project_id=? AND lot_id=? "
                "AND addendum_id=? AND state='candidate'",
                ("effective" if all_details_effective else "candidate",
                 scope.project_id, scope.lot_id, addendum_id),
            )
            for detail_id in detail_ids:
                conn.execute(
                    "UPDATE tender_addendum_change_details SET state=? WHERE project_id=? AND lot_id=? "
                    "AND addendum_id=? AND change_id=?",
                    ("effective" if detail_id in selected_details else "candidate",
                     scope.project_id, scope.lot_id, addendum_id, detail_id),
                )
            addendum_source = conn.execute(
                "SELECT source_ref_json FROM tender_addenda_v12 WHERE project_id=? AND lot_id=? "
                "AND addendum_id=? ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, addendum_id),
            ).fetchone()
            source_ref_data = json_load(addendum_source["source_ref_json"], {}) if addendum_source else {}
            addendum_doc = str(source_ref_data.get("source_doc_id") or "")
            addendum_version = int(source_ref_data.get("version") or 1)
            addendum_sha = str(source_ref_data.get("sha256") or "0" * 64)
            anchor_cache: dict[str, Any] = {}
            for detail in conn.execute(
                "SELECT * FROM tender_addendum_change_details WHERE project_id=? AND lot_id=? "
                "AND addendum_id=? AND state='effective'",
                (scope.project_id, scope.lot_id, addendum_id),
            ).fetchall():
                dtype = str(detail["change_type"] or "")
                if dtype not in {"add", "modify", "revoke"}:
                    continue
                details_json = json_load(detail["details_json"], {}) or {}
                if details_json.get("target_kind") == "timeline":
                    continue
                target_req = _valid_workbench_id(
                    details_json.get("target_req_id") or details_json.get("req_id")
                    or details_json.get("matched_requirement_id"))
                if not target_req:
                    code_match = _CLAUSE_CODE_RE.search(
                        str(detail["target_section_path"] or "") + " " + str(detail["addendum_quote"] or ""))
                    if code_match:
                        found = conn.execute(
                            "SELECT req_id FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1 "
                            "AND instr(lower(source_quote), lower(?)) > 0 ORDER BY req_id LIMIT 1",
                            (scope.project_id, scope.lot_id, code_match.group(1)),
                        ).fetchone()
                        target_req = found["req_id"] if found else None
                if dtype == "add":
                    valid_target = (
                        target_req is not None and _REQ_ID_RE.fullmatch(target_req) is not None
                        and conn.execute(
                            "SELECT 1 FROM v11_requirements WHERE project_id=? AND lot_id=? "
                            "AND req_id=? LIMIT 1",
                            (scope.project_id, scope.lot_id, target_req),
                        ).fetchone() is None
                    )
                    row_number = conn.execute(
                        "SELECT COALESCE(MAX(CAST(SUBSTR(req_id,5) AS INTEGER)),0) FROM v11_requirements "
                        "WHERE project_id=? AND lot_id=?", (scope.project_id, scope.lot_id),
                    ).fetchone()[0]
                    new_req_id = target_req if valid_target else f"REQ-{int(row_number) + 1:03d}"
                else:
                    if not target_req:
                        continue
                    current = conn.execute(
                        "SELECT * FROM v11_requirements WHERE project_id=? AND lot_id=? AND req_id=? "
                        "AND is_current=1 LIMIT 1",
                        (scope.project_id, scope.lot_id, target_req),
                    ).fetchone()
                    if current is None:
                        continue
                    conn.execute(
                        "UPDATE v11_requirements SET is_current=0 WHERE project_id=? AND lot_id=? "
                        "AND req_id=? AND revision=?",
                        (scope.project_id, scope.lot_id, target_req, int(current["revision"])),
                    )
                    if dtype == "revoke":
                        continue
                    new_req_id = target_req
                    row_number = int(current["revision"])
                    old_body = json_load(current["body_json"], {}) or {}
                    quote = str(detail["addendum_quote"] or "")
                    if "修订为" in quote:
                        quote = quote.split("修订为", 1)[1].strip(" 『』")
                    locator = self._addendum_anchor(conn, scope, actor, addendum_doc, quote, anchor_cache)
                    page_no = locator.get("page") if isinstance(locator, dict) else None
                    rects = self._scaled_anchor_rects([], quote, page_no, locator) if page_no else []
                    old_body["requirement_text"] = quote[:500]
                    old_body["anchors"] = ([{"preview_id": locator.get("preview_id"), "page": page_no,
                                             "method": "l1_text", "rects": rects,
                                             "source_quote": quote[:500]}]
                                           if page_no else [])
                    old_body["anchor_locator"] = locator
                    new_level = _marker_level(quote) or str(current["requirement_level"] or "normal")
                    conn.execute(
                        """INSERT INTO v11_requirements(
                               project_id,lot_id,req_id,revision,requirement_level,original_marker,
                               clause_label,title,source_doc_id,source_version,source_sha256,source_quote,
                               score_points,level_needs_review,change_kind,is_current,body_json,operator,created_at,
                               chapter_id,chapter_path,requirement_domain,domain_needs_review)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (scope.project_id, scope.lot_id, target_req, row_number + 1, new_level,
                         next((mark for mark in ("★", "▲") if mark in quote), None),
                         str(detail["target_section_path"] or current["clause_label"] or "")[:64],
                         str(current["title"] or "")[:28], addendum_doc, addendum_version, addendum_sha,
                         quote[:500], current["score_points"], int(current["level_needs_review"] or 0),
                         "modified", 1, json_dump(old_body), actor.operator, iso(),
                         current["chapter_id"], current["chapter_path"], current["requirement_domain"], 0),
                    )
                    conn.execute(
                        """INSERT INTO tender_requirement_locators(
                               project_id,lot_id,req_id,revision,locator_json) VALUES(?,?,?,?,?)
                           ON CONFLICT(project_id,lot_id,req_id,revision) DO UPDATE SET
                               locator_json=excluded.locator_json""",
                        (scope.project_id, scope.lot_id, target_req, row_number + 1, json_dump(locator)),
                    )
                    continue
                quote = str(detail["addendum_quote"] or "")
                locator = self._addendum_anchor(conn, scope, actor, addendum_doc, quote, anchor_cache)
                page_no = locator.get("page") if isinstance(locator, dict) else None
                rects = self._scaled_anchor_rects([], quote, page_no, locator) if page_no else []
                level = _marker_level(quote) or "normal"
                title = re.sub(r"^(?:★|▲)?\s*[A-Za-z]{2,12}[-_]\d{2,5}\s*", "", quote)[:28]
                new_body = {"anchors": ([{"preview_id": locator.get("preview_id"), "page": page_no,
                                           "method": "l1_text", "rects": rects,
                                           "source_quote": quote[:500]}] if page_no else []),
                            "party_role_verbatim": "bidder", "softener_terms": [],
                            "responsible_party": "投标人", "section_path": detail["target_section_path"],
                            "owner": "vendor" if _hidden_commercial(quote) else "bidder",
                            "delivery_stage": None, "requires_vendor_seal": None,
                            "hidden_commercial_item": _hidden_commercial(quote),
                            "anchor_locator": locator, "evidence_spans": []}
                addendum_domain = "commercial" if any(
                    token in quote for token in _COMMERCIAL_HINTS) else "technical"
                conn.execute(
                    """INSERT INTO v11_requirements(
                           project_id,lot_id,req_id,revision,requirement_level,original_marker,
                           clause_label,title,source_doc_id,source_version,source_sha256,source_quote,
                           score_points,level_needs_review,change_kind,is_current,body_json,operator,created_at,
                           chapter_path,requirement_domain)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (scope.project_id, scope.lot_id, new_req_id, 1, level,
                     next((mark for mark in ("★", "▲") if mark in quote), None),
                     str(detail["target_section_path"] or "")[:64], title or new_req_id,
                     addendum_doc, addendum_version, addendum_sha, quote[:500], None, 0, "added", 1,
                     json_dump(new_body), actor.operator, iso(),
                     str(detail["target_section_path"] or "")[:200], addendum_domain),
                )
                conn.execute(
                    """INSERT INTO tender_requirement_locators(
                           project_id,lot_id,req_id,revision,locator_json) VALUES(?,?,?,?,?)
                       ON CONFLICT(project_id,lot_id,req_id,revision) DO UPDATE SET
                           locator_json=excluded.locator_json""",
                    (scope.project_id, scope.lot_id, new_req_id, 1, json_dump(locator)),
                )
            affected = []
            for row in changes:
                if row["change_id"] not in selected:
                    continue
                conn.execute(
                    "UPDATE addendum_changes SET state='effective',approver=? WHERE project_id=? AND lot_id=? "
                    "AND addendum_id=? AND change_id=?",
                    (actor.approver or actor.operator, scope.project_id, scope.lot_id, addendum_id, row["change_id"]),
                )
                for impact in conn.execute(
                    "SELECT * FROM workbench_impacts WHERE project_id=? AND lot_id=? AND addendum_id=?",
                    (scope.project_id, scope.lot_id, addendum_id),
                ):
                    affected.append({"module": impact["module"], "entity_id": impact["target_id"],
                                     "revision": int(impact["target_revision"]),
                                     "href": f"/projects/{scope.project_id}/lots/{scope.lot_id}/{impact['module']}",
                                     "state": impact["state"]})
            self._sync_vendor_assignments(conn, scope)
            self._sync_deviation_requirements(conn, scope, actor)
            next_baseline = self.repo.bump(conn, scope, "baseline_revision")
            _rollover_open_warnings(conn, scope, int(state["baseline_revision"]), int(next_baseline))
            self._mark_deviation_stale(conn, scope)
            self._inherit_timeline(conn, scope, actor, int(state["baseline_revision"]), next_baseline,
                                   manual=manual if body.timeline_fields else None,
                                   extra_conflicts=extra_conflicts)
            target = conn.execute(
                "SELECT 1 FROM tender_timelines WHERE project_id=? AND lot_id=? AND baseline_revision=?",
                (scope.project_id, scope.lot_id, next_baseline),
            ).fetchone()
            if target is None and (body.timeline_fields or extra_conflicts):
                conn.execute(
                    """INSERT INTO tender_timelines(project_id,lot_id,baseline_revision,manual_json,
                           source_quotes_json,conflicts_json,operator,created_at)
                       VALUES(?,?,?,?,'[]',?,?,?)""",
                    (scope.project_id, scope.lot_id, next_baseline, json_dump(manual),
                     json_dump(extra_conflicts), actor.operator, iso()),
                )
            addendum_state = conn.execute(
                "SELECT state FROM tender_addenda_v12 WHERE project_id=? AND lot_id=? AND addendum_id=? "
                "ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, addendum_id),
            ).fetchone()
            return {"baseline_revision": next_baseline, "affected": affected,
                    "state": addendum_state["state"] if addendum_state is not None else
                    ("effective" if all_details_effective else "candidate")}

