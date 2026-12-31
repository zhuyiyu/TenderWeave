"""Stateless deep-document parse worker (PgSkipLockedJobQueue + BlobStore)."""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

from core.errors import InvalidInputError, InvalidStateError
from core.models import Scope
from core.runtime.event_bus import InProcessEventBus
from core.services.workbench.events import WorkspaceEventRecord


class LeaseLostError(InvalidStateError):
    code = "JOB_LEASE_LOST"


def _contains_bytes(value: Any) -> bool:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return True
    if isinstance(value, dict):
        return any(_contains_bytes(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_bytes(item) for item in value)
    return False


def _put_blob(blob_store: Any, key: str, data: bytes, scope: Scope, content_type: str) -> None:
    import io

    try:
        blob_store.put_stream(
            key,
            io.BytesIO(data),
            content_type=content_type,
            org_id=str(scope.org_id),
            project_id=scope.project_id,
            lot_id=scope.lot_id,
        )
    except TypeError:
        blob_store.put_stream(key, io.BytesIO(data), content_type=content_type)


class ParseDeepWorker:
    """Claims document.parse_deep jobs, parses through DocumentHub, writes artifacts."""

    def __init__(
        self,
        queue: Any,
        blob_store: Any,
        *,
        backend: Any = None,
        worker_id: str | None = None,
        hub: Any = None,
        projects_root: str | Path | None = None,
        event_bus: Any = None,
        lease_seconds: int = 120,
    ) -> None:
        self.queue = queue
        self.blob_store = blob_store
        self.backend = backend or getattr(queue, "backend", None)
        self.worker_id = worker_id or f"parse-worker-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self.hub = hub
        self.projects_root = Path(projects_root).resolve() if projects_root else None
        self.event_bus = event_bus
        self.lease_seconds = int(lease_seconds)

    def _hub(self) -> Any:
        if self.hub is not None:
            return self.hub
        from core.services.parsing.hub import DocumentHub

        return DocumentHub()

    def _event(
        self, *, scope: Scope, source_doc_id: str, degraded: bool, page_count: int, degraded_count: int
    ) -> WorkspaceEventRecord:
        return WorkspaceEventRecord(
            org_id=str(scope.org_id or "default"),
            project_id=scope.project_id,
            lot_id=scope.lot_id,
            revision=0,
            event_id=f"EVT-{uuid.uuid4().hex[:16].upper()}",
            event_type="parse.degraded" if degraded else "parse.completed",
            module="draft",
            target_ids=(source_doc_id,),
            summary={"page_count": int(page_count), "degraded_count": int(degraded_count)},
            actor_type="worker",
            actor_id=self.worker_id,
        )

    def _publish(self, event: WorkspaceEventRecord, scope: Scope) -> None:
        bus = self.event_bus
        if bus is None and self.backend is not None:
            try:
                from core.runtime.event_bus import PgNotifyEventBus

                bus = PgNotifyEventBus(self.backend)
            except Exception:
                bus = None
        if bus is None:
            bus = InProcessEventBus()
        if hasattr(bus, "publish"):
            bus.publish(event)
        elif hasattr(bus, "emit"):
            # WorkspaceEventBus adapter fallback when an in-memory bus is injected.
            bus.emit(
                None,
                scope,
                None,
                event_type=event.event_type,
                module=event.module,
                target_ids=list(event.target_ids),
                summary=event.summary,
            )

    def _write_sqlite_artifact(
        self,
        *,
        scope: Scope,
        source_doc_id: str,
        source_version: int,
        source_sha256: str,
        parser_policy: str,
        evidence_key: str,
        page_report_json: str,
        page_count: int,
        degraded_count: int,
        created_at: str,
        owner_epoch: int,
    ) -> None:
        if self.projects_root is None:
            return
        from core.storage.db import ProjectPaths, connect_project_db, transaction

        paths = ProjectPaths.for_project(self.projects_root, scope.project_id)
        if not (self.projects_root / scope.project_id / "project.db").exists():
            return
        conn = connect_project_db(paths, "project.db")
        try:
            with transaction(conn):
                conn.execute(
                    """INSERT INTO document_parse_artifacts(
                           org_id,project_id,lot_id,source_doc_id,source_version,source_sha256,
                           parser_policy,evidence_index_path,page_report_json,page_count,
                           degraded_page_count,created_at,owner_epoch)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT (org_id,project_id,lot_id,source_doc_id,source_version)
                       DO UPDATE SET source_sha256=excluded.source_sha256,
                           parser_policy=excluded.parser_policy,
                           evidence_index_path=excluded.evidence_index_path,
                           page_report_json=excluded.page_report_json,
                           page_count=excluded.page_count,
                           degraded_page_count=excluded.degraded_page_count,
                           created_at=excluded.created_at,
                           owner_epoch=excluded.owner_epoch
                       WHERE document_parse_artifacts.owner_epoch <= excluded.owner_epoch""",
                    (
                        str(scope.org_id),
                        scope.project_id,
                        scope.lot_id,
                        source_doc_id,
                        int(source_version),
                        source_sha256,
                        parser_policy,
                        evidence_key,
                        page_report_json,
                        int(page_count),
                        int(degraded_count),
                        created_at,
                        int(owner_epoch),
                    ),
                )
        finally:
            conn.close()

    def process_next(self, *, owner_epoch: int | None = None, scope: Scope | None = None) -> dict[str, Any] | None:
        epoch = int(owner_epoch) if owner_epoch is not None else int(time.time() * 1000)
        try:
            job = self.queue.claim_next(
                worker_id=self.worker_id,
                owner_epoch=epoch,
                lease_seconds=self.lease_seconds,
                scope=scope,
            )
        except TypeError:
            job = self.queue.claim_next(
                worker_id=self.worker_id,
                owner_epoch=epoch,
                lease_seconds=self.lease_seconds,
            )
        if job is None:
            return None
        job_scope = job.scope
        if str(job.kind) != "document.parse_deep":
            self._safe_fail(job, "UNSUPPORTED_JOB_KIND", "仅支持 document.parse_deep 任务")
            raise InvalidInputError("未知解析任务类型", field="kind")
        if _contains_bytes(job.payload):
            self._safe_fail(job, "PAYLOAD_HAS_RAW_BYTES", "任务载荷禁止携带原始文件字节")
            raise InvalidInputError("任务载荷禁止携带原始文件字节", field="payload")
        raw_key = str(job.payload.get("raw_blob_key") or "").strip()
        source_doc_id = str(job.payload.get("source_doc_id") or "").strip()
        source_version = int(job.payload.get("source_version") or 1)
        parser_policy = str(job.payload.get("parser_policy") or "auto_hybrid")
        if not raw_key or not source_doc_id:
            self._safe_fail(job, "INVALID_PAYLOAD", "缺少 raw_blob_key 或 source_doc_id")
            raise InvalidInputError("解析任务载荷不完整", field="payload")
        try:
            with self.blob_store.get_stream(raw_key) as stream:
                data = stream.read()
            if not isinstance(data, (bytes, bytearray)):
                raise InvalidInputError("BlobStore 返回非字节流", field="raw_blob_key")
            raw = bytes(data)
            source_sha256 = hashlib.sha256(raw).hexdigest()
            hub = self._hub()
            filename = str(job.payload.get("filename") or f"{source_doc_id}.pdf")
            kwargs: dict[str, Any] = {
                "data": raw,
                "filename": filename,
                "source_doc_id": source_doc_id,
                "parser_policy": parser_policy,
                "classification": job.payload.get("classification"),
                "material_kind": str(job.payload.get("material_kind") or ""),
            }
            try:
                document = hub.parse_document(**kwargs)
            except TypeError:
                kwargs.pop("classification", None)
                document = hub.parse_document(**kwargs)
            evidence_index = (
                document.to_evidence_index()
                if hasattr(document, "to_evidence_index")
                else (document.evidence_index if hasattr(document, "evidence_index") else {})
            )
            page_report = document.page_report if hasattr(document, "page_report") else {}
            page_report_text = json.dumps(page_report, ensure_ascii=False)
            page_count = int(
                getattr(document, "page_count", 0)
                or (page_report.get("summary", {}) if isinstance(page_report, dict) else {}).get("total_pages", 0)
                or 0
            )
            degraded_count = len(
                (page_report.get("summary", {}) if isinstance(page_report, dict) else {}).get("degraded_pages") or []
            )
            created_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            prefix = (
                f"parse/{job_scope.org_id}/{job_scope.project_id}/{job_scope.lot_id}/{source_doc_id}/v{source_version}"
            )
            evidence_key = f"{prefix}/evidence_index.json"
            page_report_key = f"{prefix}/page_report.json"
            evidence_text = json.dumps(evidence_index, ensure_ascii=False)

            # Lease fence first: a stale worker must not write artifacts or terminate a new owner.
            try:
                renewed = self.queue.renew_lease(
                    job.job_id,
                    worker_id=self.worker_id,
                    owner_epoch=int(job.owner_epoch),
                    lease_seconds=self.lease_seconds,
                    scope=job_scope,
                )
            except TypeError:
                renewed = self.queue.renew_lease(
                    job.job_id,
                    worker_id=self.worker_id,
                    owner_epoch=int(job.owner_epoch),
                    lease_seconds=self.lease_seconds,
                )
            if not renewed:
                raise LeaseLostError("任务租约已失效，拒绝处理", field="owner_epoch")

            _put_blob(self.blob_store, evidence_key, evidence_text.encode("utf-8"), job_scope, "application/json")
            _put_blob(self.blob_store, page_report_key, page_report_text.encode("utf-8"), job_scope, "application/json")
            result = {
                "job_id": job.job_id,
                "source_doc_id": source_doc_id,
                "source_version": source_version,
                "source_sha256": source_sha256,
                "evidence_index_blob_key": evidence_key,
                "page_report_blob_key": page_report_key,
                "page_count": page_count,
                "degraded_page_count": degraded_count,
                "owner_epoch": int(job.owner_epoch),
            }
            result_json = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
            if self.backend is not None:
                from core.storage.parse_worker_store import write_parse_artifact

                write_parse_artifact(
                    self.backend,
                    scope=job_scope,
                    job_id=job.job_id,
                    worker_id=self.worker_id,
                    owner_epoch=int(job.owner_epoch),
                    evidence_key=evidence_key,
                    page_report_key=page_report_key,
                    source_doc_id=source_doc_id,
                    source_version=source_version,
                    source_sha256=source_sha256,
                    parser_policy=parser_policy,
                    page_count=page_count,
                    degraded_count=degraded_count,
                    created_at=created_at,
                    result_json=result_json,
                )
            else:
                self._write_sqlite_artifact(
                    scope=job_scope,
                    source_doc_id=source_doc_id,
                    source_version=source_version,
                    source_sha256=source_sha256,
                    parser_policy=parser_policy,
                    evidence_key=evidence_key,
                    page_report_json=page_report_text,
                    page_count=page_count,
                    degraded_count=degraded_count,
                    created_at=created_at,
                    owner_epoch=int(job.owner_epoch),
                )
                try:
                    completed = self.queue.complete(
                        job.job_id,
                        worker_id=self.worker_id,
                        owner_epoch=int(job.owner_epoch),
                        result_json=result_json,
                        scope=scope,
                    )
                except TypeError:
                    completed = self.queue.complete(
                        job.job_id,
                        worker_id=self.worker_id,
                        owner_epoch=int(job.owner_epoch),
                        result_json=result_json,
                    )
                if not completed:
                    raise LeaseLostError("任务租约已失效，拒绝完结", field="owner_epoch")
            event = self._event(
                scope=job_scope,
                source_doc_id=source_doc_id,
                degraded=degraded_count > 0,
                page_count=page_count,
                degraded_count=degraded_count,
            )
            self._publish(event, job_scope)
            result["event_type"] = event.event_type
            return result
        except LeaseLostError:
            raise
        except Exception as exc:
            self._safe_fail(job, getattr(exc, "code", "PARSE_FAILED"), str(exc))
            raise

    def _safe_fail(self, job: Any, code: str, message: str) -> None:
        try:
            try:
                self.queue.fail(
                    job.job_id,
                    worker_id=self.worker_id,
                    owner_epoch=int(job.owner_epoch),
                    error_code=str(code),
                    error_msg=str(message)[:300],
                )
            except TypeError:
                self.queue.fail(
                    job.job_id,
                    worker_id=self.worker_id,
                    owner_epoch=int(job.owner_epoch),
                    error_code=str(code),
                    error_msg=str(message)[:300],
                )
        except Exception:
            pass

    process_once = process_next


ParseWorker = ParseDeepWorker


def run_worker_once(queue: Any, blob_store: Any, **kwargs: Any) -> dict[str, Any] | None:
    return ParseDeepWorker(queue, blob_store, **kwargs).process_next()


__all__ = ["LeaseLostError", "ParseDeepWorker", "ParseWorker", "run_worker_once"]
