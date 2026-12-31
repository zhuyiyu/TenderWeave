from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from collections.abc import Iterator
from langgraph.checkpoint.base import BaseCheckpointSaver
from core.models import ActorContext, Scope
from core.services.workbench.repository import json_load
from core.storage.db import ProjectPaths
from .ooxml_extract import _VISUAL_COVERAGE_KEYS, parse_review_document
from .state import ReviewGraphState, _LOGGER, _as_json_dict

@contextmanager
def open_review_saver(paths: ProjectPaths, *, dsn: str | None = None) -> Iterator[object]:
    from core.storage.graph_saver import open_review_checkpointer
    with open_review_checkpointer(paths, dsn=dsn) as saver:
        yield saver

class ReviewEpochLost(RuntimeError):
    pass

@dataclass
class ReviewRuntime:
    service: Any
    scope: Scope
    actor: ActorContext
    report_id: str
    report_revision: int = 1
    owner_epoch: int = 0
    task_id: str | None = None
    quote_cache: dict[str, dict[str, Any]] = field(default_factory=dict)
    _layout_cache: dict[str, list[Any]] = field(default_factory=dict)
    _visual_sha_cache: dict[str, list[Any]] = field(default_factory=dict)

    def _epoch_current(self, conn, *, for_update: bool = False) -> bool:
        if not self.task_id:
            return True
        from core.storage.business import read_workbench_task
        row = read_workbench_task(conn, self.scope, self.task_id, lock=for_update)
        if (row is None or row["state"] != "running" or not row["lease_until"]
                or int(row["owner_epoch"] or 0) != int(self.owner_epoch)):
            return False
        lease = str(row["lease_until"] or "")
        if lease:
            from datetime import datetime as _dt
            try:
                return _dt.fromisoformat(lease.replace("Z", "+00:00")) >= _dt.now().astimezone()
            except ValueError:
                return False
        return True

    def load_text_slices(self) -> list[Any]:
        with self.service.repo.open(self.scope, self.actor) as (_paths, conn, _repo):
            return conn.execute(
                "SELECT * FROM review_run_slices WHERE project_id=? AND lot_id=? AND report_id=? "
                "AND kind='text' ORDER BY ordinal",
                (self.scope.project_id, self.scope.lot_id, self.report_id),
            ).fetchall()

    def slice_complete_result(self, row) -> dict[str, Any] | None:
        if row["state"] != "complete" or not row["result_json"]:
            return None
        try:
            value = _as_json_dict(row["result_json"])
            return value or None
        except Exception:
            return None

    def save_slice_result(self, slice_key: str, *, ordinal: int, start_cp: int, end_cp: int,
                          result: dict[str, Any], invocation_ids: list[str]) -> None:
        import json
        with self.service.repo.transaction(self.scope, self.actor) as (_paths, conn, _repo):
            if not self._epoch_current(conn, for_update=True):
                raise ReviewEpochLost("review task lease epoch changed")
            row = conn.execute(
                "SELECT descriptor_json FROM review_run_slices WHERE project_id=? AND lot_id=? "
                "AND report_id=? AND slice_key=?",
                (self.scope.project_id, self.scope.lot_id, self.report_id, slice_key),
            ).fetchone()
            if row is not None and row["descriptor_json"]:
                descriptor = _as_json_dict(row["descriptor_json"])
                start_cp = int(descriptor.get("start_cp", start_cp))
                end_cp = int(descriptor.get("end_cp", end_cp))
            conn.execute(
                "UPDATE review_run_slices SET state='complete',owner_epoch=?,result_json=?,"
                "invocation_ids_json=?,updated_at=? WHERE project_id=? AND lot_id=? AND report_id=? AND slice_key=?",
                (int(self.owner_epoch), json.dumps(result, ensure_ascii=False),
                 json.dumps(invocation_ids, ensure_ascii=False),
                 datetime.now().astimezone().isoformat(timespec="milliseconds"),
                 self.scope.project_id, self.scope.lot_id, self.report_id, slice_key),
            )
            slices = conn.execute(
                "SELECT state,descriptor_json,result_json FROM review_run_slices WHERE project_id=? AND lot_id=? "
                "AND report_id=? ORDER BY ordinal",
                (self.scope.project_id, self.scope.lot_id, self.report_id),
            ).fetchall()
            completed = sum(1 for item in slices if item["state"] == "complete")
            covered = sum(int(_as_json_dict(item["descriptor_json"]).get("chars", 0) or 0)
                          for item in slices if item["state"] == "complete")
            total = sum(int(_as_json_dict(item["descriptor_json"]).get("chars", 0) or 0)
                        for item in slices)
            coverage: dict[str, Any] = {"completed_slices": completed,
                        "total_slices": len(slices),
                        "covered_slices": completed,
                        "covered_chars": covered, "total_chars": total,
                        "visual_checked": 0, "visual_total": 0,
                        "reused_slices": sum(
                            1 for item in slices
                            if item["state"] == "complete"
                            and bool(_as_json_dict(item["result_json"]).get("_cache_hit"))
                        ),
                        "evaluated_slices": 0}
            existing_coverage = conn.execute(
                "SELECT coverage_json FROM compliance_runs WHERE project_id=? AND lot_id=? "
                "AND report_id=? AND revision=?",
                (self.scope.project_id, self.scope.lot_id, self.report_id, self.report_revision),
            ).fetchone()
            previous_coverage = (_as_json_dict(existing_coverage["coverage_json"])
                                 if existing_coverage is not None else {})
            for key in _VISUAL_COVERAGE_KEYS:
                if key in previous_coverage:
                    coverage[key] = previous_coverage[key]
            if "visual_invocation_ids" in previous_coverage and "visual_log_ids" not in coverage:
                coverage["visual_log_ids"] = list(
                    previous_coverage.get("visual_invocation_ids") or [])
            coverage["evaluated_slices"] = completed - int(coverage["reused_slices"])
            conn.execute(
                "UPDATE compliance_runs SET coverage_json=?,updated_at=? WHERE project_id=? AND lot_id=? "
                "AND report_id=? AND revision=?",
                (json.dumps(coverage, ensure_ascii=False),
                 datetime.now().astimezone().isoformat(timespec="milliseconds"),
                 self.scope.project_id, self.scope.lot_id, self.report_id, self.report_revision),
            )
            if self.task_id:
                task = conn.execute(
                    "SELECT revision,progress_json FROM workbench_tasks WHERE project_id=? AND lot_id=? AND task_id=?",
                    (self.scope.project_id, self.scope.lot_id, self.task_id),
                ).fetchone()
                if task is not None:
                    progress = json.loads(task["progress_json"] or "{}")
                    percent = max(int(progress.get("percent", 0) or 0),
                                  int(round(25 + 65 * completed / max(1, len(slices)))))
                    progress.update({"completed_slices": max(completed, int(progress.get("completed_slices", 0) or 0)),
                                     "total_slices": max(len(slices), int(progress.get("total_slices", 0) or 0)),
                                     "covered_slices": completed,
                                     "covered_chars": covered, "total_chars": total,
                                     "percent": percent, "progress_pct": percent,
                                     "message": f"正在审阅全本（已完成 {completed}/{len(slices)} 片）"})
                    from core.services.workbench.repository import iso, json_dump
                    now = iso()
                    revision = int(task["revision"]) + 1
                    changed = conn.execute(
                        "UPDATE workbench_tasks SET revision=?,progress_json=?,updated_at=? "
                        "WHERE project_id=? AND lot_id=? AND task_id=? AND state='running' "
                        "AND revision=? AND owner_epoch=? AND lease_until>=?",
                        (revision, json_dump(progress), now, self.scope.project_id, self.scope.lot_id,
                         self.task_id, int(task["revision"]), int(self.owner_epoch), now),
                    )
                    if changed.rowcount != 1:
                        raise ReviewEpochLost("review task lease expired during slice publish")
                    conn.execute(
                        "INSERT INTO workbench_task_events(project_id,lot_id,task_id,event_id,revision,"
                        "event_type,state,payload_json,occurred_at) VALUES(?,?,?,?,?,?,?,?,?)",
                        (self.scope.project_id, self.scope.lot_id, self.task_id,
                         f"{self.task_id}-event-{revision}", revision, "progress", "running",
                         json_dump(progress), now),
                    )

    def persist_visual_coverage(self, counters: dict[str, Any]) -> None:
        """Merge visual/embedded-image counters into ``coverage_json`` atomically."""
        import json
        with self.service.repo.transaction(self.scope, self.actor) as (_paths, conn, _repo):
            if not self._epoch_current(conn, for_update=True):
                raise ReviewEpochLost("review task lease epoch changed")
            row = conn.execute(
                "SELECT coverage_json FROM compliance_runs WHERE project_id=? AND lot_id=? "
                "AND report_id=? AND revision=?",
                (self.scope.project_id, self.scope.lot_id, self.report_id, self.report_revision),
            ).fetchone()
            coverage = _as_json_dict(row["coverage_json"]) if row is not None else {}
            for key in _VISUAL_COVERAGE_KEYS:
                if key in counters:
                    coverage[key] = counters[key]
            if "visual_invocation_ids" in coverage:
                coverage["visual_log_ids"] = list(coverage.get("visual_invocation_ids") or [])
            conn.execute(
                "UPDATE compliance_runs SET coverage_json=?,updated_at=? WHERE project_id=? AND lot_id=? "
                "AND report_id=? AND revision=?",
                (json.dumps(coverage, ensure_ascii=False),
                 datetime.now().astimezone().isoformat(timespec="milliseconds"),
                 self.scope.project_id, self.scope.lot_id, self.report_id, self.report_revision),
            )

    def persist_visual_image_extracts(self, extracts: list[dict[str, Any]], *,
                                      invocation_ids: list[str] | None = None) -> bool:
        """Store OCR readings as derived ``source_units`` and refresh scoped RAG."""
        import json

        from core.services.context_assembly import EMBEDDED_OCR_TEXT_PREFIX

        def _meta_column(conn) -> bool:
            backend = type(conn).__module__.split(".", 1)[0]
            try:
                if backend in {"psycopg", "psycopg2"}:
                    row = conn.execute(
                        "SELECT 1 FROM information_schema.columns WHERE table_schema='gaw_business' "
                        "AND table_name='source_units' AND column_name='meta_json'"
                    ).fetchone()
                    return row is not None
                rows = conn.execute("PRAGMA table_info(source_units)").fetchall()
            except Exception:
                return False
            return any(len(row) > 1 and str(row[1]) == "meta_json" for row in rows)

        def _ocr_text(extract: dict[str, Any]) -> str:
            seal = extract.get("has_official_seal")
            seal_label = ("已见公章" if seal else "未见公章" if seal is False else "未确认")
            lines = [
                f"{EMBEDDED_OCR_TEXT_PREFIX} section={extract.get('section_path') or ''} "
                f"sha={str(extract.get('image_sha256') or '')[:12]}",
                f"类型：{extract.get('document_kind') or 'embedded_image'}",
                f"出具主体：{extract.get('issuer_entity') or '未识别'}｜公章：{seal_label}"
                f"｜日期：{extract.get('issue_date') or '未识别'}"
                f"｜可读性：{extract.get('readability') or 'clear'}",
                f"正文要点：{str(extract.get('summary_text') or '')[:600]}",
            ]
            return "\n".join(lines)

        inserted = 0
        with self.service.repo.transaction(self.scope, self.actor) as (_paths, conn, _repo):
            if not self._epoch_current(conn, for_update=True):
                raise ReviewEpochLost("review task lease epoch changed")
            has_meta = _meta_column(conn)
            for extract in extracts:
                source_doc_id = str(extract.get("source_doc_id") or "")
                if not source_doc_id:
                    continue
                raw_text = _ocr_text(extract)
                image_sha = str(extract.get("image_sha256") or "")
                # Idempotent by (source_doc_id, image_sha256): re-running a
                # vision pass must not append duplicate OCR units.
                existing = conn.execute(
                    "SELECT raw_text FROM source_units WHERE project_id=? AND lot_id=? "
                    "AND source_doc_id=? AND instr(raw_text, ?) = 1",
                    (self.scope.project_id, self.scope.lot_id, source_doc_id,
                     EMBEDDED_OCR_TEXT_PREFIX),
                ).fetchall()
                if any(image_sha and f"sha={image_sha[:12]}" in str(row["raw_text"] or "")
                       for row in existing):
                    continue
                duplicate = conn.execute(
                    "SELECT 1 FROM source_units WHERE project_id=? AND lot_id=? AND source_doc_id=? "
                    "AND raw_text=? LIMIT 1",
                    (self.scope.project_id, self.scope.lot_id, source_doc_id, raw_text),
                ).fetchone()
                if duplicate is not None:
                    continue
                row = conn.execute(
                    "SELECT COALESCE(MAX(ordinal),0) AS max_ordinal FROM source_units "
                    "WHERE project_id=? AND lot_id=? AND source_doc_id=?",
                    (self.scope.project_id, self.scope.lot_id, source_doc_id),
                ).fetchone()
                ordinal = int(row["max_ordinal"] or 0) + 1
                page_or_section = (f"{extract.get('section_path') or '内嵌图'}"
                                   f"（image{extract.get('image_index') or ''}）")[:120]
                meta = {
                    "unit_kind": "embedded_image_ocr",
                    "image_sha256": extract.get("image_sha256"),
                    "image_index": extract.get("image_index"),
                    "visual_invocation_ids": list(invocation_ids or []),
                    "source_document_kind": extract.get("document_kind"),
                }
                if has_meta:
                    conn.execute(
                        """INSERT INTO source_units(project_id,lot_id,source_doc_id,page_or_section,
                               ordinal,raw_text,search_text,meta_json) VALUES(?,?,?,?,?,?,?,?)""",
                        (self.scope.project_id, self.scope.lot_id, source_doc_id, page_or_section,
                         ordinal, raw_text, raw_text, json.dumps(meta, ensure_ascii=False)),
                    )
                else:
                    conn.execute(
                        """INSERT INTO source_units(project_id,lot_id,source_doc_id,page_or_section,
                               ordinal,raw_text,search_text) VALUES(?,?,?,?,?,?,?)""",
                        (self.scope.project_id, self.scope.lot_id, source_doc_id, page_or_section,
                         ordinal, raw_text, raw_text),
                    )
                inserted += 1
            if not inserted:
                return False
            try:
                from core.services.workbench.rag_sync import (
                    resolve_inline_chunker_settings, sync_workbench_rag_index_inline,
                )

                chunk_target, chunk_overlap = resolve_inline_chunker_settings(
                    getattr(self.service.core, "settings", None))
                sync_workbench_rag_index_inline(
                    conn, self.scope, chunk_target_chars=chunk_target,
                    chunk_overlap_percent=chunk_overlap,
                    operation_id=f"review:{self.report_id}:visual:rag",
                )
            except Exception as exc:
                _LOGGER.warning("visual_rag_inline_failed %s", type(exc).__name__)
        return bool(inserted)

    def lease_current(self) -> bool:
        with self.service.repo.open(self.scope, self.actor) as (_paths, conn, _repo):
            return self._epoch_current(conn)

    @contextmanager
    def checkpoint_write_guard(self) -> Iterator[None]:
        """Hold the task lease lock while writing the separate checkpoint store."""
        if not self.task_id:
            yield
            return
        from core.services.workbench.repository import iso, iso_add_seconds
        with self.service.repo.transaction(self.scope, self.actor) as (_paths, conn, _repo):
            if not self._epoch_current(conn, for_update=True):
                raise ReviewEpochLost("review task lease epoch changed before checkpoint write")
            now = iso()
            changed = conn.execute(
                "UPDATE workbench_tasks SET lease_until=? WHERE project_id=? AND lot_id=? AND task_id=? "
                "AND state='running' AND owner_epoch=? AND lease_until>=?",
                (iso_add_seconds(300), self.scope.project_id, self.scope.lot_id, self.task_id,
                 int(self.owner_epoch), now),
            )
            if changed.rowcount != 1:
                raise ReviewEpochLost("review task lease expired before checkpoint write")
            yield

    def fail_slice(self, slice_key: str, error_code: str, label: str) -> dict[str, Any]:
        import json
        with self.service.repo.transaction(self.scope, self.actor) as (_paths, conn, _repo):
            if not self._epoch_current(conn, for_update=True):
                raise ReviewEpochLost("review task lease epoch changed")
            conn.execute(
                "UPDATE review_run_slices SET state='unverified',owner_epoch=?,error_code=?,updated_at=? "
                "WHERE project_id=? AND lot_id=? AND report_id=? AND slice_key=?",
                (int(self.owner_epoch), error_code,
                 datetime.now().astimezone().isoformat(timespec="milliseconds"),
                 self.scope.project_id, self.scope.lot_id, self.report_id, slice_key),
            )
            descriptor_row = conn.execute(
                "SELECT descriptor_json FROM review_run_slices WHERE project_id=? AND lot_id=? "
                "AND report_id=? AND slice_key=?",
                (self.scope.project_id, self.scope.lot_id, self.report_id, slice_key),
            ).fetchone()
            descriptor = _as_json_dict(descriptor_row["descriptor_json"]) if descriptor_row else {}
            existing_report = conn.execute(
                "SELECT unverified_scope_json FROM compliance_runs WHERE project_id=? AND lot_id=? "
                "AND report_id=? AND revision=?",
                (self.scope.project_id, self.scope.lot_id, self.report_id, self.report_revision),
            ).fetchone()
            existing_scope = json.loads(existing_report["unverified_scope_json"] or "[]") if existing_report else []
            start_cp = descriptor.get("start_cp")
            end_cp = descriptor.get("end_cp")
            scope_label = label
            if start_cp is not None or end_cp is not None:
                scope_label = f"{label}（字符 {start_cp}-{end_cp}）"
            detail = {"scope_key": slice_key, "label": scope_label, "reason_code": error_code}
            existing_scope = [item for item in existing_scope
                              if not isinstance(item, dict) or item.get("scope_key") != slice_key]
            existing_scope.append(detail)
            conn.execute(
                "UPDATE compliance_runs SET unverified_scope_json=?,updated_at=? WHERE project_id=? AND lot_id=? "
                "AND report_id=? AND revision=?",
                (json.dumps(existing_scope, ensure_ascii=False),
                 datetime.now().astimezone().isoformat(timespec="milliseconds"),
                 self.scope.project_id, self.scope.lot_id, self.report_id, self.report_revision),
            )
            return detail

    def remember_candidate_quotes(self, candidate: dict[str, Any]) -> None:
        finding_id = str(candidate.get("finding_id") or "")
        if not finding_id:
            return
        technical = candidate.get("technical_detail") or {}
        cached = dict(self.quote_cache.get(finding_id) or {})
        tender_quote = candidate.get("tender_quote") or technical.get("tender_quote")
        bid_quote = (candidate.get("bid_quote") or technical.get("commitment_quote")
                     or technical.get("bid_quote"))
        if tender_quote:
            cached["tender_quote"] = tender_quote
        if bid_quote:
            cached["bid_quote"] = bid_quote
        if technical.get("rule") in {"PROBE_C_SUBJECT_PROJECT", "PROBE_D_EMPTY_CHAPTER", "PROBE_E_PEOPLE_FORMAT"}:
            details = {key: value for key, value in technical.items() if key != "rule"}
            if details:
                cached["probe_details"] = details
        refs = candidate.get("evidence_refs") or []
        if isinstance(refs, list) and any(isinstance(ref, dict) and ref.get("source_quote") for ref in refs):
            cached["evidence_quotes"] = [
                {"preview_id": ref.get("preview_id"), "page": ref.get("page"),
                 "source_quote": ref.get("source_quote")}
                if isinstance(ref, dict) else None for ref in refs
            ]
        if cached:
            try:
                import json
                with self.service.repo.transaction(self.scope, self.actor) as (_paths, conn, _repo):
                    if not self._epoch_current(conn, for_update=True):
                        raise ReviewEpochLost("review task lease epoch changed")
                    conn.execute(
                        """INSERT INTO review_quote_cache(project_id,lot_id,report_id,finding_id,
                               quote_json,updated_at) VALUES(?,?,?,?,?,?)
                           ON CONFLICT(project_id,lot_id,report_id,finding_id) DO UPDATE SET
                               quote_json=excluded.quote_json,updated_at=excluded.updated_at""",
                        (self.scope.project_id, self.scope.lot_id, self.report_id, finding_id,
                         json.dumps(cached, ensure_ascii=False, sort_keys=True),
                         datetime.now().astimezone().isoformat(timespec="milliseconds")),
                    )
                self.quote_cache[finding_id] = cached
            except ReviewEpochLost:
                raise
            except Exception:
                # Quote persistence is an optional resume accelerator; the
                # in-memory cache remains authoritative for this run.
                self.quote_cache[finding_id] = cached
                return

    def load_quote_cache(self) -> dict[str, dict[str, Any]]:
        import json
        try:
            with self.service.repo.open(self.scope, self.actor) as (_paths, conn, _repo):
                rows = conn.execute(
                    "SELECT finding_id,quote_json FROM review_quote_cache "
                    "WHERE project_id=? AND lot_id=? AND report_id=?",
                    (self.scope.project_id, self.scope.lot_id, self.report_id),
                ).fetchall()
            return {str(row["finding_id"]): json.loads(row["quote_json"] or "{}")
                    for row in rows if row["quote_json"]}
        except Exception:
            return {}

    def candidate_quotes(self, candidate: dict[str, Any]) -> tuple[str, str]:
        finding_id = str(candidate.get("finding_id") or "")
        cached = self.quote_cache.get(finding_id) or {}
        technical = candidate.get("technical_detail") or {}
        return (str(cached.get("tender_quote") or candidate.get("tender_quote")
                   or technical.get("tender_quote") or candidate.get("source_quote") or ""),
                str(cached.get("bid_quote") or candidate.get("bid_quote")
                   or technical.get("commitment_quote") or technical.get("bid_quote") or ""))

    def rehydrate_report(self, report: dict[str, Any]) -> dict[str, Any]:
        result = dict(report)
        findings = []
        for finding in result.get("findings") or []:
            item = dict(finding)
            finding_id = str(item.get("finding_id") or "")
            quote = self.quote_cache.get(finding_id) or {}
            if isinstance(quote.get("probe_details"), dict):
                item["technical_detail"] = {**(item.get("technical_detail") or {}), **quote["probe_details"]}
            elif isinstance(quote.get("probe_fields"), dict):
                item["technical_detail"] = {**(item.get("technical_detail") or {}), "fields": quote["probe_fields"]}
            anchors = {"tender": [], "bid": []}
            for side in ("tender", "bid"):
                for anchor in item.get(f"{side}_anchors") or []:
                    restored = dict(anchor)
                    quote_text = quote.get(f"{side}_quote")
                    if quote_text:
                        restored["source_quote"] = str(quote_text)[:1000]
                    anchors[side].append(restored)
            item["tender_anchors"] = anchors["tender"]
            item["bid_anchors"] = anchors["bid"]
            restored_refs = []
            cached_refs = quote.get("evidence_quotes") or []
            for index, ref in enumerate(item.get("evidence_refs") or []):
                if not isinstance(ref, dict):
                    restored_refs.append(ref)
                    continue
                restored = dict(ref)
                cached_ref = cached_refs[index] if index < len(cached_refs) else None
                if (isinstance(cached_ref, dict) and cached_ref.get("preview_id") == restored.get("preview_id")
                        and cached_ref.get("page") in {None, restored.get("page")}
                        and cached_ref.get("source_quote")):
                    restored["source_quote"] = str(cached_ref["source_quote"])[:1000]
                for side in ("tender", "bid"):
                    if any(anchor.get("preview_id") == restored.get("preview_id")
                           and anchor.get("page") == restored.get("page") for anchor in anchors[side]):
                        if not restored.get("source_quote") and quote.get(f"{side}_quote"):
                            restored["source_quote"] = str(quote[f"{side}_quote"])[:1000]
                        break
                restored_refs.append(restored)
            item["evidence_refs"] = restored_refs
            findings.append(item)
        result["findings"] = findings
        return result

    def units(self, source_doc_id: str) -> list[tuple[str, str]]:
        with self.service.repo.open(self.scope, self.actor) as (_paths, conn, _repo):
            rows = conn.execute(
                "SELECT page_or_section,raw_text FROM source_units WHERE project_id=? AND lot_id=? "
                "AND source_doc_id=? ORDER BY ordinal",
                (self.scope.project_id, self.scope.lot_id, source_doc_id),
            ).fetchall()
        return [(str(row["page_or_section"]), str(row["raw_text"])) for row in rows]

    def preview(self, source_doc_id: str) -> str | None:
        with self.service.repo.open(self.scope, self.actor) as (_paths, conn, _repo):
            row = conn.execute(
                "SELECT preview_id FROM document_previews WHERE project_id=? AND lot_id=? AND source_doc_id=? "
                "ORDER BY source_version DESC LIMIT 1",
                (self.scope.project_id, self.scope.lot_id, source_doc_id),
            ).fetchone()
            if row is not None:
                return str(row["preview_id"])
            # A registered source without its own preview may still be
            # locatable through the project's baseline preview; keep a real
            # preview id rather than dropping the anchor entirely.
            fallback = conn.execute(
                "SELECT preview_id FROM document_previews WHERE project_id=? AND lot_id=? "
                "ORDER BY created_at DESC LIMIT 1",
                (self.scope.project_id, self.scope.lot_id),
            ).fetchone()
        return str(fallback["preview_id"]) if fallback is not None else None

    def preview_layout(self, preview_id: str) -> list[Any]:
        if preview_id in self._layout_cache:
            return self._layout_cache[preview_id]
        words: list[Any] = []
        try:
            with self.service.repo.open(self.scope, self.actor) as (_paths, conn, _repo):
                row = conn.execute(
                    "SELECT pdf_artifact_id FROM document_previews WHERE project_id=? AND lot_id=? "
                    "AND preview_id=? LIMIT 1",
                    (self.scope.project_id, self.scope.lot_id, preview_id),
                ).fetchone()
            if row is not None and row["pdf_artifact_id"]:
                from core.grounding.pdf_bbox import parse_pdf_layout
                pdf = self.service.core.artifacts.read_artifact(
                    self.scope, str(row["pdf_artifact_id"]), self.actor)
                words = parse_pdf_layout(pdf)
        except Exception:
            words = []
        self._layout_cache[preview_id] = words
        return words

    def load_target_documents(self, target_files: list[dict[str, Any]], *,
                              baseline_revision: int | None = None) -> list[dict[str, Any]]:
        """Load bounded document text into node-local memory, never graph state."""
        from core.services.document.outline_state import read_registered_source_bytes
        loaded: list[dict[str, Any]] = []
        with self.service.repo.open(self.scope, self.actor) as (paths, conn, _repo):
            for target in target_files:
                item = dict(target)
                source_ref = item.get("source_ref") or {}
                source_doc_id = str(source_ref.get("source_doc_id") or item.get("source_doc_id") or "")
                text = str(item.get("text") or "")
                clues = dict(item.get("clues") or {"ooxml": False})
                if source_doc_id and not text:
                    units = conn.execute(
                        "SELECT raw_text FROM source_units WHERE project_id=? AND lot_id=? "
                        "AND source_doc_id=? ORDER BY ordinal",
                        (self.scope.project_id, self.scope.lot_id, source_doc_id),
                    ).fetchall()
                    text = "\n".join(str(unit["raw_text"]) for unit in units)
                    try:
                        original = read_registered_source_bytes(conn, paths, self.scope, source_doc_id)
                    except Exception:
                        original = None
                    if original:
                        parsed_text, parsed_clues = parse_review_document(original)
                        clues = parsed_clues
                        if parsed_text:
                            text = parsed_text
                elif item.get("assembly") and not text:
                    assembly = item["assembly"]
                    members = conn.execute(
                        "SELECT module_id,module_revision FROM assembly_version_members "
                        "WHERE project_id=? AND lot_id=? AND assembly_id=? AND revision=? ORDER BY ordinal",
                        (self.scope.project_id, self.scope.lot_id,
                         assembly.get("assembly_id"), assembly.get("revision")),
                    ).fetchall()
                    blocks = []
                    for member in members:
                        editor = conn.execute(
                            "SELECT blocks_json FROM editor_documents WHERE project_id=? AND lot_id=? "
                            "AND target_kind='module' AND target_id=? AND revision=? LIMIT 1",
                            (self.scope.project_id, self.scope.lot_id,
                             member["module_id"], member["module_revision"]),
                        ).fetchone()
                        if editor is not None:
                            blocks.extend(str(block.get("text") or "")
                                          for block in json_load(editor["blocks_json"], [])
                                          if isinstance(block, dict))
                    text = "\n".join(blocks)
                item["text"] = text
                item["clues"] = clues
                loaded.append(item)
            if baseline_revision is not None and not any(
                    item.get("role") == "tender" for item in loaded):
                baseline = self._load_baseline_tender(conn, paths, baseline_revision)
                if baseline is not None:
                    loaded.append(baseline)
        return loaded

    def _load_baseline_tender(self, conn, paths, baseline_revision: int) -> dict[str, Any] | None:
        from core.services.document.outline_state import read_registered_source_bytes
        requirements = conn.execute(
            "SELECT req_id,requirement_level,title,source_quote,clause_label,source_doc_id "
            "FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1 "
            "ORDER BY CASE requirement_level WHEN 'star_disqualify' THEN 0 WHEN 'triangle_key' THEN 1 "
            "WHEN 'scoring' THEN 2 ELSE 3 END,req_id",
            (self.scope.project_id, self.scope.lot_id),
        ).fetchall()
        source_ids = [str(row["source_doc_id"]) for row in requirements if row["source_doc_id"]]
        if not source_ids:
            rows = conn.execute(
                "SELECT source_doc_id FROM sources WHERE project_id=? AND lot_id=? "
                "AND source_kind IN ('procurement','addendum') ORDER BY created_at DESC",
                (self.scope.project_id, self.scope.lot_id),
            ).fetchall()
            source_ids = [str(row["source_doc_id"]) for row in rows]
        if not source_ids and not requirements:
            return None
        text_parts: list[str] = []
        primary_source = None
        for source_doc_id in dict.fromkeys(source_ids):
            source = conn.execute(
                "SELECT * FROM sources WHERE project_id=? AND lot_id=? AND source_doc_id=? LIMIT 1",
                (self.scope.project_id, self.scope.lot_id, source_doc_id),
            ).fetchone()
            if source is None:
                continue
            primary_source = primary_source or source
            units = conn.execute(
                "SELECT raw_text FROM source_units WHERE project_id=? AND lot_id=? "
                "AND source_doc_id=? ORDER BY ordinal",
                (self.scope.project_id, self.scope.lot_id, source_doc_id),
            ).fetchall()
            source_text = "\n".join(str(unit["raw_text"]) for unit in units)
            try:
                original = read_registered_source_bytes(conn, paths, self.scope, source_doc_id)
            except Exception:
                original = None
            if original:
                parsed_text, _clues = parse_review_document(original)
                if parsed_text:
                    source_text = parsed_text
            if source_text:
                text_parts.append(source_text)
        if requirements:
            text_parts.append("\n".join(
                f"{row['requirement_level']} {row['title']} {row['source_quote']}"
                for row in requirements
            ))
        if not text_parts:
            return None
        source_ref = None
        if primary_source is not None:
            source_ref = {"source_doc_id": primary_source["source_doc_id"],
                          "version": int(primary_source["version"]),
                          "sha256": str(primary_source["sha256"])}
        preview = conn.execute(
            "SELECT preview_id,page_count FROM document_previews WHERE project_id=? AND lot_id=? "
            "AND source_doc_id=? ORDER BY source_version DESC LIMIT 1",
            (self.scope.project_id, self.scope.lot_id,
             primary_source["source_doc_id"] if primary_source is not None else ""),
        ).fetchone()
        return {
            "role": "tender", "source_ref": source_ref,
            "source_doc_id": primary_source["source_doc_id"] if primary_source is not None else "",
            "display_name": (primary_source["origin_label"] if primary_source is not None else "项目招标基线"),
            "preview_id": preview["preview_id"] if preview is not None else None,
            "page_count": int(preview["page_count"]) if preview is not None else 0,
            "text": "\n".join(text_parts),
            "clues": {"ooxml": False, "baseline_revision": baseline_revision},
            "baseline": True,
        }

    def baseline_source_ids(self) -> list[str]:
        with self.service.repo.open(self.scope, self.actor) as (_paths, conn, _repo):
            rows = conn.execute(
                "SELECT DISTINCT source_doc_id FROM v11_requirements WHERE project_id=? AND lot_id=? "
                "AND is_current=1 ORDER BY source_doc_id",
                (self.scope.project_id, self.scope.lot_id),
            ).fetchall()
            if rows:
                return [str(row["source_doc_id"]) for row in rows]
            rows = conn.execute(
                "SELECT source_doc_id FROM sources WHERE project_id=? AND lot_id=? "
                "AND source_kind IN ('procurement','addendum') ORDER BY created_at DESC",
                (self.scope.project_id, self.scope.lot_id),
            ).fetchall()
        return [str(row["source_doc_id"]) for row in rows]

    def persist_graph_state(self, values: dict[str, Any]) -> None:
        """Persist a node failure without publishing findings or clearing evidence."""
        import json
        allowed = {"forensic_summary", "candidates", "scan_verdicts", "unresolved_ids",
                   "retry_count", "unverified_scope", "fallback_mode", "invocation_ids",
                   "graph_trace", "resumed_from_node", "task_id", "resume_requested", "error_code",
                   "visual_checked", "visual_total", "embedded_images", "embedded_image_extracts",
                   "visual_plan", "visual_cache_hits", "embedded_images_detected",
                   "sensitive_images_detected", "unverified_embedded_images", "visual_invocation_ids"}
        patch = {key: values[key] for key in allowed if key in values}
        with self.service.repo.transaction(self.scope, self.actor) as (_paths, conn, _repo):
            if not self._epoch_current(conn, for_update=True):
                raise ReviewEpochLost("review task lease epoch changed")
            row = conn.execute(
                "SELECT graph_state_json FROM compliance_runs WHERE project_id=? AND lot_id=? "
                "AND report_id=? ORDER BY revision DESC LIMIT 1",
                (self.scope.project_id, self.scope.lot_id, self.report_id),
            ).fetchone()
            if row is None:
                return
            current = {}
            try:
                current = json.loads(row["graph_state_json"] or "{}")
            except Exception:
                current = {}
            current.update(patch)
            conn.execute(
                "UPDATE compliance_runs SET graph_state_json=?,updated_at=? WHERE project_id=? AND lot_id=? "
                "AND report_id=? AND revision=?",
                (json.dumps(current, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                 datetime.now().astimezone().isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                 self.scope.project_id, self.scope.lot_id, self.report_id, self.report_revision),
            )

def _trace(state: ReviewGraphState, runtime: ReviewRuntime | None, node: str, phase: str,
           started: datetime, elapsed_ms: int, *, error_code: str | None = None,
           invocation_ids: list[str] | None = None) -> list[dict[str, Any]]:
    from core.observability.otel import current_trace, new_trace
    trace = (current_trace() or new_trace()).child(node=node, status=phase)
    entry = {
        "node": node, "pass_no": int(state.get("retry_count", 0)) + 1,
        "attempt": int(state.get("retry_count", 0)) + 1, "phase": phase,
        "started_at": started.isoformat(), "finished_at": datetime.now().astimezone().isoformat(),
        "elapsed_ms": max(0, elapsed_ms), "trace_id": trace.trace_id, "span_id": trace.span_id,
        "checkpoint_id": None, "invocation_ids": invocation_ids or [],
        "resumed_from_node": state.get("resumed_from_node"), "error_code": error_code,
    }
    return [*(state.get("graph_trace") or []), entry]

class _LeaseFencedReviewSaver(BaseCheckpointSaver):
    """Delegate the real saver while fencing checkpoint writes with the task lease."""

    def __init__(self, inner: BaseCheckpointSaver, runtime: ReviewRuntime) -> None:
        super().__init__(serde=inner.serde)
        self.inner = inner
        self.runtime = runtime

    @property
    def config_specs(self):
        return self.inner.config_specs

    def get_tuple(self, config):
        return self.inner.get_tuple(config)

    def list(self, config, *, filter=None, before=None, limit=None):
        return self.inner.list(config, filter=filter, before=before, limit=limit)

    def put(self, config, checkpoint, metadata, new_versions):
        with self.runtime.checkpoint_write_guard():
            return self.inner.put(config, checkpoint, metadata, new_versions)

    def put_writes(self, config, writes, task_id, task_path=""):
        with self.runtime.checkpoint_write_guard():
            return self.inner.put_writes(config, writes, task_id, task_path)

    def get_next_version(self, current, channel):
        return self.inner.get_next_version(current, channel)

