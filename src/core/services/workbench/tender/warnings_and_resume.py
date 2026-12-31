from __future__ import annotations

import re
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, cast
from core.errors import InvalidInputError, InvalidStateError, NotFoundError
from core.grounding.anchor_verifier import compact
from core.models import ActorContext, Scope
from core.services.workbench.common import _score, LEVELS
from core.services.workbench.repository import iso, json_dump, json_load
from .chapter_map import _chapter_units_for_extract
from .schemas import BODY_ATTEMPT_SECONDS, _AIRequirement, _TEMPLATE_HINTS, _TenderBase, _checkpoint_resume_ref, _marker_level, _pkg_attr, _tender_error, _tender_limits

def _rollover_open_warnings(conn: Any, scope: Scope, from_revision: int, to_revision: int) -> None:
    """Carry only still-open warnings into the next local baseline revision.

    The SQLite/PostgreSQL append-only triggers allow updating rows whose OLD
    state is still ``open``; resolved rows are never touched.
    """
    if int(to_revision) <= int(from_revision):
        return
    conn.execute(
        "UPDATE tender_extraction_warnings SET baseline_revision=? "
        "WHERE project_id=? AND lot_id=? AND baseline_revision=? AND state='open'",
        (int(to_revision), scope.project_id, scope.lot_id, int(from_revision)),
    )

def _warning_cycle_floor(conn: Any, scope: Scope, current: int) -> int:
    row = conn.execute(
        "SELECT result_json FROM workbench_tasks WHERE project_id=? AND lot_id=? "
        "AND kind='tender_ingest' AND subject_type='source' AND state='completed' "
        "ORDER BY created_at DESC, task_id DESC LIMIT 1",
        (scope.project_id, scope.lot_id),
    ).fetchone()
    if row is None:
        return 0
    result = json_load(row["result_json"], {}) or {}
    raw_revision = result.get("revision") if isinstance(result, dict) else None
    if isinstance(raw_revision, bool) or not isinstance(raw_revision, (int, str)):
        return 0
    try:
        revision = int(raw_revision)
    except (TypeError, ValueError):
        return 0
    return revision if 0 <= revision <= int(current) else 0

def _format_ocr_warning_message(warning: dict[str, Any]) -> str:
    """Render OCR warnings as concise natural Chinese without raw JSON."""
    code = str(warning.get("code") or "")
    if code == "SCANNED_PAGES_SKIPPED_OCR_UNAVAILABLE":
        try:
            count = int(warning.get("scanned_unit_count") or 0)
        except (TypeError, ValueError):
            count = 0
        if count > 0:
            return (f"检测到 {count} 处扫描页因未启用或未授权视觉识别已跳过，"
                    "建议在设置中心开启视觉识别后重拆或人工核对原件。")
        return ("检测到扫描页因未启用或未授权视觉识别已跳过，"
                "建议在设置中心开启视觉识别后重拆或人工核对原件。")
    if code == "TENDER_OCR_PAGES_TRUNCATED":
        total = warning.get("total_pages", warning.get("total", ""))
        ocr_pages = warning.get("ocr_pages", warning.get("pages", ""))
        return (f"扫描件共 {total} 页，已按单次上限识别前 {ocr_pages} 页，"
                "其余页面请分段核对或人工补录。")
    if code == "TENDER_OCR_PAGE_FAILED":
        page_no = warning.get("physical_page_no")
        if page_no is not None and str(page_no).strip() not in {"", "0"}:
            return f"第 {page_no} 页扫描识别未完成，请人工核对原件对应页面。"
        return "部分扫描页识别未完成，请人工核对原件。"
    fallback = str(warning.get("message") or "").strip()
    forbidden = ("{", "}", '"', "scanned_unit_count", "ocr_reason_code",
                 "physical_page_no", "total_pages", "ocr_pages")
    if fallback and not any(token in fallback for token in forbidden):
        return fallback
    return "部分扫描页未完成文字识别，请人工核对原件。"

class _TenderWarningsResumeMixin(_TenderBase):
    @staticmethod
    def _warning_cycle_floor(conn, scope: Scope, current: int) -> int:
        return _warning_cycle_floor(conn, scope, current)
    def list_warnings(
        self, scope: Scope, actor: ActorContext, *, state: str = "open",
        importance_level: str | None = None, baseline_revision: int | None = None,
    ) -> dict[str, Any]:
        with self.repo.open(scope, actor) as (_paths, conn, _repo):
            current = int(self.repo.state(conn, scope)["baseline_revision"])
            target_revision = current if baseline_revision is None else int(baseline_revision)
            clauses = ["project_id=?", "lot_id=?"]
            params: list[Any] = [scope.project_id, scope.lot_id]
            if baseline_revision is not None:
                clauses.append("baseline_revision=?")
                params.append(target_revision)
                if state != "all":
                    clauses.append("state=?")
                    params.append(state)
            else:
                floor = self._warning_cycle_floor(conn, scope, current)
                if state == "open":
                    clauses.extend(["baseline_revision=?", "state='open'"])
                    params.append(current)
                elif state in {"included", "dismissed"}:
                    clauses.extend(["baseline_revision BETWEEN ? AND ?", "state=?"])
                    params.extend([floor, current, state])
                elif state == "all":
                    clauses.append(
                        "((state='open' AND baseline_revision=?) OR "
                        "(state IN ('included','dismissed') AND baseline_revision BETWEEN ? AND ?))")
                    params.extend([current, floor, current])
                else:
                    clauses.extend(["baseline_revision=?", "state=?"])
                    params.extend([current, state])
            if importance_level:
                clauses.append("importance_level=?")
                params.append(importance_level)
            rows = conn.execute(
                "SELECT * FROM tender_extraction_warnings WHERE " + " AND ".join(clauses) +
                " ORDER BY created_at, warning_id",
                tuple(params),
            ).fetchall()
            open_rows = conn.execute(
                "SELECT importance_level FROM tender_extraction_warnings "
                "WHERE project_id=? AND lot_id=? AND baseline_revision=? AND state='open'",
                (scope.project_id, scope.lot_id, target_revision),
            ).fetchall()
            items = []
            for row in rows:
                item = dict(row)
                item.pop("project_id", None)
                item.pop("org_id", None)
                item.pop("lot_id", None)
                item["cell_coords"] = json_load(item.pop("cell_coords_json", "{}"), {})
                items.append(item)
            return {
                "baseline_revision": target_revision,
                "open_count": len(open_rows),
                "open_star_count": sum(
                    1 for row in open_rows if str(row["importance_level"]) == "star_disqualify"
                ),
                "items": items,
            }
    def resolve_warning(
        self, scope: Scope, actor: ActorContext, warning_id: str, body: Any,
    ) -> dict[str, Any]:
        from core.errors import ScopeDeniedError
        action = str(getattr(body, "action", "") or "")
        note = str(getattr(body, "note", "") or "")
        with self.repo.transaction(scope, actor) as (_paths, conn, _repo):
            warning = conn.execute(
                "SELECT * FROM tender_extraction_warnings WHERE project_id=? AND lot_id=? AND warning_id=?",
                (scope.project_id, scope.lot_id, warning_id),
            ).fetchone()
            if warning is None:
                raise NotFoundError("拆标告警不存在", field="warning_id")
            if warning["state"] != "open":
                raise InvalidInputError("拆标告警已处置", field="warning_id")
            if (action == "dismiss"
                    and str(warning["importance_level"]) == "star_disqualify"
                    and (actor.actor_type != "human" or len(note.strip()) < 4)):
                    denial = ScopeDeniedError(
                        "★ 拆标告警必须由自然人填写不少于 4 字原因后放行",
                        code="OVERRIDE_CONFIRMATION_REQUIRED",
                    )
                    denial.http_status = 409
                    raise denial
            now = iso()
            created_req_id = None
            if action == "include":
                quote = str(warning["source_quote"] or "").strip()
                if len(quote) < 4:
                    raise InvalidInputError("告警缺少可入库原文", field="source_quote")
                row_number = conn.execute(
                    "SELECT COALESCE(MAX(CAST(SUBSTR(req_id,5) AS INTEGER)),0) FROM v11_requirements "
                    "WHERE project_id=? AND lot_id=?", (scope.project_id, scope.lot_id),
                ).fetchone()[0]
                created_req_id = f"REQ-{int(row_number) + 1:03d}"
                level = str(getattr(body, "requirement_level", None) or warning["importance_level"] or "normal")
                if level not in LEVELS:
                    level = "normal"
                title = str(getattr(body, "title", None) or quote[:28])
                order_row = conn.execute(
                    "SELECT COALESCE(MAX(source_order),0) AS max_order FROM v11_requirements "
                    "WHERE project_id=? AND lot_id=? AND is_current=1",
                    (scope.project_id, scope.lot_id),
                ).fetchone()
                next_order = max(1, int(order_row["max_order"] or 0) + 1)
                source_version = int(warning["source_version"] or 1)
                preview = conn.execute(
                    "SELECT preview_id,page_count,pdf_artifact_id,original_sha256,source_version "
                    "FROM document_previews WHERE project_id=? AND lot_id=? AND source_doc_id=? "
                    "AND source_version=? ORDER BY created_at DESC LIMIT 1",
                    (scope.project_id, scope.lot_id, warning["source_doc_id"], source_version),
                ).fetchone()
                if preview is None:
                    preview = conn.execute(
                        "SELECT preview_id,page_count,pdf_artifact_id,original_sha256,source_version "
                        "FROM document_previews WHERE project_id=? AND lot_id=? AND source_doc_id=? "
                        "ORDER BY source_version DESC, created_at DESC LIMIT 1",
                        (scope.project_id, scope.lot_id, warning["source_doc_id"]),
                    ).fetchone()
                source_ref = {
                    "source_doc_id": str(warning["source_doc_id"]),
                    "version": source_version,
                    "sha256": str(warning["source_sha256"]),
                }
                anchors: list[dict[str, Any]] = []
                if preview is not None:
                    match = re.search(r"(\d+)", str(warning["page_or_section"] or ""))
                    page_no = int(match.group(1)) if match else 1
                    page_count = max(1, int(preview["page_count"] or 1))
                    page_no = max(1, min(page_no, page_count))
                    locator = {
                        "source_ref": source_ref, "preview_id": str(preview["preview_id"]),
                        "status": "page_only", "page": page_no,
                        "anchor_snippet": quote[:240], "rects": [],
                        "match_confidence": None, "fallback_page": page_no,
                    }
                    anchors = [{
                        "preview_id": str(preview["preview_id"]), "page": page_no,
                        "method": "l1_text", "rects": [], "source_quote": quote[:500],
                    }]
                else:
                    locator = {
                        "source_ref": source_ref, "preview_id": None,
                        "status": "unlocated", "page": None,
                        "anchor_snippet": quote[:240], "rects": [],
                        "match_confidence": None, "fallback_page": None,
                    }
                conn.execute(
                    """INSERT INTO v11_requirements(
                           project_id,lot_id,req_id,revision,requirement_level,original_marker,
                           clause_label,title,source_doc_id,source_version,source_sha256,source_quote,
                           score_points,level_needs_review,change_kind,is_current,body_json,operator,created_at,
                           chapter_id,chapter_path,requirement_domain,product_group,vendor_scope,
                           material_kind,source_order,domain_needs_review)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (scope.project_id, scope.lot_id, created_req_id, 1, level,
                     _marker_level(quote), "", title, warning["source_doc_id"],
                     source_version, warning["source_sha256"], quote,
                     str(_score(quote)) if _score(quote) is not None else None, 0,
                     "unchanged", 1,
                     json_dump({"requirement_text": quote, "anchors": anchors,
                                "anchor_locator": locator}),
                     actor.operator, now, None, str(warning["chapter_path"] or ""),
                     "technical", None, None, None, next_order, 0),
                )
                conn.execute(
                    """INSERT INTO tender_requirement_locators(
                           project_id,lot_id,req_id,revision,locator_json)
                       VALUES(?,?,?,?,?)
                       ON CONFLICT(project_id,lot_id,req_id,revision) DO UPDATE SET
                           locator_json=excluded.locator_json""",
                    (scope.project_id, scope.lot_id, created_req_id, 1, json_dump(locator)),
                )
                self._sync_vendor_assignments(conn, scope)
                self._sync_deviation_requirements(conn, scope, actor)
                old_baseline = int(self.repo.state(conn, scope)["baseline_revision"])
                baseline = self.repo.bump(conn, scope, "baseline_revision")
                conn.execute(
                    "UPDATE tender_extraction_warnings SET state='included',baseline_revision=?,"
                    "created_req_id=?,resolved_by=?,resolution_note=?,resolved_at=? "
                    "WHERE project_id=? AND lot_id=? AND warning_id=? AND state='open'",
                    (baseline, created_req_id, actor.operator, note, now,
                     scope.project_id, scope.lot_id, warning_id),
                )
                _rollover_open_warnings(conn, scope, old_baseline, int(baseline))
                state = "included"
            elif action == "dismiss":
                baseline = int(self.repo.state(conn, scope)["baseline_revision"])
                conn.execute(
                    "UPDATE tender_extraction_warnings SET state='dismissed',resolved_by=?,"
                    "resolution_note=?,resolved_at=? WHERE project_id=? AND lot_id=? AND warning_id=?",
                    (actor.operator, note, now, scope.project_id, scope.lot_id, warning_id),
                )
                if str(warning["importance_level"]) == "star_disqualify":
                    from core.services.workbench.overrides import OverrideService
                    OverrideService(self.repo.projects_root).append_override_audit(
                        conn, scope, actor,
                        warning_id=warning_id,
                        target_revision=max(1, baseline),
                        risk_summary="放行未处置 ★ 拆标告警",
                        note=note,
                        request={
                            "warning_id": warning_id, "action": "dismiss", "note": note,
                            "operator": actor.operator, "baseline_revision": baseline,
                        },
                        operation_key=str(getattr(body, "operation_key", "") or "") or None,
                        occurred_at=now,
                    )
                state = "dismissed"
            else:
                raise InvalidInputError("告警处置动作无效", field="action")
            row = conn.execute(
                "SELECT * FROM tender_extraction_warnings WHERE project_id=? AND lot_id=? AND warning_id=?",
                (scope.project_id, scope.lot_id, warning_id),
            ).fetchone()
            item = dict(row)
            item.pop("project_id", None)
            item.pop("org_id", None)
            item.pop("lot_id", None)
            item["cell_coords"] = json_load(item.pop("cell_coords_json", "{}"), {})
            return {"baseline_revision": baseline, "state": state, "warning": item,
                    "created_req_id": created_req_id}
    def resume_ingest(
        self, scope: Scope, actor: ActorContext, *, checkpoint_id: str | None = None,
        bypass_cache: bool = False, operation_key: str, enqueue: bool = False,
        task_id: str | None = None, owner_epoch: int | None = None,
        assert_active: Callable[[], None] | None = None,
        before_attempt: Callable[[int], None] | None = None,
        before_publish: Callable[[], None] | None = None,
        spent_calls: int = 0,
        progress_callback: Callable[[int, int], None] | None = None,
        persisted_call_cap: int | None = None,
        on_call_cap: Callable[[int], int] | None = None,
        on_deadline: Callable[[float], None] | None = None,
    ) -> dict[str, Any]:
        """Resume a paused tender ingest and replay only the remaining batches.

        ``enqueue=True`` submits a queued task for ``worker.py`` instead of
        running inline; the worker calls this same method with its claimed
        ``task_id``/``owner_epoch`` so publish stays CAS-protected.
        """
        import hashlib

        from core.services.document.outline_state import read_registered_source_bytes
        from core.storage.worldirs import read_work_bytes

        self.core.workbench._require_model("tender_parse")
        request = {"checkpoint_id": checkpoint_id, "bypass_cache": bool(bypass_cache)}
        with self.repo.open(scope, actor) as (paths, conn, _repo):
            if checkpoint_id:
                checkpoint = conn.execute(
                    "SELECT * FROM tender_ingest_checkpoints WHERE project_id=? AND lot_id=? "
                    "AND checkpoint_id=?", (scope.project_id, scope.lot_id, checkpoint_id),
                ).fetchone()
            else:
                checkpoint = conn.execute(
                    "SELECT * FROM tender_ingest_checkpoints WHERE project_id=? AND lot_id=? "
                    "AND state='paused_resumable' ORDER BY updated_at DESC LIMIT 1",
                    (scope.project_id, scope.lot_id),
                ).fetchone()
            if checkpoint is None:
                raise NotFoundError("没有可续拆的检查点", field="checkpoint_id")
            if str(checkpoint["state"]) != "paused_resumable":
                raise InvalidStateError(
                    "检查点当前不可续拆",
                    code="TENDER_CHECKPOINT_NOT_RESUMABLE",
                    details={"state": str(checkpoint["state"])},
                )
            checkpoint_key = str(checkpoint["checkpoint_id"])
            expected_sha = str(checkpoint["source_sha256"] or "")
            kind = str(checkpoint["kind"] or "procurement")
            resume_ref = _checkpoint_resume_ref(checkpoint["chapter_map_json"])
            filename = str(resume_ref.get("filename") or "")
            relative_name = str(resume_ref.get("relative_path") or "")
            data: bytes | None = (
                read_work_bytes(paths, scope.lot_id, relative_name) if relative_name else None
            )
            if not data:
                source = conn.execute(
                    "SELECT * FROM sources WHERE project_id=? AND lot_id=? AND source_doc_id=? "
                    "AND version=? ORDER BY created_at DESC LIMIT 1",
                    (scope.project_id, scope.lot_id, checkpoint["source_doc_id"],
                     int(checkpoint["source_version"] or 1)),
                ).fetchone()
                if source is None:
                    raise NotFoundError("检查点源文件不存在，无法续拆", field="checkpoint_id")
                filename = filename or str(source["origin_label"] or "resume.docx")
                data = read_registered_source_bytes(
                    conn, paths, scope, str(checkpoint["source_doc_id"]))
            if not data:
                raise InvalidInputError("检查点源文件字节缺失，无法续拆", field="checkpoint_id")
            actual_sha = hashlib.sha256(data).hexdigest()
            if expected_sha and actual_sha != expected_sha:
                raise InvalidStateError(
                    "检查点源文件摘要与登记版本不一致，无法续拆",
                    code="TENDER_CHECKPOINT_SOURCE_CHANGED",
                )
            if not filename:
                filename = f"resume{Path(str(checkpoint['source_doc_id'])).suffix or '.docx'}"
            expected_baseline = int(self.repo.state(conn, scope)["baseline_revision"])

        if enqueue:
            with self.repo.transaction(scope, actor) as (_p, conn, _r):
                previous = self.repo.idempotent(
                    conn, scope, actor, "tender.resume", operation_key, request)
                if previous:
                    return cast(dict[str, Any], previous)
                receipt = self.repo.create_task(
                    conn, scope, actor, kind="tender_ingest", zone_id="tender:ingest",
                    operation_key=operation_key, subject=("checkpoint", checkpoint_key),
                    state="queued",
                    result={
                        "mode": "resume", "checkpoint_id": checkpoint_key,
                        "source_doc_id": str(checkpoint["source_doc_id"]),
                        "bypass_cache": bool(bypass_cache),
                    },
                )
                self.repo.remember(
                    conn, scope, actor, "tender.resume", operation_key, request,
                    receipt, receipt["task_id"],
                )
                return receipt

        with self.repo.transaction(scope, actor) as (_p, conn, _r):
            conn.execute(
                "UPDATE tender_ingest_checkpoints SET state='running',last_error_code=NULL,"
                "updated_at=? WHERE project_id=? AND lot_id=? AND checkpoint_id=?",
                (iso(), scope.project_id, scope.lot_id, checkpoint_key),
            )
        try:
            _cp_payload = json_load(checkpoint["chapter_map_json"], {}) or {}
            _cumulative = int(_cp_payload.get("cumulative_calls") or 0)
            _cumulative_cap = min(1200, max(_tender_limits().max_llm_calls * 2, 720))
            if _cumulative >= _cumulative_cap:
                raise _tender_error(
                    "TENDER_CUMULATIVE_CALL_CAP_EXCEEDED",
                    "累计模型调用已达跨续拆硬上限，已停止续拆",
                    details={"cumulative_calls": _cumulative,
                             "cumulative_cap": _cumulative_cap},
                )
            receipt = self.ingest(
                scope, actor, filename=filename, data=data, kind=kind,
                expected_baseline_revision=expected_baseline,
                operation_key=operation_key, allow_rule_fallback=False,
                bypass_cache=bypass_cache, task_id=task_id, owner_epoch=owner_epoch,
                assert_active=assert_active, before_attempt=before_attempt,
                before_publish=before_publish, spent_calls=0,
                resume_checkpoint_id=checkpoint_key,
                progress_callback=progress_callback,
                persisted_call_cap=persisted_call_cap, on_call_cap=on_call_cap,
                on_deadline=on_deadline,
            )
        except Exception as exc:
            latest_progress: dict[str, Any] = {
                "completed_batches": int(checkpoint["completed_batches"] or 0),
                "total_batches": int(checkpoint["total_batches"] or 0),
            }
            with self.repo.transaction(scope, actor) as (_p, conn, _r):
                conn.execute(
                    "UPDATE tender_ingest_checkpoints SET state='paused_resumable',"
                    "last_error_code=?,updated_at=? WHERE project_id=? AND lot_id=? "
                    "AND checkpoint_id=?",
                    (str(getattr(exc, "code", "") or type(exc).__name__), iso(),
                     scope.project_id, scope.lot_id, checkpoint_key),
                )
                latest_row = conn.execute(
                    "SELECT completed_batches,total_batches FROM tender_ingest_checkpoints "
                    "WHERE project_id=? AND lot_id=? AND checkpoint_id=?",
                    (scope.project_id, scope.lot_id, checkpoint_key),
                ).fetchone()
                if latest_row is not None:
                    latest_progress = {
                        "completed_batches": int(latest_row["completed_batches"] or 0),
                        "total_batches": int(latest_row["total_batches"] or 0),
                    }
            _details = getattr(exc, "details", None)
            if not isinstance(_details, dict):
                _details = {}
            _details.setdefault("checkpoint_id", checkpoint_key)
            _details.setdefault("completed_batches", latest_progress["completed_batches"])
            _details.setdefault("total_batches", latest_progress["total_batches"])
            if hasattr(exc, "details"):
                cast(Any, exc).details = _details
            raise
        with self.repo.transaction(scope, actor) as (_p, conn, _r):
            conn.execute(
                "UPDATE tender_ingest_checkpoints SET state='completed',completed_batches="
                "total_batches,last_error_code=NULL,updated_at=? WHERE project_id=? AND lot_id=? "
                "AND checkpoint_id=?",
                (iso(), scope.project_id, scope.lot_id, checkpoint_key),
            )
        self._cleanup_resume_copy(paths, scope, resume_ref)
        return {**receipt, "mode": "resume", "checkpoint_id": checkpoint_key}
    def extract_chapter(
        self, scope: Scope, actor: ActorContext, chapter_id: str, *, operation_key: str,
        bypass_cache: bool = False,
    ) -> dict[str, Any]:
        """On-demand AI re-extraction of one chapter (B-01).

        The chapter's real ``source_units`` are replayed through the same
        ``_parse_one_batch`` tender batch engine as a full ingest (no regex shortcut,
        no fake SHA-256).  Existing current clauses are deduplicated,
        the baseline is bumped only when new clauses were merged, and the
        scoped RAG index is refreshed in the same transaction.
        """
        from types import SimpleNamespace

        from core.services.workbench.llm_client import InvocationBudget

        self.core.workbench._require_model("tender_parse")
        request = {"chapter_id": chapter_id, "bypass_cache": bool(bypass_cache)}
        with self.repo.open(scope, actor) as (_paths, conn, _repo):
            previous = self.repo.idempotent(
                conn, scope, actor, "tender.chapter.extract", operation_key, request)
            if previous:
                return cast(dict[str, Any], previous)
            chapter = conn.execute(
                "SELECT * FROM tender_chapter_map WHERE project_id=? AND lot_id=? AND chapter_id=? "
                "ORDER BY source_version DESC LIMIT 1",
                (scope.project_id, scope.lot_id, chapter_id),
            ).fetchone()
            if chapter is None:
                raise NotFoundError("章节不存在", field="chapter_id")
            source = conn.execute(
                "SELECT sha256 FROM sources WHERE project_id=? AND lot_id=? AND source_doc_id=? "
                "AND version=? ORDER BY created_at DESC LIMIT 1",
                (scope.project_id, scope.lot_id, chapter["source_doc_id"],
                 int(chapter["source_version"] or 1)),
            ).fetchone()
            source_sha = str(source["sha256"] if source is not None else "")
            if len(source_sha) != 64:
                checkpoint = conn.execute(
                    "SELECT source_sha256 FROM tender_ingest_checkpoints "
                    "WHERE project_id=? AND lot_id=? AND source_doc_id=? "
                    "ORDER BY updated_at DESC LIMIT 1",
                    (scope.project_id, scope.lot_id, chapter["source_doc_id"]),
                ).fetchone()
                source_sha = str(checkpoint["source_sha256"] if checkpoint is not None else "")
            if len(source_sha) != 64:
                raise InvalidStateError(
                    "章节源文件哈希缺失，无法补拆", code="TENDER_SOURCE_MISSING",
                    details={"chapter_id": chapter_id},
                )
            rows = conn.execute(
                "SELECT raw_text,page_or_section,ordinal FROM source_units "
                "WHERE project_id=? AND lot_id=? AND source_doc_id=? ORDER BY ordinal",
                (scope.project_id, scope.lot_id, chapter["source_doc_id"]),
            ).fetchall()
            units = _chapter_units_for_extract(rows, chapter)
            if not units:
                raise InvalidInputError("章节没有可补拆的正文", field="chapter_id")
            max_req = int(conn.execute(
                "SELECT COALESCE(MAX(CAST(SUBSTR(req_id,5) AS INTEGER)),0) FROM v11_requirements "
                "WHERE project_id=? AND lot_id=?", (scope.project_id, scope.lot_id),
            ).fetchone()[0])
        try:
            tender_model = self.core.settings.resolve_workbench_model(
                "tender_parse", purpose="regular")
        except Exception:
            if getattr(self.core.workbench.llm.chat_json_sync, "__self__", None) is self.core.workbench.llm:
                raise
            tender_model = None
        tender_cfg = _tender_limits()
        parse_deadline = time.monotonic() + min(120.0, float(tender_cfg.max_deadline_seconds))
        batches = _pkg_attr("_plan_body_batches")(units, pdf=False, max_batches=tender_cfg.max_batches)
        budget = InvocationBudget(max(4, 2 * len(batches) + 2))
        ai_requirements: list[_AIRequirement] = []
        invocation_log_ids: list[str] = []
        for batch in batches:
            result = self._parse_one_batch(
                scope, actor, operation_key=operation_key, context_task_id=operation_key,
                kind="procurement", is_pdf_doc=False,
                parsed=SimpleNamespace(units=units),
                addendum_context="", tender_model=tender_model, parse_deadline=parse_deadline,
                assert_active=None, attempt_hook=None, units_in_batch=batch, budget=budget,
                allow_split=True, attempt_seconds=BODY_ATTEMPT_SECONDS,
                split_timeout=False, bypass_cache=bypass_cache,
            )
            ai_requirements.extend(list(result.value.requirements))
            result_logs = (
                getattr(result, "invocation_log_ids", None)
                or getattr(result, "attempt_log_ids", None)
                or [getattr(getattr(result, "invocation", None), "log_id", None)]
            )
            invocation_log_ids.extend(str(value) for value in result_logs if value)
        prepared, _locator_seconds = self._prepare_requirements_for_publish(
            ai_requirements=ai_requirements,
            parsed=SimpleNamespace(units=units),
            analysis_units=units,
            source_doc_id=str(chapter["source_doc_id"]),
            is_pdf_doc=False,
            stage2_preview=None,
            pdf_words=[],
        )
        chapter_path = str(chapter["path"] or "")
        added = 0
        now = iso()
        with self.repo.transaction(scope, actor) as (_paths, conn, _repo):
            previous = self.repo.idempotent(
                conn, scope, actor, "tender.chapter.extract", operation_key, request)
            if previous:
                return cast(dict[str, Any], previous)
            seen = {
                compact(str(row["source_quote"] or ""))
                for row in conn.execute(
                    "SELECT source_quote FROM v11_requirements "
                    "WHERE project_id=? AND lot_id=? AND is_current=1",
                    (scope.project_id, scope.lot_id),
                )
                if str(row["source_quote"] or "").strip()
            }
            for item in prepared:
                quote = str(item["source_quote_text"] or "").strip()
                quote_key = compact(quote)
                if len(quote) < 4 or quote_key in seen:
                    continue
                max_req += 1
                req_id = f"REQ-{max_req:03d}"
                seen.add(quote_key)
                conn.execute(
                    """INSERT INTO v11_requirements(
                           project_id,lot_id,req_id,revision,requirement_level,original_marker,
                           clause_label,title,source_doc_id,source_version,source_sha256,source_quote,
                           score_points,level_needs_review,change_kind,is_current,body_json,operator,created_at,
                           chapter_id,chapter_path,requirement_domain,product_group,vendor_scope,
                           material_kind,source_order,domain_needs_review)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (scope.project_id, scope.lot_id, req_id, 1, item["ai_level"],
                     item["original_marker"], item["clause_label"], item["text_title"],
                     chapter["source_doc_id"], int(chapter["source_version"] or 1), source_sha,
                     quote, str(item["ai_score"]) if item["ai_score"] is not None else None,
                     item["has_title"], "modified", 1, json_dump(item["body"]),
                     actor.operator, now, chapter_id, chapter_path,
                     item["requirement_domain"], item["product_group"], item["vendor_scope"],
                     item["material_kind"], item["source_order"], item["domain_needs_review"]),
                )
                conn.execute(
                    """INSERT INTO tender_requirement_locators(
                           project_id,lot_id,req_id,revision,locator_json)
                       VALUES(?,?,?,?,?)
                       ON CONFLICT(project_id,lot_id,req_id,revision) DO UPDATE SET
                           locator_json=excluded.locator_json""",
                    (scope.project_id, scope.lot_id, req_id, 1,
                     json_dump(item["anchor_locator"])),
                )
                added += 1
            self._sync_vendor_assignments(conn, scope)
            self._sync_deviation_requirements(conn, scope, actor)
            old_baseline = int(self.repo.state(conn, scope)["baseline_revision"])
            baseline = (
                self.repo.bump(conn, scope, "baseline_revision") if added
                else old_baseline
            )
            if added:
                _rollover_open_warnings(conn, scope, old_baseline, int(baseline))
            extracted_class = self._extracted_chapter_classification(chapter, prepared)
            conn.execute(
                "UPDATE tender_chapter_map SET classification=?,"
                "classification_source='human',revision=revision+1 WHERE project_id=? AND lot_id=? "
                "AND source_doc_id=? AND source_version=? AND chapter_id=?",
                (extracted_class, scope.project_id, scope.lot_id, chapter["source_doc_id"],
                 int(chapter["source_version"]), chapter_id),
            )
            from core.services.workbench.rag_sync import (
                resolve_inline_chunker_settings, sync_workbench_rag_index_inline,
            )
            inline_chunk_target, inline_overlap = resolve_inline_chunker_settings(self.core.settings)
            inline_ok = sync_workbench_rag_index_inline(
                conn, scope, chunk_target_chars=inline_chunk_target,
                chunk_overlap_percent=inline_overlap,
                operation_id=f"tender:{operation_key}:chapter-rag",
            )
            receipt = self.repo.create_task(
                conn, scope, actor, kind="tender_ingest", zone_id="tender:ingest",
                operation_key=operation_key, subject=("chapter", chapter_id),
                result={"mode": "extract_chapter", "chapter_id": chapter_id,
                        "added_requirements": added, "baseline_revision": baseline,
                        "classification": extracted_class,
                        "invocation_log_ids": [value for value in invocation_log_ids if value],
                        "rag_index_inline": bool(inline_ok),
                        "bypass_cache": bool(bypass_cache)},
            )
            self.repo.remember(
                conn, scope, actor, "tender.chapter.extract", operation_key, request,
                receipt, receipt["task_id"],
            )
            return receipt
    @staticmethod
    def _extracted_chapter_classification(
        chapter: Any, prepared: Sequence[dict[str, Any]],
    ) -> str:
        path = str(chapter["path"] or "")
        current = str(chapter["classification"] or "")
        if current in {"template_skip", "template_or_form"} or any(
            token in path for token in _TEMPLATE_HINTS
        ):
            # Explicit user extraction must not erase the template identity:
            # keep the chapter out of the default main batch forever.
            return "template_skip"
        if any(str(item.get("requirement_domain") or "") == "technical" for item in prepared):
            return "technical_core"
        return "commercial_core"
    def _addendum_rows_for_plan(self, conn, scope: Scope, addendum_id: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        details = conn.execute(
            "SELECT * FROM tender_addendum_change_details WHERE project_id=? AND lot_id=? AND addendum_id=? "
            "AND revision=(SELECT MAX(revision) FROM tender_addendum_change_details WHERE project_id=? AND lot_id=? "
            "AND addendum_id=?) ORDER BY change_id",
            (scope.project_id, scope.lot_id, addendum_id, scope.project_id, scope.lot_id, addendum_id),
        ).fetchall()
        rows: list[dict[str, Any]] = []
        source_ref: dict[str, Any] = {}
        if details:
            v12 = conn.execute(
                "SELECT source_ref_json FROM tender_addenda_v12 WHERE project_id=? AND lot_id=? "
                "AND addendum_id=? ORDER BY revision DESC LIMIT 1",
                (scope.project_id, scope.lot_id, addendum_id)).fetchone()
            if v12 is not None:
                source_ref = json_load(v12["source_ref_json"], {}) or {}
            for item in details:
                detail = json_load(item["details_json"], {}) or {}
                rows.append({
                    "change_id": str(item["change_id"]),
                    "change_type": str(item["change_type"] or "clarify"),
                    "target_section_path": str(item["target_section_path"] or ""),
                    "original_quote": str(item["original_quote"] or ""),
                    "addendum_quote": str(item["addendum_quote"] or ""),
                    "impact_summary": str(item["impact_summary"] or ""),
                    "req_id": str(detail.get("target_req_id") or detail.get("req_id")
                                  or detail.get("matched_requirement_id") or ""),
                    "state": str(item["state"] or "candidate"),
                })
        else:
            changes = conn.execute(
                "SELECT c.*, s.sha256 AS source_sha256 FROM addendum_changes c "
                "LEFT JOIN sources s ON s.project_id=c.project_id AND s.lot_id=c.lot_id "
                "AND s.source_doc_id=c.source_doc_id WHERE c.project_id=? AND c.lot_id=? AND c.addendum_id=?",
                (scope.project_id, scope.lot_id, addendum_id)).fetchall()
            if changes:
                source_ref = {"source_doc_id": str(changes[0]["source_doc_id"]),
                              "version": 1, "sha256": str(changes[0]["source_sha256"] or "0" * 64)}
            for item in changes:
                rows.append({
                    "change_id": str(item["change_id"]),
                    "change_type": str(item["change_kind"] or "clarify"),
                    "target_section_path": str(item["req_id"] or ""),
                    "original_quote": "",
                    "addendum_quote": str(item["new_quote"] or ""),
                    "impact_summary": "",
                    "req_id": str(item["req_id"] or ""),
                    "old_revision": item["old_revision"],
                    "state": str(item["state"] or "candidate"),
                })
        return rows, source_ref

