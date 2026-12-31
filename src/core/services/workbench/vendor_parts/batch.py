"""Vendor batch intake, thread pool verification and progress updates."""

from __future__ import annotations

import hashlib
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from core.contracts.workbench_documents import normalize_vendor_kind
from core.errors import InvalidInputError, NotFoundError
from core.models import ActorContext, Scope
from core.services.core import CoreService
from core.services.workbench.repository import (
    WorkbenchRepository,
    iso,
    json_dump,
    new_id,
    next_source_version,
    source_key,
)


class VendorBatchMixin:
    core: CoreService
    repo: WorkbenchRepository
    _apply_rules_verification: Any
    _check_vendor_intake_revision: Any
    _mark_verify_failed: Any
    _merge_task_result: Any
    _persist_preview: Any
    _prepare_vendor_file: Any
    _render_preview: Any
    verify_file: Any

    def register_batch( self, scope: Scope, actor: ActorContext, vendor_id: str, *, files: list[tuple[str, bytes]], replaces_file_id: str | None = None, expected_intake_revision: int | None = None, operation_key: str, current_brand: str = "", current_project_code: str = "", current_bidder: str = "", limits: dict[str, int] | None = None, ) -> dict[str, Any]:
        """Zero-LLM intake: sha256 dedup, subject/brand/project/lot checks, nested work blob, no LLM/preview."""
        from core.services.workbench.vendor_materials_ops import _bkey, _cmp, _classify, _lot_nums
        from core.services.workbench.vendor_parts.agent import _ckpt, _insert_vf, lot_context, page_items
        from core.storage.worldirs import write_work_nested_bytes_atomic
        if not 1 <= len(files) <= 20 or (replaces_file_id and len(files) != 1):
            raise InvalidInputError("每批须登记 1 至 20 份文件（替换回稿仅 1 份）", field="files")
        for name, _ in files:
            if Path(name).suffix.lower() not in {".docx", ".pdf", ".txt", ".md"} or Path(name).name != name:
                raise InvalidInputError(f"登记文件名或格式不支持（支持 docx/pdf/txt/md 且不含目录段）: {name}", field="files")
        limits = limits or self.core.settings.hard_limits()
        prepared = [self._prepare_vendor_file(name, data, limits) for name, data in files]
        request = {"vendor_id": vendor_id, "files": [(it["filename"], it["parsed"].sha256) for it in prepared], "replaces": replaces_file_id, "mode": "agent_register"}
        with self.repo.transaction(scope, actor) as (paths, conn, _repo):
            previous = self.repo.idempotent(conn, scope, actor, "vendors.batch", operation_key, request)
            if previous:
                return previous
            vrow = conn.execute("SELECT display_name FROM vendor_parties WHERE project_id=? AND lot_id=? AND vendor_id=? AND deleted_at IS NULL", (scope.project_id, scope.lot_id, vendor_id)).fetchone()
            if vrow is None:
                raise NotFoundError("原厂不存在", field="vendor_id")
            if expected_intake_revision is not None:
                self._check_vendor_intake_revision(conn, scope, vendor_id, int(expected_intake_revision))
            if replaces_file_id:
                rrow = conn.execute("SELECT vendor_id FROM vendor_files_v11 WHERE project_id=? AND lot_id=? AND file_id=? ORDER BY revision DESC LIMIT 1", (scope.project_id, scope.lot_id, replaces_file_id)).fetchone()
                if rrow is None or rrow["vendor_id"] != vendor_id:
                    raise InvalidInputError("被替换文件不属于该原厂", field="replaces_file_id")
            ctx = lot_context(conn, scope)
            cb, cbr, cpc = current_bidder or ctx["bidder_name"], current_brand or ctx["brand"], current_project_code or ctx["project_code"]
            existing = [dict(r) for r in conn.execute("SELECT file_id, display_name, source_sha256 FROM vendor_files_v11 WHERE project_id=? AND lot_id=? AND state!='superseded'", (scope.project_id, scope.lot_id)).fetchall()]
            by_sha: dict[str, list[str]] = {}
            for e in existing:
                if e["source_sha256"]:
                    by_sha.setdefault(str(e["source_sha256"]), []).append(str(e["file_id"]))
            ex = [{"name": str(e["display_name"]), "sha": str(e["source_sha256"] or ""), "nn": _cmp(str(e["display_name"])).casefold(), "bk": _bkey(Path(str(e["display_name"])).stem), "lines": [], "text": ""} for e in existing]
            clot, batch_id, staged, dups, seen_shas = f"{scope.lot_id} {ctx['lot_name']}", new_id("BAT"), [], [], set()
            for it in prepared:
                name, sha = it["filename"], it["parsed"].sha256
                if sha in by_sha or sha in seen_shas:
                    dups.append({"filename": name, "sha256": sha, "existing_file_ids": by_sha.get(sha, []), "category": "duplicate", "reason": "摘要与已登记来料一致（含同批重复），跳过建行且不推进 intake_revision"})
                    continue
                seen_shas.add(sha)
                pgs = page_items(name, it["data"], it["parsed"])
                body = "\n".join(p["text"] for p in pgs if p["text"])
                only_scan = not bool(body.strip())
                ext = Path(name).suffix.lower()
                issue = "SCANNED_PDF_NO_TEXT" if (only_scan and ext == ".pdf") else ("SCANNED_NO_TEXT" if only_scan else "")
                meta = str(getattr(it["parsed"], "sanitization_notice", "") or "")
                r = {"name": name, "stem": Path(name).stem, "text": body, "meta": meta, "sha": sha, "read_issue": issue, "nn": _cmp(name).casefold(), "bk": _bkey(Path(name).stem)}
                cl = _classify(r, ex, [], cb, cbr, cpc, clot)
                lots = sorted({n for p in pgs for n in _lot_nums(p["text"])})
                upages = sorted(p["page"] for p in pgs if p["unread"])
                if only_scan:
                    cl = {**cl, "pending_review": True, "reason": cl["reason"] if cl["must_reissue"] else "无字扫描件已登记（须宿主 unread 或补可读件）"}
                staged.append({"it": it, "cl": cl, "only_scan": only_scan, "lots": lots, "upages": upages, "ext": ext})
            registered, pending_review = [], []
            if staged or replaces_file_id:
                conn.execute("INSERT INTO vendor_batches_v11(project_id,lot_id,vendor_id,batch_id,revision,state,received_at,operator) VALUES(?,?,?,?,?,?,?,?)", (scope.project_id, scope.lot_id, vendor_id, batch_id, 1, "received", iso(), actor.operator))
            for s in staged:
                it, cl, name = s["it"], s["cl"], s["it"]["filename"]
                file_id, sdoc, now = new_id("FILE"), new_id("DOC"), iso()
                skey, ext, mk = source_key(name), s["ext"], normalize_vendor_kind(it["kind"], allow_none=False)
                sver, sup = next_source_version(conn, scope, skey)
                inner = ["vendor_returns", f"{file_id}{ext}"]
                write_work_nested_bytes_atomic(paths, scope.lot_id, inner, it["data"])
                conn.execute("INSERT INTO sources(project_id,lot_id,source_doc_id,source_key,version,version_label,source_kind,relative_path,origin_label,sha256,ingest_state,ext_json,supersedes_source_doc_id,operator,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (scope.project_id, scope.lot_id, sdoc, skey, sver, f"v{sver}-vendor", "response", f"02_work/{scope.lot_id}/{'/'.join(inner)}", name, it["parsed"].sha256, "registered", json_dump({"material_kind": mk, "intake_mode": "agent_register", "current_bidder": cb, "current_brand": cbr}), sup, actor.operator, now))
                for i, u in enumerate(it["parsed"].units, 1):
                    raw = str(u.raw_text or "")
                    conn.execute("INSERT INTO source_units(project_id,lot_id,source_doc_id,page_or_section,ordinal,raw_text,search_text) VALUES(?,?,?,?,?,?,?)", (scope.project_id, scope.lot_id, sdoc, str(u.page_or_section or f"第{i}页"), i, raw, raw))
                state = "risk" if (cl["must_reissue"] or s["only_scan"]) else "received"
                summary = cl["reason"] if state == "risk" else "已登记待核验"
                vj = {"registration": {"mode": "agent", "batch_id": batch_id, "category": cl["category"], "layer": cl["layer"], "must_reissue": bool(cl["must_reissue"]), "forbidden_cross_use": bool(cl["forbidden_cross_use"]), "reason": cl["reason"], "unread_pages": s["upages"], "only_scan": s["only_scan"]}}
                _insert_vf(conn, {"project_id": scope.project_id, "lot_id": scope.lot_id, "vendor_id": vendor_id, "file_id": file_id, "batch_id": batch_id, "revision": 1, "display_name": name, "source_doc_id": sdoc, "source_sha256": it["parsed"].sha256, "material_kind": mk, "state": state, "risks_json": json_dump([{"code": "INTAKE_CONFLICT" if cl["must_reissue"] else "SCAN_UNREAD", "summary": summary}]) if state == "risk" else "[]", "risk_summary": summary if state == "risk" else None, "replaces_file_id": replaces_file_id, "operator": actor.operator, "created_at": now, "verification_json": json_dump(vj)})
                entry = {"file_id": file_id, "source_doc_id": sdoc, "source_version": int(sver), "filename": name, "sha256": it["parsed"].sha256, "material_kind": mk, "state": state, "category": cl["category"], "must_reissue": bool(cl["must_reissue"]), "forbidden_cross_use": bool(cl["forbidden_cross_use"]), "pending_review": bool(cl["pending_review"] or state == "risk"), "only_scan": s["only_scan"], "unread_pages": s["upages"], "lot_nums": s["lots"], "reason": summary, "reasons": cl.get("reasons") or []}
                (pending_review if entry["pending_review"] else registered).append(entry)
            intake = int(self.repo.state(conn, scope)["intake_revision"])
            if staged or replaces_file_id:
                intake = int(self.repo.bump(conn, scope, "intake_revision"))
            if replaces_file_id:
                conn.execute("UPDATE vendor_files_v11 SET state='superseded' WHERE project_id=? AND lot_id=? AND file_id=? AND state!='failed'", (scope.project_id, scope.lot_id, replaces_file_id))
            receipt = self.repo.create_task(conn, scope, actor, kind="vendor_verify", zone_id=f"vendors:{vendor_id}", operation_key=operation_key, subject=("batch", batch_id), result={"batch_id": batch_id, "intake_revision": intake, "state": "completed", "mode": "agent_register", "invocation_log_ids": []})
            all_f = registered + pending_review
            out = {"ok": True, "batch_id": batch_id, "task_id": receipt["task_id"], "state": "completed", "mode": "agent_register", "llm_invocations_added": 0, "invocation_log_ids": [], "vendor_id": vendor_id, "file_id": all_f[0]["file_id"] if len(all_f) == 1 else None, "file_ids": [x["file_id"] for x in all_f], "source_doc_id": all_f[0]["source_doc_id"] if len(all_f) == 1 else None, "registered_files": registered, "pending_review_files": pending_review, "duplicate_files": dups, "deduplicated_count": len(dups), "registered_count": len(staged), "intake_revision": intake, "revision": intake, "intake_unchanged": not bool(staged or replaces_file_id), "vendor_name": str(vrow["display_name"]), "next_actions": [{"type": "work_prepare", "reason": "对已登记回稿发包核验", "command": f"tw --json work prepare -p {scope.project_id} -l {scope.lot_id} --kind vendors.verify --source-doc-id {all_f[0]['source_doc_id'] if all_f else '<DOC>'}"}]}
            self.repo.remember(conn, scope, actor, "vendors.batch", operation_key, request, out, receipt["task_id"])
        _ckpt(paths)
        return out


    def add_batch(
        self,
        scope: Scope,
        actor: ActorContext,
        vendor_id: str,
        *,
        files: list[tuple[str, bytes]],
        replaces_file_id: str | None,
        expected_intake_revision: int,
        operation_key: str,
        allow_rule_fallback: bool = False,
        limits: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        from core.services.outbound_http import active_engine
        if active_engine() == "agent":
            return self.register_batch(scope, actor, vendor_id, files=files, replaces_file_id=replaces_file_id, expected_intake_revision=expected_intake_revision, operation_key=operation_key, limits=limits)
        if not 1 <= len(files) <= 20:
            raise InvalidInputError("每批必须上传 1 至 20 份文件", field="files")
        request = {
            "vendor_id": vendor_id,
            "files": [(name, hashlib.sha256(data).hexdigest()) for name, data in files],
            "replaces": replaces_file_id,
            "expected": expected_intake_revision,
        }
        with self.repo.open(scope, actor) as (_, conn, _repo):
            previous = self.repo.idempotent(conn, scope, actor, "vendors.batch", operation_key, request)
            if previous:
                return previous
            if (
                conn.execute(
                    "SELECT 1 FROM vendor_parties WHERE project_id=? AND lot_id=? AND vendor_id=? AND deleted_at IS NULL",
                    (scope.project_id, scope.lot_id, vendor_id),
                ).fetchone()
                is None
            ):
                raise NotFoundError("原厂不存在", field="vendor_id")
            self._check_vendor_intake_revision(conn, scope, vendor_id, expected_intake_revision)
        if replaces_file_id and len(files) != 1:
            raise InvalidInputError("替换回稿只能一次上传一份文件", field="replaces_file_id")
        limits = limits or self.core.settings.hard_limits()
        prepared = [self._prepare_vendor_file(filename, data, limits) for filename, data in files]
        preview_jobs: list[tuple[str, str, int, str, str, bytes]] = []
        with self.repo.transaction(scope, actor) as (paths, conn, _repo):
            previous = self.repo.idempotent(conn, scope, actor, "vendors.batch", operation_key, request)
            if previous:
                return previous
            self._check_vendor_intake_revision(conn, scope, vendor_id, expected_intake_revision)
            replaces_row = None
            if replaces_file_id:
                replaces_row = conn.execute(
                    "SELECT * FROM vendor_files_v11 WHERE project_id=? AND lot_id=? AND file_id=? "
                    "ORDER BY revision DESC LIMIT 1",
                    (scope.project_id, scope.lot_id, replaces_file_id),
                ).fetchone()
                if replaces_row is None or replaces_row["vendor_id"] != vendor_id:
                    raise InvalidInputError("被替换文件不属于该原厂", field="replaces_file_id")
            batch_id = new_id("BAT")
            conn.execute(
                "INSERT INTO vendor_batches_v11(project_id,lot_id,vendor_id,batch_id,revision,state,received_at,operator) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (scope.project_id, scope.lot_id, vendor_id, batch_id, 1, "completed", iso(), actor.operator),
            )
            for item in prepared:
                parsed = item["parsed"]
                file_id = new_id("FILE")
                source_doc_id = new_id("DOC")
                source_key_value = source_key(item["filename"])
                source_version, supersedes = next_source_version(conn, scope, source_key_value)
                from core.storage.worldirs import write_work_bytes_atomic

                ext = Path(item["filename"]).suffix.lower() or ".bin"
                source_blob = f"vendor-src-{source_doc_id}{ext}"
                write_work_bytes_atomic(paths, scope.lot_id, source_blob, item["data"])
                conn.execute(
                    """INSERT INTO sources(project_id,lot_id,source_doc_id,source_key,version,version_label,
                           source_kind,relative_path,origin_label,sha256,ingest_state,ext_json,
                           supersedes_source_doc_id,operator,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        scope.project_id,
                        scope.lot_id,
                        source_doc_id,
                        source_key_value,
                        source_version,
                        "V1.1-vendor",
                        "response",
                        f"02_work/{source_blob}",
                        item["filename"],
                        parsed.sha256,
                        "indexed",
                        json_dump({"material_kind": item["kind"], "sanitization_notice": parsed.sanitization_notice}),
                        supersedes,
                        actor.operator,
                        iso(),
                    ),
                )
                conn.execute(
                    """INSERT INTO vendor_files_v11(
                           project_id,lot_id,vendor_id,file_id,batch_id,revision,display_name,
                           source_doc_id,source_sha256,material_kind,requirement_ids_json,state,
                           risks_json,risk_summary,replaces_file_id,preview_id,operator,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        scope.project_id,
                        scope.lot_id,
                        vendor_id,
                        file_id,
                        batch_id,
                        1,
                        item["filename"],
                        source_doc_id,
                        parsed.sha256,
                        normalize_vendor_kind(item["kind"], allow_none=False),
                        "[]",
                        "risk" if allow_rule_fallback else "verifying",
                        json_dump(item["risks"] if allow_rule_fallback else []),
                        item["summary"] if allow_rule_fallback else "等待原厂材料核验",
                        replaces_file_id,
                        None,
                        actor.operator,
                        iso(),
                    ),
                )
                preview_jobs.append(
                    (file_id, source_doc_id, source_version, parsed.sha256, item["filename"], item["data"])
                )
            intake = self.repo.bump(conn, scope, "intake_revision")
            verification_state = self.repo.state(conn, scope)
            frozen_baseline = int(verification_state["baseline_revision"])
            frozen_assignment = int(verification_state["assignment_revision"])
            receipt = self.repo.create_task(
                conn,
                scope,
                actor,
                kind="vendor_verify",
                zone_id=f"vendors:{vendor_id}",
                operation_key=operation_key,
                subject=("batch", batch_id),
                result={"batch_id": batch_id, "revision": intake, "invocation_log_ids": []},
            )
            self.repo.remember(conn, scope, actor, "vendors.batch", operation_key, request, receipt, receipt["task_id"])
        for file_id, source_doc_id, source_version, original_sha, filename, data in preview_jobs:
            rendered = self._render_preview(filename, data)
            with self.repo.transaction(scope, actor) as (paths, conn, _repo):
                preview_id = (
                    self._persist_preview(
                        paths,
                        conn,
                        scope,
                        actor,
                        source_doc_id=source_doc_id,
                        source_version=source_version,
                        original_sha=original_sha,
                        filename=filename,
                        rendered=rendered,
                    )
                    if rendered
                    else None
                )
                if preview_id:
                    conn.execute(
                        "UPDATE vendor_files_v11 SET preview_id=? WHERE project_id=? AND lot_id=? AND file_id=? AND revision=1",
                        (preview_id, scope.project_id, scope.lot_id, file_id),
                    )
                else:
                    conn.execute(
                        "UPDATE vendor_files_v11 SET verification_json=? WHERE project_id=? AND lot_id=? AND file_id=? AND revision=1",
                        (
                            json_dump(
                                {
                                    "verification": None,
                                    "preview_error": {
                                        "code": "PREVIEW_RENDER_FAILED",
                                        "message": "原件预览生成失败，可检查文件格式或重新上传",
                                    },
                                }
                            ),
                            scope.project_id,
                            scope.lot_id,
                            file_id,
                        ),
                    )
        invocation_log_ids: list[str] = []
        verified_file_ids: list[str] = []
        failed_files: list[dict[str, str]] = []
        manual_review_file_ids: list[str] = []
        first_failure: Exception | None = None
        if allow_rule_fallback:
            for file_id, *_rest in preview_jobs:
                self._apply_rules_verification(scope, actor, file_id)
                verified_file_ids.append(file_id)
        else:
            total_files = len(preview_jobs)
            completed_files = 0
            progress_lock = threading.Lock()
            visual_budget: dict[str, Any] = {"remaining": 10_000_000, "lock": threading.Lock()}

            def _verify_one(file_id: str) -> tuple[str, dict[str, Any] | None, Exception | None]:
                try:
                    receipt_item = self.verify_file(
                        scope,
                        actor,
                        file_id,
                        operation_key=f"{operation_key}:verify:{file_id}",
                        expected_file_revision=1,
                        allow_rule_fallback=False,
                        task_id=receipt["task_id"],
                        visual_budget=visual_budget,
                    )
                    return file_id, receipt_item, None
                except Exception as exc:  # single file failure is isolated
                    return file_id, None, exc

            def _record_progress() -> None:
                nonlocal completed_files
                with progress_lock:
                    completed_files += 1
                    snapshot = completed_files
                progress = {
                    "stage": "extracting",
                    "stage_label": "正在核验原厂回稿",
                    "current_page": snapshot,
                    "total_pages": total_files,
                    "percent": int(round(snapshot / max(1, total_files) * 100)),
                    "progress_pct": int(round(snapshot / max(1, total_files) * 100)),
                    "elapsed_ms": 0,
                    "eta_seconds": None,
                    "identified_star_count": None,
                    "message": f"已完成 {snapshot}/{total_files} 份回稿核验",
                    "completed_files": snapshot,
                    "total_files": total_files,
                }
                try:
                    with self.repo.transaction(scope, actor) as (_, conn, _repo):
                        conn.execute(
                            "UPDATE workbench_tasks SET progress_json=?, updated_at=? "
                            "WHERE project_id=? AND lot_id=? AND task_id=?",
                            (json_dump(progress), iso(), scope.project_id, scope.lot_id, receipt["task_id"]),
                        )
                except Exception:
                    pass

            ordered_outcomes: dict[int, tuple[str, dict[str, Any] | None, Exception | None]] = {}
            with ThreadPoolExecutor(max_workers=3) as pool:
                futures = {
                    pool.submit(_verify_one, file_id): index for index, (file_id, *_rest) in enumerate(preview_jobs)
                }
                for future in as_completed(futures):
                    index = futures[future]
                    file_id = str(preview_jobs[index][0])
                    try:
                        outcome = future.result()
                    except Exception as exc:  # defensive: _verify_one already isolates
                        outcome = (file_id, None, exc)
                    ordered_outcomes[index] = outcome
                    # A completed success or failure immediately advances the
                    # visible batch without waiting for the slowest file.
                    _record_progress()
            for index in range(len(preview_jobs)):
                file_id, verify_receipt, exc = ordered_outcomes[index]
                if exc is not None:
                    from core.security.error_projection import project_error
                    from core.services.workbench.repository import valid_invocation_log_ids

                    file_logs = valid_invocation_log_ids(
                        (getattr(exc, "details", None) or {}).get("invocation_log_ids")
                    )
                    invocation_log_ids.extend(file_logs)
                    public = project_error(exc)
                    self._mark_verify_failed(
                        scope,
                        actor,
                        file_id,
                        public,
                        expected_revision=1,
                        expected_sha=str(preview_jobs[index][3]),
                        expected_baseline=frozen_baseline,
                        expected_assignment=frozen_assignment,
                        invocation_log_ids=file_logs,
                    )
                    failed_files.append(
                        {
                            "file_id": file_id,
                            "code": str(public.get("code") or "INTERNAL_ERROR"),
                            "message": str(public.get("message") or "文件核验失败，请重新上传或联系管理员。"),
                        }
                    )
                    if first_failure is None:
                        first_failure = exc
                    continue
                assert verify_receipt is not None
                verified_file_ids.append(file_id)
                item_result = dict(verify_receipt.get("result") or {})
                invocation_log_ids.extend(item_result.get("invocation_log_ids") or [])
                if item_result.get("needs_manual_visual_review"):
                    manual_review_file_ids.append(file_id)
        result_update: dict[str, Any] = {
            "verified_file_ids": verified_file_ids,
            "failed_file_ids": [item["file_id"] for item in failed_files],
            "manual_review_file_ids": manual_review_file_ids,
            "failures": failed_files,
            "failed_file_errors": [
                {"file_id": item["file_id"], "code": item["code"], "message": item["message"]} for item in failed_files
            ],
            "last_error_code": (failed_files[0]["code"] if failed_files else ""),
            "completed_files": len(preview_jobs),
            "total_files": len(preview_jobs),
        }
        if invocation_log_ids:
            result_update["invocation_log_ids"] = list(dict.fromkeys(invocation_log_ids))
        result_update["batch_state"] = (
            "failed" if failed_files and not verified_file_ids else "partial_failed" if failed_files else "completed"
        )
        self._merge_task_result(scope, actor, receipt["task_id"], result_update)
        receipt_result = dict(receipt.get("result") or {})
        receipt_result.update(result_update)
        receipt["result"] = receipt_result
        with self.repo.transaction(scope, actor) as (_, conn, _repo):
            if replaces_file_id and replaces_row is not None and not failed_files:
                conn.execute(
                    "UPDATE vendor_files_v11 SET state='superseded' "
                    "WHERE project_id=? AND lot_id=? AND file_id=? AND state!='failed'",
                    (scope.project_id, scope.lot_id, replaces_file_id),
                )
            conn.execute(
                "UPDATE vendor_batches_v11 SET state=? WHERE project_id=? AND lot_id=? AND batch_id=?",
                (result_update["batch_state"], scope.project_id, scope.lot_id, batch_id),
            )
        if failed_files and not verified_file_ids:
            from core.services.workbench.repository import valid_invocation_log_ids
            from core.errors import DomainError as _DomainError

            message = failed_files[0]["message"]
            all_batch_logs = valid_invocation_log_ids(invocation_log_ids)
            err_details: dict[str, Any] = {
                "batch_state": "failed",
                "last_error_code": result_update.get("last_error_code", ""),
                "failed_file_ids": list(result_update.get("failed_file_ids") or []),
                "failed_file_errors": list(result_update.get("failed_file_errors") or []),
            }
            if all_batch_logs:
                err_details["invocation_log_ids"] = all_batch_logs
            if isinstance(first_failure, _DomainError) and first_failure.code != "INVALID_INPUT":
                existing_details = dict(first_failure.details) if isinstance(first_failure.details, dict) else {}
                existing_details.update(err_details)
                if hasattr(first_failure, "details"):
                    first_failure.details = existing_details
                raise first_failure
            raise InvalidInputError(
                f"本批全部文件核验失败：{message}",
                field="files",
                details=err_details,
            ) from first_failure
        return receipt
