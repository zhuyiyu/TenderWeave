"""Formal export approval and working-document revision gates."""

from __future__ import annotations

from typing import Any

from core.errors import ChecksBlockedError, InvalidStateError, NotFoundError
from core.models import Scope
from core.services.document.outline_state import loads


def _export_mark_content_revision(row) -> int | None:
    if row["document_kind"] in {"source", "artifact"}:
        # These projected IDs identify immutable source units or artifact paragraphs.
        return int(row["content_revision"])
    if row["outline_revision"] is not None:
        if row["block_kind"] == "heading" or row["paragraph_id"].startswith("HEAD-"):
            return int(row["outline_revision"])
        if (row["outline_body_text"] or "").strip():
            return max(1, int(row["outline_body_revision"]))
    if row["draft_revision"] is not None:
        text = loads(row["draft_body_json"], {}).get("response_text")
        if str(text or "").strip():
            return int(row["draft_revision"])
    if row["deviation_revision"] is not None:
        return int(row["deviation_revision"])
    return None


def _internal_artifact_ids(conn, scope: Scope) -> set[str]:
    rows = conn.execute(
        """SELECT a.artifact_id,a.artifact_role,e.details_json FROM artifacts a
           LEFT JOIN audit_logs e ON e.project_id=a.project_id AND e.lot_id=a.lot_id
             AND e.target_id=a.artifact_id AND e.event_type='artifact_exported'
           WHERE a.project_id=? AND a.lot_id=?""",
        (scope.project_id, scope.lot_id),
    ).fetchall()
    return {row["artifact_id"] for row in rows if row["artifact_role"] == "source_mapping"
            or (row["details_json"] and loads(row["details_json"], {}).get("export_mode") == "review_draft")}


def _check_open_document_marks(
    conn, scope: Scope, *, export_mode: str, confirm_open_marks: bool,
    expected_marks_revision: int | None, can_read_artifacts: bool = True, can_read_internal: bool = True,
) -> dict[str, Any]:
    rows = conn.execute(
        """SELECT m.*, COALESCE(s.marks_revision, 1) AS marks_revision, b.block_kind,
                  o.revision AS outline_revision, o.body_revision AS outline_body_revision,
                  o.body_text AS outline_body_text, d.revision AS draft_revision,
                  d.body_json AS draft_body_json, v.revision AS deviation_revision
           FROM lots l
           LEFT JOIN working_document_state s ON s.project_id=l.project_id AND s.lot_id=l.lot_id
           LEFT JOIN document_marks m ON m.project_id=l.project_id AND m.lot_id=l.lot_id
                AND m.state IN ('open','resolved')
           LEFT JOIN document_block_versions b ON b.project_id=m.project_id AND b.lot_id=m.lot_id
                AND b.document_kind=m.document_kind AND b.document_id=m.document_id
                AND b.paragraph_id=m.paragraph_id AND b.content_revision=m.content_revision
           LEFT JOIN outline_cards o ON o.project_id=m.project_id AND o.lot_id=m.lot_id
                AND COALESCE(m.target_kind,b.target_kind)='outline_card'
                AND o.section_id=COALESCE(m.target_id,b.target_id) AND o.is_current=1 AND o.active=1
           LEFT JOIN ledger_items d ON d.project_id=m.project_id AND d.lot_id=m.lot_id
                AND COALESCE(m.target_kind,b.target_kind)='draft'
                AND d.item_id=COALESCE(m.target_id,b.target_id) AND d.is_current=1 AND d.item_kind='draft'
           LEFT JOIN deviation_rows v ON v.project_id=m.project_id AND v.lot_id=m.lot_id
                AND COALESCE(m.target_kind,b.target_kind)='deviation_row'
                AND v.row_id=COALESCE(m.target_id,b.target_id) AND v.is_current=1
           WHERE l.project_id=? AND l.lot_id=? ORDER BY m.created_at,m.mark_id""",
        (scope.project_id, scope.lot_id),
    ).fetchall()
    if not rows:
        raise NotFoundError("标包不存在", field="lot_id")
    marks_revision = int(rows[0]["marks_revision"])
    high_risk = []
    informational = []
    hidden_high_risk = 0
    internal_ids = _internal_artifact_ids(conn, scope) if can_read_artifacts and not can_read_internal else set()
    for row in rows:
        if row["mark_id"] is None:
            continue
        current = _export_mark_content_revision(row)
        state = row["state"]
        bound_revision = int(row["content_revision"])
        resolved_revision = row["resolved_content_revision"]
        comparison_revision = resolved_revision if state == "resolved" else bound_revision
        effective_state = state
        if current is None or current != comparison_revision:
            effective_state = "needs_recheck"
        if effective_state == "resolved":
            continue
        if row["document_kind"] == "artifact" and (not can_read_artifacts or row["document_id"] in internal_ids):
            hidden_high_risk += row["mark_type"] in {"needs_edit", "needs_evidence"}
            continue

        mark = {
            "mark_id": row["mark_id"], "mark_type": row["mark_type"],
            "document_kind": row["document_kind"], "document_id": row["document_id"],
            "paragraph_id": row["paragraph_id"], "paragraph_index": int(row["paragraph_index"]),
            "locator": loads(row["locator_json"], {}), "content_revision": bound_revision,
            "resolved_content_revision": resolved_revision, "current_content_revision": current,
            "revision": int(row["revision"]), "state": state, "effective_state": effective_state,
        }
        if export_mode == "review_draft":
            mark["note"] = row["note"]
        if row["mark_type"] in {"needs_edit", "needs_evidence"}:
            high_risk.append(mark)
        elif export_mode == "review_draft":
            informational.append(mark)

    details = {
        "marks_revision": marks_revision,
        "mark_ids": [mark["mark_id"] for mark in high_risk],
        "open_high_risk": high_risk,
        "informational_marks": informational,
    }
    if hidden_high_risk:
        details["hidden_count"] = hidden_high_risk
    if export_mode == "formal":
        if high_risk or hidden_high_risk:
            raise ChecksBlockedError(
                "存在未解决高风险段落标记，正式导出被阻断",
                code="OPEN_HIGH_RISK_MARKS", details=details,
            )
        return details
    if hidden_high_risk:
        raise ChecksBlockedError(
            "须具备待解决产物标记的读取权限才能确认导出", code="OPEN_MARKS_CONFIRMATION_REQUIRED", details=details,
        )
    if high_risk and (not confirm_open_marks or expected_marks_revision is None):
        raise ChecksBlockedError(
            "审阅稿存在高风险标记，需按当前标记版本显式确认",
            code="OPEN_MARKS_CONFIRMATION_REQUIRED", details=details,
        )
    if confirm_open_marks and expected_marks_revision is not None and expected_marks_revision != marks_revision:
        raise ChecksBlockedError(
            "标记版本已变化，需重新确认", code="STALE_REVISION",
            details={**details, "current": marks_revision},
        )
    return details


def _export_approval_snapshot(conn, scope: Scope, run, expected_stages: set[int]) -> list[tuple[str, int]]:
    if run["status"] != "completed":
        raise InvalidStateError("仅 completed 运行可导出 Word", field="run_id")
    run_params = (scope.project_id, scope.lot_id, run["run_id"])
    checkpoints = conn.execute(
        """SELECT stage,status,checkpoint_id,revision FROM checkpoints
           WHERE project_id=? AND lot_id=? AND run_id=?""",
        run_params,
    ).fetchall()
    attempt_rows = conn.execute(
        """SELECT DISTINCT stage FROM stage_attempts
           WHERE project_id=? AND lot_id=? AND run_id=?""",
        run_params,
    ).fetchall()
    run_stages = {int(row["stage"]) for row in checkpoints} | {int(row["stage"]) for row in attempt_rows}
    approvals = [row for row in checkpoints if row["status"] == "approved"]
    approved_stages = {int(row["stage"]) for row in approvals}
    if not expected_stages or not run_stages or approved_stages != run_stages:
        missing = sorted(run_stages - approved_stages) or sorted(expected_stages - approved_stages)
        raise InvalidStateError(f"检查点未全部通过，不能导出（缺少阶段 {missing}）", field="run_id")

    unresolved = []
    for stage_num in sorted(expected_stages - run_stages):
        # A prior stage may be inherited. A plan rerun can inherit another stage
        # only when the latest checkpoint for that stage is still approved.
        if run["plan_id"] is None and stage_num >= min(run_stages):
            unresolved.append(stage_num)
            continue
        prior = conn.execute(
            """SELECT status,checkpoint_id,revision FROM checkpoints
               WHERE project_id=? AND lot_id=? AND stage=? AND pack_id=? AND pack_version=?
               ORDER BY rowid DESC LIMIT 1""",
            (scope.project_id, scope.lot_id, stage_num, run["pack_id"], run["pack_version"]),
        ).fetchone()
        if prior is None or prior["status"] != "approved":
            unresolved.append(stage_num)
        else:
            approvals.append(prior)
    if unresolved:
        raise InvalidStateError(f"检查点未全部通过，不能导出（缺少阶段 {unresolved}）", field="run_id")
    return sorted((row["checkpoint_id"], int(row["revision"])) for row in approvals)


def _require_assembly_review_gate(conn, scope: Scope) -> None:
    state = conn.execute(
        "SELECT require_assembly_review FROM phase2b_lot_state WHERE project_id=? AND lot_id=?",
        (scope.project_id, scope.lot_id),
    ).fetchone()
    if state is None or int(state["require_assembly_review"]) != 1:
        return
    row = conn.execute(
        """SELECT * FROM phase2b_review_runs
           WHERE project_id=? AND lot_id=? AND review_kind='whole_bid_assembly_qa'
             AND state='completed'
           ORDER BY created_at DESC, review_run_id DESC LIMIT 1""",
        (scope.project_id, scope.lot_id),
    ).fetchone()
    if row is None:
        raise ChecksBlockedError(
            "标包已开启全本总检强制门禁，请先完成并通过全本总检",
            code="ASSEMBLY_REVIEW_REQUIRED",
            field="whole_bid_assembly_qa",
            details={"require_assembly_review": True},
        )
    report = loads(row["report_json"], {}) or {}
    for finding in report.get("findings") or []:
        if finding.get("severity") != "blocker":
            continue
        disposition = conn.execute(
            """SELECT * FROM phase2b_finding_dispositions
               WHERE project_id=? AND lot_id=? AND review_run_id=? AND finding_id=?
               ORDER BY revision DESC LIMIT 1""",
            (scope.project_id, scope.lot_id, row["review_run_id"], finding.get("finding_id")),
        ).fetchone()
        if disposition is None or disposition["state"] != "ignored_with_reason" or len(str(disposition["reason"]).strip()) < 4:
            raise ChecksBlockedError(
                "全本总检存在未处置 blocker 或缺少有效忽略理由",
                code="ASSEMBLY_REVIEW_REQUIRED",
                field="whole_bid_assembly_qa",
                details={"review_run_id": row["review_run_id"], "finding_id": finding.get("finding_id")},
            )


def _current_export_deviations(conn, scope: Scope) -> list:
    return conn.execute(
        """SELECT d.*, t.state AS template_state FROM deviation_rows d
           JOIN table_templates t ON t.project_id=d.project_id AND t.lot_id=d.lot_id
                AND t.template_id=d.template_id AND t.revision=d.template_revision
           WHERE d.project_id=? AND d.lot_id=? AND d.is_current=1
           ORDER BY d.template_id, d.template_revision, d.row_ordinal""",
        (scope.project_id, scope.lot_id),
    ).fetchall()


def _export_input_versions(items: list, cards: list, deviations: list) -> tuple:
    return (
        [(row["item_id"], row["revision"]) for row in items],
        [(row["section_id"], row["revision"]) for row in cards],
        sorted((row["row_id"], row["revision"], row["template_state"]) for row in deviations),
    )
