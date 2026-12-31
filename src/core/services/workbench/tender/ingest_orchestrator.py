from __future__ import annotations

import hashlib
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast
from core.errors import InvalidInputError, InvalidStateError
from core.models import ActorContext, Scope
from core.services.workbench.common import _level, _score
from core.services.workbench.repository import StaleRevisionError, iso, json_dump, json_load, new_id, next_source_version, source_key
from .chapter_map import _hidden_commercial
from .cleaning import _extract_bid_deadline_fallback
from .normalize import _clean_timeline_data, _rule_timeline, _timeline_payload, _verified_unit_product
from .schemas import _AIRequirement, _AITimeline, _LOGGER, _TenderBase, _TimelineOut, _batch_keys, _tender_error, _tender_limits
from .warnings_and_resume import _format_ocr_warning_message

class _TenderIngestOrchestratorMixin(_TenderBase):
    def _ingest_impl(self, scope: Scope, actor: ActorContext, *, filename: str, data: bytes,
                     kind: str, expected_baseline_revision: int, operation_key: str,
                     task_id: str | None, owner_epoch: int | None,
                     allow_rule_fallback: bool, companion: tuple[str, bytes] | None,
                     limits: dict[str, int] | None,
                     started_monotonic: float | None,
                     deadline_monotonic: float | None,
                     assert_active: Callable[[], None] | None,
                     before_attempt: Callable[[int], None] | None,
                     before_publish: Callable[[], None] | None,
                     spent_calls: int,
                     progress_callback: Callable[[int, int], None] | None,
                     staged: list[dict[str, Any]],
                     staged_works: list[dict[str, Any]],
                     staged_artifacts: list[dict[str, Any]],
                     resume_checkpoint_id: str | None = None,
                     persisted_call_cap: int | None = None,
                     on_call_cap: Callable[[int], int] | None = None,
                     on_deadline: Callable[[float], None] | None = None,
                     pending_payloads: list[tuple[Any, str, str]] | None = None,
                     bypass_cache: bool = False,
                     on_inline_rag: Callable[[bool], None] | None = None) -> dict[str, Any]:
        start = float(started_monotonic) if started_monotonic is not None else time.monotonic()
        tender_cfg = _tender_limits()
        hard_deadline = min(
            start + float(tender_cfg.max_deadline_seconds),
            deadline_monotonic if deadline_monotonic is not None else float("inf"),
        )
        if on_deadline is not None:
            on_deadline(hard_deadline)
        parse_deadline = hard_deadline
        if companion is not None and kind != "procurement":
            raise InvalidInputError("companion_docx 仅支持 procurement 主件", field="companion")
        context_task_id = task_id or operation_key
        request = {
            "kind": kind,
            "filename": filename,
            "sha256": hashlib.sha256(data).hexdigest(),
            "expected": expected_baseline_revision,
            "companion_sha256": hashlib.sha256(companion[1]).hexdigest() if companion else None,
        }

        prep = self._prepare_ingest_inputs(
            scope, actor,
            filename=filename, data=data, kind=kind,
            expected_baseline_revision=expected_baseline_revision,
            operation_key=operation_key, request=request,
            allow_rule_fallback=allow_rule_fallback,
            companion=companion, limits=limits,
            hard_deadline=hard_deadline, assert_active=assert_active,
        )
        if prep["idempotent_receipt"] is not None:
            return cast(dict[str, Any], prep["idempotent_receipt"])

        parsed = prep["parsed"]
        analysis_units: list[Any] = prep["analysis_units"]
        cleaning_stats: dict[str, Any] = prep["cleaning_stats"]
        chapters: list[dict[str, Any]] = prep["chapters"]
        precomputed_companion_warnings: list[dict[str, Any]] = prep["precomputed_companion_warnings"]
        extraction_units: list[Any] = prep["extraction_units"]
        rule_units: list[Any] = prep["rule_units"]
        addendum_units: list[Any] = prep["addendum_units"]
        addendum_context: str = prep["addendum_context"]

        source_doc_id = new_id("DOC")
        checkpoint_id = resume_checkpoint_id or new_id("CP")
        checkpoint_payload: dict[str, Any] = {
            "chapters": chapters,
            "resume": {
                "filename": filename,
                "kind": kind,
                "sha256": str(parsed.sha256),
                "size_bytes": len(data),
                "relative_path": "",
            },
        }
        checkpoint_progress = {"done": 0, "total": 0}
        _prior_cumulative = 0
        _cumulative_cap = min(1200, max(_tender_limits().max_llm_calls * 2, 720))
        _remaining_cumulative = _cumulative_cap
        try:
            with self.repo.transaction(scope, actor) as (_paths, cp_conn, _repo):
                if resume_checkpoint_id:
                    _prior_row = cp_conn.execute(
                        "SELECT chapter_map_json FROM tender_ingest_checkpoints "
                        "WHERE project_id=? AND lot_id=? AND checkpoint_id=?",
                        (scope.project_id, scope.lot_id, checkpoint_id),
                    ).fetchone()
                    _prior_payload = (json_load(_prior_row["chapter_map_json"], {}) or {}
                                      if _prior_row is not None else {})
                    _prior_cumulative = int(_prior_payload.get("cumulative_calls") or 0)
                    _remaining_cumulative = max(1, _cumulative_cap - _prior_cumulative)
                    if _prior_cumulative >= _cumulative_cap:
                        raise _tender_error(
                            "TENDER_CUMULATIVE_CALL_CAP_EXCEEDED",
                            "跨续拆累计模型调用已达硬上限",
                            details={"cumulative_calls": _prior_cumulative,
                                     "cumulative_cap": _cumulative_cap},
                        )
                    checkpoint_payload["cumulative_calls"] = _prior_cumulative
                    cp_conn.execute(
                        "UPDATE tender_ingest_checkpoints SET state='running',"
                        "last_error_code=NULL,updated_at=?,chapter_map_json=? "
                        "WHERE project_id=? AND lot_id=? AND checkpoint_id=?",
                        (iso(), json_dump(checkpoint_payload), scope.project_id,
                         scope.lot_id, checkpoint_id),
                    )
                else:
                    cp_conn.execute(
                        """INSERT INTO tender_ingest_checkpoints(
                               project_id,lot_id,checkpoint_id,source_doc_id,source_version,source_sha256,
                               kind,state,total_batches,completed_batches,completed_batch_keys_json,
                               chapter_map_json,timeline_json,updated_at,created_at)
                           VALUES(?,?,?,?,?,?,?,?,0,0,'[]',?,'{}',?,?)""",
                        (scope.project_id, scope.lot_id, checkpoint_id, source_doc_id, 1,
                         str(parsed.sha256), kind, "running", json_dump(checkpoint_payload), iso(), iso()),
                    )
                self._persist_ocr_entries_tx(
                    cp_conn, scope, source_doc_id,
                    cleaning_stats.get("ocr_entries") or [], iso())
        except Exception as cp_exc:
            if getattr(cp_exc, "code", None) == "TENDER_CUMULATIVE_CALL_CAP_EXCEEDED":
                raise
            checkpoint_id = ""
            checkpoint_payload = {}

        def _checkpoint_progress(done: int, total: int) -> None:
            checkpoint_progress["done"] = max(int(done), checkpoint_progress["done"])
            checkpoint_progress["total"] = max(int(total), checkpoint_progress["total"])
            checkpoint_payload["cumulative_calls"] = max(
                int(checkpoint_payload.get("cumulative_calls") or 0),
                _prior_cumulative + int(checkpoint_progress["done"]) + int(spent_calls))
            if checkpoint_id:
                self._update_tender_checkpoint_progress(
                    scope, actor, checkpoint_id,
                    total=checkpoint_progress["total"], done=checkpoint_progress["done"],
                    chapter_map_json=json_dump(checkpoint_payload),
                )
            if progress_callback is not None:
                progress_callback(done, total)
        ai_result: Any = None
        dispatched_items: list[Any] = []
        chapter_log_ids: list[str] = []
        timeline_log_ids: list[str] = []
        body_log_ids: list[str] = []
        timeline_override: _TimelineOut | None = None
        pending_warnings: list[dict[str, Any]] = []
        for warning in cleaning_stats.get("ocr_warnings") or []:
            if not isinstance(warning, dict):
                continue
            pending_warnings.append({
                "warning_kind": "scanned_page_unocr",
                "importance_level": "normal",
                "unit_ref": str(warning.get("physical_page_no") or ""),
                "chapter_path": "",
                "page_or_section": (f"第{warning.get('physical_page_no')}页"
                                     if warning.get("physical_page_no") else ""),
                "source_quote": "",
                "reason_code": str(warning.get("code") or "TENDER_OCR_PAGE_FAILED"),
                "detail_message": _format_ocr_warning_message(warning),
                "cell_coords": {},
            })
        is_pdf_doc = Path(filename).suffix.lower() == ".pdf"

        if not allow_rule_fallback:
            try:
                stage2 = self._run_llm_extraction_stage(
                    scope, actor,
                    kind=kind, is_pdf_doc=is_pdf_doc,
                    operation_key=operation_key, context_task_id=context_task_id,
                    parsed=parsed, analysis_units=analysis_units, chapters=chapters,
                    extraction_units=extraction_units, addendum_context=addendum_context,
                    spent_calls=spent_calls,
                    persisted_call_cap=(
                        min(persisted_call_cap, _remaining_cumulative)
                        if persisted_call_cap is not None else _remaining_cumulative),
                    on_call_cap=on_call_cap, on_deadline=on_deadline,
                    progress_callback=_checkpoint_progress, before_attempt=before_attempt,
                    assert_active=assert_active, start=start,
                    hard_deadline=hard_deadline, tender_cfg=tender_cfg,
                    bypass_cache=bypass_cache,
                )
            except Exception as stage_exc:
                if checkpoint_id:
                    try:
                        with self.repo.transaction(scope, actor) as (paths, cp_conn, _r):
                            from core.storage.worldirs import write_work_bytes_new
                            resume_ref = checkpoint_payload.setdefault("resume", {})
                            suffix = Path(filename).suffix.lower()
                            resume_name = f"tender-resume-{checkpoint_id}{suffix}"
                            try:
                                device, inode = write_work_bytes_new(
                                    paths, scope.lot_id, resume_name, data)
                                resume_ref.update({
                                    "relative_path": resume_name,
                                    "device": int(device), "inode": int(inode),
                                })
                            except Exception:
                                _LOGGER.warning("tender_checkpoint_resume_copy_failed")
                            cp_conn.execute(
                                "UPDATE tender_ingest_checkpoints SET state='paused_resumable',"
                                "last_error_code=?,total_batches=?,completed_batches=?,"
                                "completed_batch_keys_json=?,chapter_map_json=?,updated_at=? "
                                "WHERE project_id=? AND lot_id=? AND checkpoint_id=?",
                                (str(getattr(stage_exc, "code", "") or type(stage_exc).__name__),
                                 checkpoint_progress["total"], checkpoint_progress["done"],
                                 json_dump(_batch_keys(checkpoint_progress["done"])),
                                 json_dump(checkpoint_payload), iso(),
                                 scope.project_id, scope.lot_id, checkpoint_id),
                            )
                    except Exception:
                        _LOGGER.warning("tender_checkpoint_pause_failed %s", type(stage_exc).__name__)
                _details = getattr(stage_exc, "details", None)
                if not isinstance(_details, dict):
                    _details = {}
                _details.update({
                    "checkpoint_id": checkpoint_id,
                    "completed_batches": int(checkpoint_progress["done"]),
                    "total_batches": int(checkpoint_progress["total"]),
                    "cumulative_calls": int(checkpoint_payload.get("cumulative_calls") or 0),
                })
                if hasattr(stage_exc, "details"):
                    cast(Any, stage_exc).details = _details
                raise
            ai_result = stage2["ai_result"]
            ai_requirements: list[_AIRequirement] = stage2["ai_requirements"]
            dispatched_items = stage2["dispatched_items"]
            chapter_log_ids = stage2["chapter_log_ids"]
            timeline_log_ids = stage2["timeline_log_ids"]
            body_log_ids = stage2["body_log_ids"]
            timeline_override = stage2["timeline_override"]
            pending_warnings.extend(stage2.get("pending_warnings") or [])
            parse_deadline = stage2["parse_deadline"]
            model_finished = stage2["model_finished"]
        else:
            model_finished = time.monotonic()
            self._assert_tender_live(assert_active, parse_deadline)
            ai_requirements = [
                _AIRequirement(
                    section_path=(
                        getattr(unit, "section_path", None)
                        or getattr(unit, "page_or_section", None)
                        or getattr(unit, "chapter_path", None)
                    ),
                    source_chapter_id=getattr(unit, "chapter_id", None),
                    source_chapter_path=getattr(unit, "chapter_path", None),
                    requirement_domain=getattr(unit, "requirement_domain", None),
                    product_group=_verified_unit_product(unit, None),
                    evidence_spans=list(getattr(unit, "evidence_spans", ()) or ()),
                    source_cell_coords=(
                        dict(coords)
                        if isinstance((coords := getattr(unit, "source_cell_coords", None)), dict)
                        else None
                    ),
                    is_word_structured=bool(getattr(unit, "is_word_structured", False)),
                    word_req_cell_mode=bool(getattr(unit, "word_req_cell_mode", False)),
                    is_companion_only=bool(getattr(unit, "is_companion_only", False)),
                    source_segments=list(getattr(unit, "source_segments", ()) or ()),
                    title=getattr(unit, "title", None) or str(unit.raw_text)[:28],
                    source_quote=unit.raw_text,
                    importance_level=_level(unit.raw_text, _score(unit.raw_text)),
                    score_weight=float(sw) if (sw := _score(unit.raw_text)) is not None else None,
                    owner="vendor" if _hidden_commercial(unit.raw_text) else "bidder",
                    hidden_commercial_item=_hidden_commercial(unit.raw_text),
                )
                for unit in rule_units
            ]

        preview_info = self._render_preview_and_layout(
            scope,
            filename=filename, data=data, is_pdf_doc=is_pdf_doc,
            parsed=parsed, source_doc_id=source_doc_id,
            parse_deadline=parse_deadline, assert_active=assert_active,
        )
        for unit in parsed.units:
            meta = getattr(unit, "meta", None)
            if isinstance(meta, dict) and meta.get("needs_ocr"):
                pending_warnings.append({
                    "warning_kind": "scanned_page_unocr",
                    "importance_level": "normal",
                    "unit_ref": str(getattr(unit, "ordinal", "") or ""),
                    "chapter_path": str(getattr(unit, "chapter_path", "") or ""),
                    "page_or_section": str(getattr(unit, "page_or_section", "") or ""),
                    "source_quote": "",
                    "reason_code": "SCANNED_PAGE_UNOCR",
                    "detail_message": "检测到扫描页且未启用 OCR/视觉，文本页已发布，请人工核对扫描页。",
                    "cell_coords": {},
                })
        preview_page_count: int = preview_info["preview_page_count"]
        pdf_bytes: bytes = preview_info["pdf_bytes"]
        pdf_sha256: str = preview_info["pdf_sha256"]
        pdf_words: list[Any] = preview_info["pdf_words"]
        page_payloads: dict[int, list[dict[str, Any]]] = preview_info["page_payloads"]
        preview_started: float = preview_info["preview_started"]
        render_seconds: float = preview_info["render_seconds"]
        poppler_seconds: float = preview_info["poppler_seconds"]
        index_seconds: float = preview_info["index_seconds"]
        preview_id: str | None = preview_info["preview_id"]
        stage2_preview: dict[str, Any] | None = preview_info["stage2_preview"]

        locator_seconds = 0.0
        prepared_requirements: list[dict[str, Any]] = []
        if kind != "addendum":
            prepared_requirements, locator_seconds = self._prepare_requirements_for_publish(
                ai_requirements=ai_requirements,
                parsed=parsed,
                analysis_units=analysis_units,
                source_doc_id=source_doc_id,
                is_pdf_doc=is_pdf_doc,
                stage2_preview=stage2_preview,
                pdf_words=pdf_words,
            )

        # Stage 3: Final lease & deadline check before acquiring write lock.
        if before_publish is not None:
            before_publish()
        self._assert_tender_live(assert_active, parse_deadline)

        # Stage 4: Short atomic publish transaction.
        preview_pdf_artifact_ids: list[str] = []
        preview_pending_payloads: list[tuple[Any, str, str]] = (
            pending_payloads if pending_payloads is not None else []
        )
        source_work_names: list[str] = []
        from core.services.workbench.rag_sync import resolve_inline_chunker_settings
        inline_chunk_target, inline_overlap = resolve_inline_chunker_settings(self.core.settings)
        with self.repo.transaction(scope, actor) as (paths, conn, _repo):
            from core.storage.business import lock_workbench_state, read_workbench_task
            from core.services.workbench.review_graph import ReviewEpochLost

            lock_workbench_state(conn, scope)

            def _assert_publish_lease(*, post_cas: bool = False) -> None:
                if owner_epoch is None:
                    return
                task = read_workbench_task(conn, scope, task_id or "", lock=True)
                expected_state = "completed" if post_cas else "running"
                if (task is None or task["state"] != expected_state or int(task["owner_epoch"] or 0) != owner_epoch
                        or not task["lease_until"] or str(task["lease_until"]) < iso()):
                    raise ReviewEpochLost("tender task lease expired before publish")

            def _complete_publication(receipt_arg: dict[str, Any]) -> None:
                _assert_publish_lease()
                self._assert_tender_live(assert_active, parse_deadline)
                if task_id and owner_epoch is not None:
                    published_task = conn.execute(
                        "SELECT result_json FROM workbench_tasks WHERE project_id=? AND lot_id=? AND task_id=?",
                        (scope.project_id, scope.lot_id, receipt_arg["task_id"]),
                    ).fetchone()
                    if published_task is None:
                        raise InvalidStateError("拆标结果任务不存在", code="TENDER_RESULT_MISSING")
                    published_result = json_load(published_task["result_json"], {}) or {}
                    if allow_rule_fallback:
                        published_result.update({
                            "fallback_mode": "rule_only",
                            "fallback_label": "基础规则兜底模式（非 AI 生成）",
                        })
                    self._assert_tender_live(assert_active, parse_deadline)
                    self.repo.complete_claimed_task(conn, scope, task_id, owner_epoch, published_result)
                _assert_publish_lease(post_cas=True)
                self._assert_tender_live(assert_active, parse_deadline)

            _assert_publish_lease()
            self._assert_tender_live(assert_active, parse_deadline)
            previous = self.repo.idempotent(conn, scope, actor, "tender.ingest", operation_key, request)
            if previous:
                return previous
            state = self.repo.state(conn, scope)
            if int(state["baseline_revision"]) != expected_baseline_revision:
                raise StaleRevisionError(
                    "招标基线在发布前已更新，请刷新后重试",
                    details={"current_revision": int(state["baseline_revision"])},
                )

            source_key_value = source_key(filename)
            source_version, supersedes = next_source_version(conn, scope, source_key_value)
            now = iso()
            for chapter in chapters:
                conn.execute(
                    """INSERT INTO tender_chapter_map(
                           project_id,lot_id,source_doc_id,source_version,chapter_id,parent_id,path,
                           ordinal_start,ordinal_end,classification,classification_source,
                           source_ranges_json,template_anchors_json,revision)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,1)
                       ON CONFLICT(project_id,lot_id,source_doc_id,source_version,chapter_id)
                       DO UPDATE SET parent_id=excluded.parent_id,path=excluded.path,
                           ordinal_start=excluded.ordinal_start,ordinal_end=excluded.ordinal_end,
                           classification=excluded.classification,
                           classification_source=excluded.classification_source,
                           source_ranges_json=excluded.source_ranges_json,
                           template_anchors_json=excluded.template_anchors_json""",
                    (scope.project_id, scope.lot_id, source_doc_id, source_version,
                     chapter["chapter_id"], chapter.get("parent_id"), chapter["path"],
                     int(chapter["ordinal_start"]), int(chapter["ordinal_end"]),
                     chapter["classification"],
                     chapter.get("classification_source") or "rule",
                     json_dump(chapter["source_ranges_json"]),
                     json_dump(chapter["template_anchors_json"])),
                )
            timeline_payload: dict[str, Any] | None = None
            if kind == "procurement":
                source_ref = {"source_doc_id": source_doc_id, "version": source_version, "sha256": parsed.sha256}
                timeline_value = getattr(getattr(ai_result, "value", None), "timeline", None)
                timeline_payload = (
                    _timeline_payload(timeline_override or timeline_value or _AITimeline(), source_ref)
                    if ai_result is not None else _clean_timeline_data({}, source_ref)
                )
                rule_timeline = _rule_timeline("\n".join(unit.raw_text for unit in parsed.units), source_ref)
                for timeline_field in (
                    "clarification_deadline", "bid_deadline", "submission_mode",
                    "presentation_required", "bid_validity_days",
                ):
                    if rule_timeline.get(timeline_field) is not None:
                        timeline_payload[timeline_field] = rule_timeline[timeline_field]
                merged_quotes = list(timeline_payload.get("source_quotes") or [])
                for quote in rule_timeline.get("source_quotes") or []:
                    if quote not in merged_quotes:
                        merged_quotes.append(quote)
                fallback_iso, fallback_quote = _extract_bid_deadline_fallback(analysis_units or parsed.units)
                if fallback_iso:
                    existing_deadline = timeline_payload.get("bid_deadline")
                    if existing_deadline is None or str(existing_deadline)[:10] != fallback_iso[:10]:
                        if existing_deadline is not None:
                            timeline_payload.setdefault("conflicts", []).append({
                                "field": "bid_deadline", "status": "open",
                                "quotes": [
                                    {"field": "bid_deadline", "source_ref": source_ref,
                                     "quote": fallback_quote, "anchor_locator": None},
                                    {"field": "bid_deadline", "source_ref": source_ref,
                                     "quote": fallback_quote, "anchor_locator": None},
                                ],
                            })
                            try:
                                pending_warnings.append({
                                    "warning_kind": "uncovered_unit",
                                    "importance_level": "normal",
                                    "unit_ref": "",
                                    "chapter_path": "",
                                    "page_or_section": "",
                                    "source_quote": fallback_quote[:500],
                                    "reason_code": "BID_DEADLINE_CONFLICT",
                                    "detail_message": "模型抽取的投标截止日期与原文开标/投标截止时间不一致，已以原文为准",
                                    "cell_coords": {},
                                })
                            except Exception:
                                pass
                        timeline_payload["bid_deadline"] = fallback_iso
                        if fallback_quote and not any(
                            isinstance(q, dict) and q.get("quote") == fallback_quote for q in merged_quotes
                        ):
                            merged_quotes.append({"field": "bid_deadline", "source_ref": source_ref,
                                                  "quote": fallback_quote, "anchor_locator": None})
                timeline_payload["source_quotes"] = merged_quotes

            from pathlib import PurePath
            from core.storage.worldirs import write_work_bytes_new
            work_suffix = PurePath(filename).suffix.lower()
            work_name = f"tender-{source_doc_id}{work_suffix}"
            work_dev, work_ino = write_work_bytes_new(paths, scope.lot_id, work_name, data)
            staged_works.append({
                "paths": paths, "name": work_name, "source_doc_id": source_doc_id,
                "sha256": parsed.sha256, "device": work_dev, "inode": work_ino,
            })
            source_work_names.append(work_name)
            conn.execute(
                """INSERT INTO sources(project_id,lot_id,source_doc_id,source_key,version,version_label,
                       source_kind,relative_path,origin_label,sha256,ingest_state,ext_json,
                       supersedes_source_doc_id,operator,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (scope.project_id, scope.lot_id, source_doc_id, source_key_value, source_version, "V1.1",
                 kind if kind in {"procurement", "addendum"} else "procurement",
                 f"02_work/{work_name}", filename, parsed.sha256, "indexed",
                 json_dump({
                     "sanitization_notice": parsed.sanitization_notice,
                     "generation_mode": "rule_only" if allow_rule_fallback else "ai",
                     "cleaning": cleaning_stats,
                     "tender_ocr": cleaning_stats.get("tender_ocr") or {},
                 }),
                 supersedes, actor.operator, now),
            )
            self._persist_ocr_entries_tx(
                conn, scope, source_doc_id,
                cleaning_stats.get("ocr_entries") or [], now)
            if timeline_payload is not None:
                t = timeline_payload
                conn.execute(
                    """INSERT INTO tender_timelines(project_id,lot_id,baseline_revision,
                           extracted_clarification_deadline,extracted_bid_deadline,extracted_submission_mode,
                           extracted_presentation_required,extracted_bid_validity_days,manual_json,
                           source_quotes_json,conflicts_json,operator,created_at)
                       VALUES(?,?,?,?,?,?,?,?,'{}',?,?,?,?)
                       ON CONFLICT(project_id,lot_id,baseline_revision) DO NOTHING""",
                    (scope.project_id, scope.lot_id, int(state["baseline_revision"]),
                     t["clarification_deadline"], t["bid_deadline"], t["submission_mode"],
                     None if t["presentation_required"] is None else int(t["presentation_required"]),
                     t["bid_validity_days"], json_dump(t["source_quotes"]), json_dump(t["conflicts"]),
                     actor.operator, now),
                )
            for unit in parsed.units:
                conn.execute(
                    """INSERT INTO source_units(project_id,lot_id,source_doc_id,page_or_section,ordinal,raw_text,search_text)
                       VALUES(?,?,?,?,?,?,?)""",
                    (scope.project_id, scope.lot_id, source_doc_id, unit.page_or_section,
                     unit.ordinal, unit.raw_text, unit.raw_text),
                )
            if stage2_preview and pdf_bytes and preview_id is not None:
                pdf_artifact = self.artifacts.persist_bytes(
                    scope, actor, paths, conn, pdf_bytes, name=f"{filename}.pdf",
                    extension="pdf", media_type="application/pdf",
                    pending_payloads=preview_pending_payloads,
                )
                staged_artifacts.append({"paths": paths, "artifact_id": pdf_artifact["artifact_id"]})
                preview_pdf_artifact_ids.append(pdf_artifact["artifact_id"])
                conn.execute(
                    """INSERT INTO document_previews(
                           project_id,lot_id,preview_id,source_doc_id,source_version,original_sha256,
                           artifact_id,pdf_artifact_id,pdf_sha256,renderer_version,sanitizer_mode,
                           sanitizer_version,font_profile,preview_format_version,indexer_version,
                           page_count,notice_json,operator,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (scope.project_id, scope.lot_id, preview_id, source_doc_id, source_version, parsed.sha256,
                     None, pdf_artifact["artifact_id"], pdf_sha256,
                     "libreoffice-24.2", "strip_active", "v1.1", "default", "1.1", "v1.1",
                     preview_page_count, json_dump(parsed.sanitization_notice), actor.operator, now),
                )
                for page_no, payload in page_payloads.items():
                    conn.execute(
                        """INSERT INTO tender_preview_text_pages(
                               project_id,lot_id,preview_id,index_version,page,pdf_sha256,payload_json,created_at)
                           VALUES(?,?,?,?,?,?,?,?)
                           ON CONFLICT(project_id,lot_id,preview_id,index_version,page) DO UPDATE SET
                               pdf_sha256=excluded.pdf_sha256, payload_json=excluded.payload_json,
                               created_at=excluded.created_at""",
                        (scope.project_id, scope.lot_id, preview_id, "v1", page_no,
                         pdf_sha256, json_dump(payload), iso()),
                    )

            def _publication_committed() -> bool:
                from core.storage.business import open_scoped_repository
                _, check_conn, _ = open_scoped_repository(self.repo.projects_root, scope, actor)
                try:
                    return check_conn.execute(
                        "SELECT 1 FROM sources WHERE project_id=? AND lot_id=? AND source_doc_id=? AND sha256=?",
                        (scope.project_id, scope.lot_id, source_doc_id, parsed.sha256),
                    ).fetchone() is not None
                finally:
                    check_conn.close()

            _completed_total = max(1, int(checkpoint_progress["done"]
                                          or checkpoint_progress["total"] or 1))
            _total_batches = max(_completed_total,
                                 int(checkpoint_progress["total"] or _completed_total))
            _log_count = len(chapter_log_ids) + len(body_log_ids) + len(timeline_log_ids)
            _cumulative_calls = max(1, int(
                checkpoint_payload.get("cumulative_calls")
                or _log_count or checkpoint_progress["done"] or _completed_total))
            _telemetry = {
                "batches": _completed_total,
                "completed_batches": _completed_total,
                "total_batches": _total_batches,
                "cumulative_calls": _cumulative_calls,
            }
            cleaning_stats["tender_telemetry"] = dict(_telemetry)
            if kind == "addendum":
                receipt, row_publish_started = self._publish_addendum_tx(
                    conn, paths, scope, actor,
                    source_doc_id=source_doc_id, source_version=source_version,
                    parsed=parsed, state=state, analysis_units=analysis_units,
                    addendum_units=addendum_units, ai_result=ai_result,
                    dispatched_items=dispatched_items, cleaning_stats=cleaning_stats,
                    chapter_log_ids=chapter_log_ids, body_log_ids=body_log_ids,
                    timeline_log_ids=timeline_log_ids, operation_key=operation_key,
                    request=request, now=now,
                    preview_pdf_artifact_ids=preview_pdf_artifact_ids,
                    source_work_names=source_work_names,
                    complete_publication=_complete_publication,
                    publication_committed=_publication_committed,
                    on_inline_rag=on_inline_rag,
                    inline_chunk_target=inline_chunk_target,
                    inline_overlap=inline_overlap,
                    filename=filename, source_key_value=source_key_value,
                    telemetry=_telemetry,
                )
            else:
                receipt, row_publish_started = self._publish_procurement_tx(
                    conn, paths, scope, actor,
                    task_id=task_id, source_doc_id=source_doc_id, source_version=source_version,
                    parsed=parsed, kind=kind, companion=companion, staged=staged,
                    precomputed_companion_warnings=precomputed_companion_warnings,
                    pending_warnings=pending_warnings,
                    prepared_requirements=prepared_requirements, chapters=chapters,
                    timeline_payload=timeline_payload,
                    cleaning_stats=cleaning_stats, chapter_log_ids=chapter_log_ids,
                    body_log_ids=body_log_ids, timeline_log_ids=timeline_log_ids,
                    ai_result=ai_result, operation_key=operation_key, request=request, now=now,
                    preview_pdf_artifact_ids=preview_pdf_artifact_ids,
                    source_work_names=source_work_names,
                    complete_publication=_complete_publication,
                    publication_committed=_publication_committed,
                    on_inline_rag=on_inline_rag,
                    inline_chunk_target=inline_chunk_target,
                    inline_overlap=inline_overlap,
                    telemetry=_telemetry,
                )
            if checkpoint_id:
                try:
                    with self.repo.transaction(scope, actor) as (_p, cp_conn, _r):
                        completed_total = max(1, int(checkpoint_progress["total"]))
                        cp_conn.execute(
                            "UPDATE tender_ingest_checkpoints SET state='completed',"
                            "total_batches=?,completed_batches=?,completed_batch_keys_json=?,"
                            "chapter_map_json=?,last_error_code=NULL,updated_at=? "
                            "WHERE project_id=? AND lot_id=? AND checkpoint_id=?",
                            (completed_total, completed_total,
                             json_dump(_batch_keys(completed_total)),
                             json_dump(checkpoint_payload), iso(),
                             scope.project_id, scope.lot_id, checkpoint_id),
                        )
                except Exception:
                    _LOGGER.warning("tender_checkpoint_complete_failed")
            logging.getLogger(__name__).info("tender_publish_timing %s", json_dump({
                "task_id": context_task_id,
                "model_finished_ms": round((model_finished - start) * 1000),
                "render_ms": round(render_seconds * 1000),
                "poppler_ms": round(poppler_seconds * 1000),
                "index_ms": round(index_seconds * 1000),
                "locate_ms": round(locator_seconds * 1000),
                "sql_commit_ms": round((time.monotonic() - row_publish_started) * 1000),
                "preview_total_ms": round((row_publish_started - preview_started) * 1000),
                "publish_elapsed_ms": round((time.monotonic() - start) * 1000),
            }))
            if checkpoint_id:
                _completed_total = max(1, int(checkpoint_progress["done"]
                                              or checkpoint_progress["total"] or 1))
                _total_batches = max(_completed_total,
                                     int(checkpoint_progress["total"] or _completed_total))
                _cumulative_calls = int(
                    checkpoint_payload.get("cumulative_calls")
                    or checkpoint_progress["done"] or _completed_total)
                _telemetry = {
                    "batches": _completed_total,
                    "completed_batches": _completed_total,
                    "total_batches": _total_batches,
                    "cumulative_calls": max(1, _cumulative_calls),
                }
                if resume_checkpoint_id:
                    for _key, _value in _telemetry.items():
                        receipt[_key] = _value
            return receipt
    @staticmethod
    def _assert_tender_live(
        assert_active: Callable[[], None] | None,
        limit_mono: float,
    ) -> None:
        if assert_active is not None:
            assert_active()
        if time.monotonic() >= limit_mono:
            raise _tender_error(
                "TENDER_DEADLINE_EXCEEDED",
                "拆标处理总时长超出截止时间，请重试或缩小文件范围",
                field="file",
                details={"reason": "deadline_exceeded"},
            )
    @staticmethod
    def _commit_with_preview_cleanup(conn, paths, scope: Scope,
                                     artifact_ids: list[str],
                                     work_names: list[str] | None = None, *, precondition=None,
                                     committed_check=None) -> None:
        from core.storage.business import commit_transaction
        try:
            if precondition is not None:
                precondition()
            commit_transaction(conn)
        except Exception:
            if committed_check is not None:
                try:
                    committed = committed_check()
                except Exception:
                    import logging
                    logging.getLogger(__name__).warning("tender publication commit state uncertain")
                    raise
                if committed:
                    raise
            for artifact_id in artifact_ids:
                target = paths.root / "03_outputs" / scope.lot_id / "v11" / f"{artifact_id}.pdf"
                try:
                    target.unlink(missing_ok=True)
                except OSError:
                    pass
            for work_name in work_names or []:
                try:
                    (paths.root / "02_work" / scope.lot_id / work_name).unlink(missing_ok=True)
                except OSError:
                    pass
            raise
    def _addendum_anchor(self, conn, scope: Scope, actor: ActorContext, source_doc_id: str,
                         quote: str, cache: dict[str, Any]) -> dict[str, Any]:
        if source_doc_id not in cache:
            row = conn.execute(
                "SELECT preview_id,page_count,pdf_artifact_id,original_sha256,source_version "
                "FROM document_previews WHERE project_id=? AND lot_id=? AND source_doc_id=? "
                "ORDER BY created_at DESC LIMIT 1",
                (scope.project_id, scope.lot_id, source_doc_id),
            ).fetchone()
            if row is None:
                cache[source_doc_id] = None
            else:
                words: list[Any] = []
                try:
                    pdf = self.core.artifacts.read_artifact(scope, str(row["pdf_artifact_id"]), actor)
                    from core.grounding.pdf_bbox import parse_pdf_layout
                    words = parse_pdf_layout(pdf)
                except Exception:
                    words = []
                cache[source_doc_id] = (row, words)
        value = cache.get(source_doc_id)
        if value is None:
            return {}
        row, words = value
        preview = {
            "preview_id": str(row["preview_id"]),
            "source_ref": {"source_doc_id": source_doc_id, "version": int(row["source_version"] or 1),
                           "sha256": str(row["original_sha256"] or "0" * 64)},
            "page_count": int(row["page_count"] or 1),
        }
        return self._anchor_locator(preview, words, quote, None) or {}
    def _update_tender_checkpoint_progress(
        self, scope: Scope, actor: ActorContext, checkpoint_id: str, *,
        total: int, done: int, chapter_map_json: str | None = None,
    ) -> None:
        """Persist live batch progress without ever breaking the LLM stage."""
        try:
            with self.repo.transaction(scope, actor) as (_p, conn, _r):
                if chapter_map_json is not None:
                    conn.execute(
                        "UPDATE tender_ingest_checkpoints SET total_batches=?,completed_batches=?,"
                        "completed_batch_keys_json=?,chapter_map_json=?,updated_at=? "
                        "WHERE project_id=? AND lot_id=? AND checkpoint_id=? AND state='running'",
                        (max(0, int(total)), max(0, int(done)), json_dump(_batch_keys(done)),
                         chapter_map_json, iso(), scope.project_id, scope.lot_id, checkpoint_id),
                    )
                else:
                    conn.execute(
                        "UPDATE tender_ingest_checkpoints SET total_batches=?,completed_batches=?,"
                        "completed_batch_keys_json=?,updated_at=? "
                        "WHERE project_id=? AND lot_id=? AND checkpoint_id=? AND state='running'",
                        (max(0, int(total)), max(0, int(done)), json_dump(_batch_keys(done)), iso(),
                         scope.project_id, scope.lot_id, checkpoint_id),
                    )
        except Exception:
            _LOGGER.warning("tender_checkpoint_progress_failed")
    @staticmethod
    def _cleanup_resume_copy(paths: Any, scope: Scope, resume_ref: dict[str, Any]) -> None:
        name = str((resume_ref or {}).get("relative_path") or "")
        if not name:
            return
        try:
            from core.storage.worldirs import open_work_lot_fds
            with open_work_lot_fds(paths, scope.lot_id) as (_work_fd, lot_fd):
                os.unlink(name, dir_fd=lot_fd)
        except FileNotFoundError:
            return
        except Exception:
            _LOGGER.warning("tender_resume_copy_cleanup_failed")

