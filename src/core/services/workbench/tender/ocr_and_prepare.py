from __future__ import annotations

import hashlib
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, cast
from uuid import uuid4
from core.errors import InvalidInputError
from core.contracts.workflow import ParsedUnit
from core.models import ActorContext, Scope
from core.services.workbench.artifacts import technical_response_table_blocks
from core.services.workbench.repository import StaleRevisionError, iso, json_dump, new_id
from .chapter_map import _apply_chapter_substantive_guards, _build_chapter_map, _chapter_has_substantive_content, _page_number, _render_chapter_map_prompt
from .cleaning import _clean_units, _filter_toc_and_composition_clusters, _looks_like_noise, _needs_pdf_vision_ocr, _strip_pdf_running_headers_footers
from .normalize import _addendum_context
from .physical_units import _iter_pdf_physical_units, _physical_line_units
from .schemas import MAX_TENDER_OCR_PAGES, _CLAUSE_START_RE, _ChapterMapOut, _TenderBase, _TenderOcrPageOut, _marker_level, _pkg_attr, _tender_error

def _windows_ocr_platform_blocked(scanned_units: Sequence[Any], parsed_units: Sequence[Any]) -> bool:
    """Scanned-PDF rasterization relies on Linux bwrap/prlimit; keep it blocked on Windows."""
    if os.name != "nt" or not scanned_units:
        return False
    return not any(str(getattr(unit, "raw_text", "") or "").strip()
                   for unit in parsed_units if unit not in scanned_units)


class _TenderOcrPrepareMixin(_TenderBase):
    def ingest(self, scope: Scope, actor: ActorContext, *, filename: str, data: bytes,
               kind: str, expected_baseline_revision: int, operation_key: str,
               task_id: str | None = None,
               owner_epoch: int | None = None,
               allow_rule_fallback: bool = False,
               companion: tuple[str, bytes] | None = None,
               limits: dict[str, int] | None = None,
               started_monotonic: float | None = None,
               deadline_monotonic: float | None = None,
               assert_active: Callable[[], None] | None = None,
               before_attempt: Callable[[int], None] | None = None,
               before_publish: Callable[[], None] | None = None,
               spent_calls: int = 0,
               progress_callback: Callable[[int, int], None] | None = None,
               persisted_call_cap: int | None = None,
               on_call_cap: Callable[[int], int] | None = None,
               on_deadline: Callable[[float], None] | None = None,
               bypass_cache: bool = False,
               on_inline_rag: Callable[[bool], None] | None = None,
               resume_checkpoint_id: str | None = None) -> dict[str, Any]:
        staged: list[dict[str, Any]] = []
        staged_works: list[dict[str, Any]] = []
        staged_artifacts: list[dict[str, Any]] = []
        pending_payloads: list[tuple[Any, str, str]] = []
        request = {"kind": kind, "filename": filename, "sha256": hashlib.sha256(data).hexdigest(),
                   "expected": expected_baseline_revision,
                   "companion_sha256": hashlib.sha256(companion[1]).hexdigest() if companion else None}
        try:
            receipt = self._ingest_impl(
                scope, actor, filename=filename, data=data, kind=kind,
                expected_baseline_revision=expected_baseline_revision,
                operation_key=operation_key, task_id=task_id, owner_epoch=owner_epoch,
                allow_rule_fallback=allow_rule_fallback, companion=companion,
                limits=limits, started_monotonic=started_monotonic,
                deadline_monotonic=deadline_monotonic, assert_active=assert_active,
                before_attempt=before_attempt, before_publish=before_publish,
                spent_calls=spent_calls, progress_callback=progress_callback,
                persisted_call_cap=persisted_call_cap, on_call_cap=on_call_cap,
                on_deadline=on_deadline, staged=staged, staged_works=staged_works,
                staged_artifacts=staged_artifacts, pending_payloads=pending_payloads,
                bypass_cache=bypass_cache, on_inline_rag=on_inline_rag,
                resume_checkpoint_id=resume_checkpoint_id,
            )
            if kind in {"procurement", "addendum"}:
                try:
                    template_svc = getattr(getattr(self.core, "workbench", None), "deviation_template", None)
                    if template_svc is not None:
                        source_doc_id = None
                        try:
                            with self.repo.open(scope, actor) as (_p, conn, _r):
                                src_row = conn.execute(
                                    "SELECT source_doc_id FROM sources WHERE project_id=? AND lot_id=? "
                                    "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                                    (scope.project_id, scope.lot_id),
                                ).fetchone()
                                if src_row is not None:
                                    source_doc_id = str(src_row["source_doc_id"])
                        except Exception:
                            source_doc_id = None
                        template_svc.detect_and_save(
                            scope, actor, data=data, source_doc_id=source_doc_id,
                            source_sha256=hashlib.sha256(data).hexdigest(), domain="all")
                except Exception:
                    import logging
                    logging.getLogger(__name__).debug("deviation_template_detect_failed")
            return receipt
        except BaseException:
            import logging
            import stat
            from core.storage.business import open_scoped_repository
            from core.storage.worldirs import open_work_lot_fds

            committed_receipt: dict[str, Any] | None = None
            state_uncertain = False
            artifact_targets: dict[str, Path] = {
                str(art_item["artifact_id"]): (
                    art_item["paths"].root / "03_outputs" / scope.lot_id / "v11" / f"{art_item['artifact_id']}.pdf"
                )
                for art_item in staged_artifacts
            }
            for p_paths, p_key, p_id in pending_payloads:
                if str(p_key).startswith("v11/"):
                    artifact_targets.setdefault(str(p_id), p_paths.root / "03_outputs" / scope.lot_id / str(p_key))
            if staged or staged_works or artifact_targets:
                try:
                    _, check_conn, _ = open_scoped_repository(self.repo.projects_root, scope, actor)
                    try:
                        previous = self.repo.idempotent(check_conn, scope, actor, "tender.ingest", operation_key, request)
                        if previous:
                            committed_receipt = previous
                        else:
                            for work_item in list(staged_works):
                                row = check_conn.execute(
                                    "SELECT source_doc_id,sha256,relative_path FROM sources "
                                    "WHERE project_id=? AND lot_id=? AND (source_doc_id=? OR relative_path=?)",
                                    (scope.project_id, scope.lot_id, work_item["source_doc_id"],
                                     f"02_work/{work_item['name']}"),
                                ).fetchone()
                                if row is not None:
                                    staged_works.remove(work_item)
                            for art_id in list(artifact_targets):
                                row = check_conn.execute(
                                    "SELECT 1 FROM artifacts WHERE project_id=? AND lot_id=? AND artifact_id=?",
                                    (scope.project_id, scope.lot_id, art_id),
                                ).fetchone()
                                if row is not None:
                                    artifact_targets.pop(art_id, None)
                    finally:
                        check_conn.close()
                except Exception:
                    state_uncertain = True
                    logging.getLogger(__name__).warning("tender cleanup state uncertain")
            if committed_receipt is not None:
                return committed_receipt

            for item in staged:
                try:
                    _, check_conn, _ = open_scoped_repository(self.repo.projects_root, scope, actor)
                    try:
                        source = check_conn.execute(
                            "SELECT source_doc_id,version,sha256,relative_path FROM sources "
                            "WHERE project_id=? AND lot_id=? AND (source_doc_id=? OR relative_path=?)",
                            (scope.project_id, scope.lot_id, item["source_doc_id"], f"02_work/{item['name']}"),
                        ).fetchone()
                        pair = check_conn.execute(
                            "SELECT companion_source_doc_id,companion_version,companion_sha256 FROM tender_source_pairs "
                            "WHERE project_id=? AND lot_id=? AND source_doc_id=? AND source_version=?",
                            (scope.project_id, scope.lot_id, item["main_id"], item["main_version"]),
                        ).fetchone()
                        if (source is not None and pair is not None
                                and source["source_doc_id"] == item["source_doc_id"]
                                and int(source["version"]) == 1 and source["sha256"] == item["sha256"]
                                and source["relative_path"] == f"02_work/{item['name']}"
                                and pair["companion_source_doc_id"] == item["source_doc_id"]
                                and int(pair["companion_version"]) == 1 and pair["companion_sha256"] == item["sha256"]):
                            previous = self.repo.idempotent(check_conn, scope, actor, "tender.ingest", operation_key, request)
                            if previous:
                                return previous
                            continue
                        if source is not None or pair is not None:
                            logging.getLogger(__name__).warning("tender companion cleanup state uncertain")
                            continue
                    finally:
                        check_conn.close()
                    with open_work_lot_fds(item["paths"], scope.lot_id) as (_, lot_fd):
                        current = os.stat(item["name"], dir_fd=lot_fd, follow_symlinks=False)
                        if (stat.S_ISREG(current.st_mode) and current.st_nlink == 1
                                and (current.st_dev, current.st_ino) == (item["device"], item["inode"])):
                            os.unlink(item["name"], dir_fd=lot_fd)
                except FileNotFoundError:
                    continue
                except Exception:
                    logging.getLogger(__name__).warning("tender companion cleanup state uncertain")

            if not state_uncertain:
                for work_item in staged_works:
                    try:
                        with open_work_lot_fds(work_item["paths"], scope.lot_id) as (_, lot_fd):
                            current = os.stat(work_item["name"], dir_fd=lot_fd, follow_symlinks=False)
                            if (stat.S_ISREG(current.st_mode) and current.st_nlink == 1
                                    and (current.st_dev, current.st_ino) == (work_item["device"], work_item["inode"])):
                                os.unlink(work_item["name"], dir_fd=lot_fd)
                    except FileNotFoundError:
                        continue
                    except Exception:
                        logging.getLogger(__name__).warning("tender work cleanup state uncertain")
                for target in artifact_targets.values():
                    try:
                        target.unlink(missing_ok=True)
                    except OSError:
                        pass
            raise
    @staticmethod
    def _substantive_unit(unit: Any) -> bool:
        quote = str(getattr(unit, "raw_text", "") or "")
        first = quote.splitlines()[0] if quote.splitlines() else ""
        if re.match(r"^\s*第[一二三四五六七八九十百\d]+[章节]", first):
            return False
        if re.match(r"^\s*(?:采购人|招标人|项目编号|本材料|投标人|供应商)\s*[:：]", first):
            return False
        return bool(
            _marker_level(quote)
            or _CLAUSE_START_RE.match(first)
            or re.match(r"^\s*(?:\d+(?:\.\d+){1,4}|第[一二三四五六七八九十百\d]+[条款项])", first)
            or re.search(
                r"须|应|不得|应当|提供|支持|要求|负责|满足|实现|采用|包括|具有|确保|承诺|完成|通过|配置|检测|交付|验收",
                quote,
            )
            or (len(quote.strip()) >= 4 and not _looks_like_noise(quote, set()))
        )
    @staticmethod
    def _empty_reason_from_parse(parsed: Any) -> str:
        codes = {issue.code for issue in parsed.issues}
        if "PAGE_EXTRACTION_FAILED" in codes and not parsed.units:
            return "unreadable_body"
        if (codes & {"SCANNED_PAGE_OR_EMPTY", "IMAGE_ONLY"}) and not parsed.units:
            return "scanned_body"
        return "empty_body"
    @staticmethod
    def _chapter_counts(chapters: Sequence[dict[str, Any]]) -> tuple[int, int]:
        kept_c = sum(1 for c in chapters if c.get("classification") != "template_skip")
        skip_c = sum(1 for c in chapters if c.get("classification") == "template_skip")
        return kept_c, skip_c
    @staticmethod
    def _is_fatal_ocr_error(exc: BaseException) -> bool:
        from core.storage.settings import SettingsError
        from core.services.workbench.review_graph import ReviewEpochLost

        code = str(getattr(exc, "code", "") or "")
        return (isinstance(exc, (SettingsError, ReviewEpochLost))
                or code in {"LLM_CALL_BUDGET_EXCEEDED", "TENDER_DEADLINE_EXCEEDED"}
                or code.startswith(("VISION_", "SETTINGS_")))
    def _persist_ocr_entries_tx(
        self,
        conn: Any,
        scope: Scope,
        source_doc_id: str,
        ocr_entries: Sequence[Mapping[str, Any]],
        now: str,
    ) -> None:
        if not ocr_entries:
            return
        import sqlite3 as _sqlite3

        from core.storage.ocr_revisions import OcrRevisions

        ocr_revisions = OcrRevisions(conn, scope)
        existing_ids = {
            str(row["ocr_unit_id"])
            for row in conn.execute(
                "SELECT ocr_unit_id FROM phase2b_ocr_units "
                "WHERE project_id = ? AND lot_id = ? AND revision = 1",
                (scope.project_id, scope.lot_id),
            ).fetchall()
        }
        for entry in ocr_entries:
            if not isinstance(entry, Mapping):
                continue
            unit_id = str(entry.get("unit_id") or "")
            if not unit_id or unit_id in existing_ids:
                continue
            try:
                ocr_revisions.insert_extraction(
                    unit_id, source_doc_id,
                    int(entry.get("page_no") or 0),
                    str(entry.get("model_id") or ""), str(entry.get("text") or ""),
                    str(entry.get("audit_id") or ""), now)
                existing_ids.add(unit_id)
            except Exception as exc:
                if (isinstance(exc, _sqlite3.IntegrityError)
                        or type(exc).__name__ in {"UniqueViolation", "IntegrityError"}
                        or (isinstance(getattr(exc, "details", None), Mapping)
                            and cast(Any, exc).details.get("cause") == "UniqueViolation")):
                    continue
                raise
    def _ocr_scanned_pdf(
        self,
        *,
        scope: Scope,
        actor: ActorContext,
        data: bytes,
        operation_key: str,
        context_task_id: str | None,
        plan: Any,
        hard_deadline: float,
        kind: str = "procurement",
    ) -> tuple[list[Any], list[dict[str, Any]], dict[str, Any]]:
        """Recognize scanned PDF pages with the real visual model (bounded)."""
        from core.security.media_sandbox import iter_pdf_pages, pdf_page_count
        from core.services.workbench.llm_client import CallContext

        units: list[Any] = []
        warnings: list[dict[str, Any]] = []
        ocr_stats: dict[str, Any] = {"calls": 0, "pages": 0, "units": 0, "log_ids": [],
                                     "entries": []}
        try:
            count = pdf_page_count(data, deadline=hard_deadline)
            end_page = min(count, MAX_TENDER_OCR_PAGES)
            if count > MAX_TENDER_OCR_PAGES:
                warnings.append({"code": "TENDER_OCR_PAGES_TRUNCATED",
                                 "total_pages": count, "ocr_pages": end_page})
            ocr_dpi = 200
            pages = iter_pdf_pages(
                data, f"1-{end_page}", dpi=ocr_dpi,
                max_pages=MAX_TENDER_OCR_PAGES, deadline=hard_deadline,
            )
            for page in pages:
                if hard_deadline - time.monotonic() < 15.0:
                    break
                page_no = int(page.get("physical_page_no") or page.get("page_no")
                              or page.get("page") or 1)
                call_kind = "addendum_ocr" if kind == "addendum" else "tender_ocr"
                result = None
                last_exc: BaseException | None = None
                for attempt in range(2):
                    try:
                        result = self.core.workbench.llm.verify_visual_json_sync(
                            plan, [page], _TenderOcrPageOut,
                            context=CallContext(
                                scope, actor, operation_key, task_id=context_task_id,
                                purpose="regular", task_call_kind=call_kind,
                                thinking="none", deadline_monotonic=min(hard_deadline, time.monotonic() + 45.0),
                            ),
                            task_call_kind=call_kind, max_output_tokens=None,
                        )
                        last_exc = None
                        break
                    except Exception as exc:
                        last_exc = exc
                        if self._is_fatal_ocr_error(exc):
                            raise
                        code = str(getattr(exc, "code", "") or "")
                        status = getattr(exc, "status_code", None)
                        retryable = bool(getattr(exc, "retryable", False)) or code in {
                            "UPSTREAM_RATE_LIMITED", "UPSTREAM_UNAVAILABLE", "SETTINGS_UPSTREAM_BAD_RESPONSE",
                        } or (isinstance(status, int) and (status == 429 or 500 <= status < 600))
                        if attempt == 0 and retryable and time.monotonic() + 1.0 < hard_deadline:
                            time.sleep(0.2)
                            continue
                        break
                if result is None:
                    exc = last_exc or RuntimeError("ocr failed")
                    if self._is_fatal_ocr_error(exc):
                        raise exc
                    warnings.append({"code": "TENDER_OCR_PAGE_FAILED",
                                     "physical_page_no": page_no,
                                     "error_code": str(getattr(exc, "code", type(exc).__name__))})
                    continue
                ocr_stats["calls"] = int(ocr_stats["calls"]) + 1
                ocr_stats["pages"] = int(ocr_stats["pages"]) + 1
                log_id = str(getattr(getattr(result, "invocation", None), "log_id", "") or "")
                if log_id:
                    ocr_stats["log_ids"].append(log_id)
                text = str(getattr(result.value, "text", "") or "").strip()
                if len(text) < 8:
                    continue
                unit_id = f"OCR-{page_no:04d}-{uuid4().hex[:8]}"
                ocr_stats["entries"].append({
                    "unit_id": unit_id, "page_no": page_no,
                    "model_id": str(getattr(plan, "model_id", "") or ""),
                    "text": text, "audit_id": log_id,
                })
                units.append(ParsedUnit(
                    page_or_section=f"第{page_no}页", raw_text=text,
                    ordinal=len(units) + 1,
                    meta={"needs_ocr": False, "ocr": True, "page_no": page_no,
                          "ocr_unit_id": unit_id, "ocr_audit_id": log_id,
                          "ocr_model_id": str(getattr(plan, "model_id", "") or ""),
                          "has_stamp_or_signature": bool(
                              getattr(result.value, "has_stamp_or_signature", False))},
                ))
        except Exception as exc:
            if self._is_fatal_ocr_error(exc):
                raise
            warnings.append({"code": "TENDER_OCR_PAGE_FAILED",
                             "physical_page_no": 0,
                             "error_code": str(getattr(exc, "code", type(exc).__name__))})
        ocr_stats["units"] = len(units)
        return units, warnings, ocr_stats
    def _prepare_ingest_inputs(
        self,
        scope: Scope,
        actor: ActorContext,
        *,
        filename: str,
        data: bytes,
        kind: str,
        expected_baseline_revision: int,
        operation_key: str,
        request: dict[str, Any],
        allow_rule_fallback: bool,
        companion: tuple[str, bytes] | None,
        limits: dict[str, int] | None,
        hard_deadline: float,
        assert_active: Callable[[], None] | None,
    ) -> dict[str, Any]:
        current_timeline: dict[str, Any] = {}
        current_terms: list[Any] = []
        with self.repo.transaction(scope, actor) as (_init_paths, init_conn, _init_repo):
            previous = self.repo.idempotent(init_conn, scope, actor, "tender.ingest", operation_key, request)
            if previous:
                return {"idempotent_receipt": previous}
            state = self.repo.state(init_conn, scope)
            if expected_baseline_revision != int(state["baseline_revision"]):
                raise StaleRevisionError(
                    "招标基线已更新，请刷新后再上传",
                    details={"current_revision": int(state["baseline_revision"])},
                )
            initial_baseline = int(state["baseline_revision"])
            effective_limits = limits or self.core.settings.hard_limits()
            if kind == "addendum":
                current_timeline = self._timeline(init_conn, scope, initial_baseline)
                current_terms = init_conn.execute(
                    "SELECT req_id,clause_label,title,source_quote FROM v11_requirements "
                    "WHERE project_id=? AND lot_id=? AND is_current=1 ORDER BY req_id",
                    (scope.project_id, scope.lot_id),
                ).fetchall()

        self._assert_tender_live(assert_active, hard_deadline)
        parsed = self.core.parser.parse(
            filename, data, isolate=True, sanitize_active_content=True,
            max_bytes=effective_limits["large_upload_bytes"],
            max_expanded_bytes=effective_limits["expanded_bytes"],
            deadline_monotonic=hard_deadline,
        )
        suffix = Path(filename).suffix.lower()
        blocking = [issue for issue in parsed.issues if issue.blocking]
        unreadable_pdf = False
        if blocking:
            if time.monotonic() >= hard_deadline:
                raise _tender_error(
                    "TENDER_DEADLINE_EXCEEDED",
                    "拆标处理总时长超出截止时间，请重试或缩小文件范围",
                    field="file",
                    details={"reason": "deadline_exceeded"},
                )
            if (suffix == ".pdf" and not parsed.units
                    and all(issue.code == "UNREADABLE_TEXT" for issue in blocking)):
                unreadable_pdf = True
            elif not parsed.units and any(issue.code == "UNREADABLE_TEXT" for issue in blocking):
                raise _tender_error(
                    "TENDER_EMPTY_BODY",
                    "未找到可读正文。检查内容、另存可读 Word/PDF，或对扫描件先做文字识别。",
                    details={"reason": "unreadable_body"},
                )
            else:
                raise InvalidInputError(blocking[0].detail, field="file")
        scanned_units = [unit for unit in parsed.units
                         if isinstance(getattr(unit, "meta", None), dict)
                         and getattr(unit, "meta", {}).get("needs_ocr")]
        empty_reason = self._empty_reason_from_parse(parsed)
        ocr_warnings: list[dict[str, Any]] = []
        ocr_stats: dict[str, Any] = {"calls": 0, "pages": 0, "units": 0, "log_ids": [],
                                     "entries": []}
        needs_tender_ocr = suffix == ".pdf" and _needs_pdf_vision_ocr(parsed, data, unreadable_pdf)
        if needs_tender_ocr and _windows_ocr_platform_blocked(scanned_units, parsed.units):
            raise _tender_error(
                "TENDER_EMPTY_BODY",
                "未找到可读正文。当前 Windows 平台暂不支持扫描件视觉识别（隔离栅格化不可用），请提供可复制文本的 PDF/Word 或先在本机完成 OCR 后另存可读文件。",
                details={"empty_reason": "scanned_body", "ocr_mode": "unsupported_platform",
                         "ocr_reason_code": "OCR_PLATFORM_UNAVAILABLE"},
                )
        if needs_tender_ocr:
            try:
                ocr_plan = self.core.settings.ocr_plan(purpose="tender_ocr")
            except Exception:
                ocr_plan = None
            authorized = bool(ocr_plan is not None
                              and getattr(ocr_plan, "mode", "") == "vision_model"
                              and getattr(ocr_plan, "authorized", False))
            if authorized:
                ocr_units, ocr_warnings, ocr_stats = self._ocr_scanned_pdf(
                    scope=scope, actor=actor, data=data, operation_key=operation_key,
                    context_task_id=operation_key, plan=ocr_plan, hard_deadline=hard_deadline,
                    kind=kind,
                )
                if ocr_units:
                    parsed.units = [unit for unit in parsed.units if unit not in scanned_units] + ocr_units
                    parsed.units.sort(key=lambda u: int((getattr(u, "meta", None) or {}).get("page_no")
                                                        or _page_number(getattr(u, "page_or_section", None)) or 0))
                if not ocr_units and not parsed.units:
                    raise _tender_error(
                        "TENDER_EMPTY_BODY",
                        "扫描件视觉识别未得到有效正文，请检查授权/原件清晰度后重试。",
                        details={"empty_reason": "scanned_body", "ocr_mode": "vision_model",
                                 "ocr_reason_code": "OCR_EMPTY_TEXT",
                                 "ocr_calls": int(ocr_stats.get("calls") or 0),
                                 "ocr_log_ids": list(ocr_stats.get("log_ids") or [])},
                    )
            elif not parsed.units:
                raise _tender_error(
                    "TENDER_EMPTY_BODY",
                    "未找到可读正文。扫描件需在设置中心启用视觉 OCR 并完成授权。",
                    details={"empty_reason": "scanned_body",
                             "ocr_mode": getattr(ocr_plan, "mode", "disabled"),
                             "ocr_reason_code": getattr(ocr_plan, "reason_code", "VISION_NOT_CONFIGURED")},
                )
            elif parsed.units:
                ocr_warnings.append({
                    "code": "SCANNED_PAGES_SKIPPED_OCR_UNAVAILABLE",
                    "scanned_unit_count": len(scanned_units),
                    "ocr_mode": getattr(ocr_plan, "mode", "disabled"),
                    "ocr_reason_code": getattr(ocr_plan, "reason_code", "VISION_NOT_CONFIGURED"),
                })
        if not parsed.units and not allow_rule_fallback:
            raise _tender_error(
                "TENDER_EMPTY_BODY",
                "未找到可读正文。检查内容、另存可读 Word/PDF，或对扫描件先做文字识别。",
                details={"reason": empty_reason, "unit_count": 0, "total_chars": 0},
            )

        prefiltered_units = _filter_toc_and_composition_clusters(list(parsed.units))
        analysis_units, cleaning_stats = _clean_units(prefiltered_units)
        analysis_units = _filter_toc_and_composition_clusters(analysis_units)
        if suffix == ".pdf":
            analysis_units = _strip_pdf_running_headers_footers(analysis_units)
        cast(dict[str, Any], cleaning_stats)["ocr_warnings"] = list(ocr_warnings)
        ocr_summary = {key: value for key, value in ocr_stats.items()
                       if key not in {"log_ids", "entries"}}
        ocr_summary["ocr_calls"] = int(ocr_stats.get("calls") or 0)
        ocr_summary["ocr_log_ids"] = list(ocr_stats.get("log_ids") or [])
        cast(dict[str, Any], cleaning_stats)["tender_ocr"] = ocr_summary
        cast(dict[str, Any], cleaning_stats)["ocr_calls"] = ocr_summary["ocr_calls"]
        cast(dict[str, Any], cleaning_stats)["ocr_log_ids"] = ocr_summary["ocr_log_ids"]
        cast(dict[str, Any], cleaning_stats)["ocr_entries"] = list(
            ocr_stats.get("entries") or [])
        cast(dict[str, Any], cleaning_stats)["tender_ocr_log_ids"] = list(
            ocr_stats.get("log_ids") or [])
        is_proc_word = (
            kind == "procurement"
            and Path(str(getattr(parsed, "filename", "") or filename or "")).suffix.lower() in {".doc", ".docx"}
        )
        chapters = _build_chapter_map(analysis_units, procurement_word=is_proc_word)
        cleaning_stats["chapter_count"] = len(chapters)
        cleaning_stats["companion_cells_merged"] = self._merge_companion(
            analysis_units, companion, deadline_monotonic=hard_deadline,
        )
        _apply_chapter_substantive_guards(chapters, analysis_units)
        precomputed_companion_warnings = (
            self._compute_companion_warnings(
                companion,
                "\n".join(unit.raw_text for unit in parsed.units),
                deadline_monotonic=hard_deadline,
            )
            if companion is not None else []
        )
        extraction_units = [
            unit for unit in analysis_units
            if getattr(unit, "chapter_classification", None) != "template_skip"
        ]
        rule_units = (
            [unit for unit in _physical_line_units(extraction_units) if self._substantive_unit(unit)]
            if (allow_rule_fallback and kind == "procurement") else []
        )
        addendum_units = (
            [unit for unit in _physical_line_units(analysis_units) if self._substantive_unit(unit)]
            if kind == "addendum" else []
        )
        if rule_units:
            cleaning_stats["generic_requirements"] = len(rule_units)
        addendum_context = ""
        if kind == "addendum":
            addendum_text = "\n".join(unit.raw_text for unit in (addendum_units or analysis_units))
            addendum_context = _addendum_context(current_terms, addendum_text, current_timeline)
        return {
            "idempotent_receipt": None,
            "parsed": parsed,
            "analysis_units": analysis_units,
            "cleaning_stats": cleaning_stats,
            "chapters": chapters,
            "precomputed_companion_warnings": precomputed_companion_warnings,
            "extraction_units": extraction_units,
            "rule_units": rule_units,
            "addendum_units": addendum_units,
            "addendum_context": addendum_context,
        }
    def _run_chapter_map_stage(
        self,
        scope: Scope,
        actor: ActorContext,
        *,
        operation_key: str,
        context_task_id: str,
        kind: str = "procurement",
        is_pdf_doc: bool,
        parsed: Any,
        analysis_units: list[Any],
        chapters: list[dict[str, Any]],
        extraction_units: list[Any],
        effective_cfg_cap: int,
        spent_calls: int,
        hard_deadline: float,
        assert_active: Callable[[], None] | None,
        before_attempt: Callable[[int], None] | None,
    ) -> dict[str, Any]:
        from core.errors import DomainError
        from core.services.workbench.llm_client import (
            CallContext, ChatMessage, InvocationBudget, WorkbenchLLMError,
        )
        from core.services.workbench.review_graph import ReviewEpochLost

        if not extraction_units or not any(
            str(getattr(unit, "raw_text", "") or "").strip() for unit in extraction_units
        ):
            kept_c, skip_c = self._chapter_counts(chapters)
            raise _tender_error(
                "TENDER_EMPTY_BODY",
                "未找到可读正文。检查内容、另存可读 Word/PDF，或对扫描件先做文字识别。",
                details={"reason": self._empty_reason_from_parse(parsed), "kept_chapters": kept_c,
                         "skipped_chapters": skip_c, "unit_count": 0, "total_chars": 0},
            )
        probe_gen = (
            _iter_pdf_physical_units(extraction_units)
            if is_pdf_doc else _pkg_attr("_iter_physical_line_units")(extraction_units, max_chunk_chars=None)
        )
        try:
            first_unit = next(probe_gen, None)
        finally:
            close = getattr(probe_gen, "close", None)
            if callable(close):
                close()
        if first_unit is None:
            kept_c, skip_c = self._chapter_counts(chapters)
            raise _tender_error(
                "TENDER_EMPTY_BODY",
                "未找到可读正文。检查内容、另存可读 Word/PDF，或对扫描件先做文字识别。",
                details={"reason": self._empty_reason_from_parse(parsed), "kept_chapters": kept_c,
                         "skipped_chapters": skip_c, "unit_count": 0, "total_chars": 0},
            )

        if spent_calls >= effective_cfg_cap:
            raise WorkbenchLLMError(
                "模型调用次数已达上限，请缩小输入后重试",
                code="LLM_CALL_BUDGET_EXCEEDED", retryable=False,
            )

        call_budget = InvocationBudget(1)
        chapter_budget = call_budget.reserve_roots(1)[0]
        try:
            tender_model = self.core.settings.resolve_workbench_model("tender_parse", purpose="regular")
        except Exception:
            if getattr(self.core.workbench.llm.chat_json_sync, "__self__", None) is self.core.workbench.llm:
                raise
            tender_model = None

        chapter_text = _render_chapter_map_prompt(chapters, limit=6000)
        chapter_seconds = (
            24.0
            if kind == "procurement" and is_pdf_doc and len(chapter_text) >= 4000
            else 18.0
        )
        sent_chapter_ids = {line.split("|", 1)[0] for line in chapter_text.splitlines() if "|" in line}
        chapter_before_attempt = (
            (lambda cap=effective_cfg_cap: before_attempt(cap))
            if before_attempt is not None else None
        )
        chapter_log_ids: list[str] = []
        try:
            self._assert_tender_live(assert_active, hard_deadline)
            chapter_result = self.core.workbench.llm.chat_json_sync(
                "tender_parse",
                [ChatMessage("system", "只输出严格 JSON，不得编造章节 ID。"),
                 ChatMessage("user", "确认以下章节的三态分类（technical_core/commercial_core/template_skip），"
                                    "只返回 assignments:[{chapter_id,kind}]：\n" + chapter_text)],
                _ChapterMapOut,
                context=CallContext(
                    scope, actor, operation_key, task_id=context_task_id, purpose="regular",
                    thinking="none", task_call_kind="chapter_map",
                    model_override=tender_model, call_budget=chapter_budget,
                    allow_format_retry=False,
                    deadline_monotonic=min(hard_deadline, time.monotonic() + chapter_seconds),
                    before_attempt=chapter_before_attempt,
                    assert_active=lambda: self._assert_tender_live(assert_active, hard_deadline),
                ),
                max_output_tokens=None,
            )
            chapter_log_ids.extend(
                getattr(chapter_result, "attempt_log_ids", ())
                or [chapter_result.invocation.log_id]
            )
            if isinstance(chapter_result.value, _ChapterMapOut):
                by_id = {item["chapter_id"]: item for item in chapters}
                for assignment in chapter_result.value.assignments:
                    if assignment.chapter_id not in sent_chapter_ids:
                        continue
                    target = by_id.get(assignment.chapter_id)
                    if target is not None and assignment.kind in {
                        "technical_core", "commercial_core", "template_skip",
                    }:
                        if not is_pdf_doc and target.get("classification_locked"):
                            continue
                        slice_units = analysis_units[target["ordinal_start"]:target["ordinal_end"] + 1]
                        if assignment.kind == "template_skip" and _chapter_has_substantive_content(
                            target, slice_units
                        ):
                            if target.get("classification") == "template_skip":
                                target["classification"] = "commercial_core"
                            target["classification_source"] = "rule"
                            continue
                        target["classification"] = assignment.kind
                        target["classification_source"] = "llm"
        except Exception as exc:
            chapter_log_ids.extend((getattr(exc, "details", None) or {}).get("invocation_log_ids") or [])
            if isinstance(exc, ReviewEpochLost):
                raise
            if isinstance(exc, DomainError) and exc.code in {"TENDER_DEADLINE_EXCEEDED", "LLM_CALL_BUDGET_EXCEEDED"}:
                exc.details = {**(exc.details or {}), "invocation_log_ids": list(dict.fromkeys(chapter_log_ids))}
                raise
            if time.monotonic() >= hard_deadline:
                raise _tender_error(
                    "TENDER_DEADLINE_EXCEEDED",
                    "拆标处理总时长超出截止时间，请重试或缩小文件范围",
                    field="file",
                    details={"reason": "deadline_exceeded"},
                    logs=chapter_log_ids,
                ) from exc

        by_id = {item["chapter_id"]: item for item in chapters}
        for unit in analysis_units:
            chapter = by_id.get(getattr(unit, "chapter_id", None))
            if chapter is not None:
                unit.chapter_classification = chapter["classification"]
                unit.requirement_domain = (
                    "technical" if chapter["classification"] == "technical_core" else "commercial"
                )
        filtered_extraction = [
            unit for unit in analysis_units
            if getattr(unit, "chapter_classification", None) != "template_skip"
        ]
        return {
            "call_budget": call_budget,
            "tender_model": tender_model,
            "chapter_log_ids": chapter_log_ids,
            "extraction_units": filtered_extraction,
        }
    @staticmethod
    def _seed_modules(conn, scope: Scope, actor: ActorContext) -> None:
        if conn.execute("SELECT 1 FROM document_modules WHERE project_id=? AND lot_id=? LIMIT 1",
                        (scope.project_id, scope.lot_id)).fetchone():
            return
        defaults = [
            ("项目理解与总体方案", "本章说明项目目标、总体架构与实施原则。", "ready"),
            ("技术响应与服务保障", "本章逐项说明技术响应、服务流程与保障措施。", "ready"),
            ("技术偏离表", "本章对应招标条款形成偏离响应。", "editing"),
        ]
        for ordinal, (title, text, state) in enumerate(defaults):
            module_id = new_id("MOD")
            blocks = [
                {"block_id": "BLK-TITLE", "kind": "heading", "text": title, "level": 1,
                 "inline_marks": [], "paragraph_style": "plain"},
                {"block_id": "BLK-0001", "kind": "paragraph", "text": text, "level": None,
                 "inline_marks": [], "paragraph_style": "plain"},
            ]
            if title == "技术响应与服务保障":
                blocks.extend(technical_response_table_blocks())
            conn.execute(
                "INSERT INTO document_modules(project_id,lot_id,module_id,kind,ordinal,current_revision,state,operator,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (scope.project_id, scope.lot_id, module_id, "chapter", ordinal, 1, state, actor.operator, iso()),
            )
            conn.execute(
                """INSERT INTO document_module_revisions(project_id,lot_id,module_id,revision,title,state,
                       source_refs_json,blocks_index_json,operator,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (scope.project_id, scope.lot_id, module_id, 1, title, state, "[]",
                 json_dump(blocks), actor.operator, iso()),
            )

