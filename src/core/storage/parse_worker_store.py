"""PostgreSQL atomic parse-artifact writeback with owner_epoch fencing."""

from __future__ import annotations

from typing import Any

from core.errors import InvalidStateError
from core.models import Scope


class ParseLeaseLostError(InvalidStateError):
    code = "JOB_LEASE_LOST"


def write_parse_artifact(
    backend: Any,
    *,
    scope: Scope,
    job_id: str,
    worker_id: str,
    owner_epoch: int,
    evidence_key: str,
    page_report_key: str,
    source_doc_id: str,
    source_version: int,
    source_sha256: str,
    parser_policy: str,
    page_count: int,
    degraded_count: int,
    created_at: str,
    result_json: str,
) -> None:
    with backend.scoped_transaction(scope, worker_id) as conn:
        lease = conn.execute(
            """SELECT owner_epoch, state FROM gaw_business.workbench_tasks
               WHERE task_id=%s AND owner_worker=%s AND owner_epoch=%s
               FOR UPDATE""",
            (job_id, worker_id, int(owner_epoch)),
        ).fetchone()
        if lease is None or str(lease["state"]) != "running":
            raise ParseLeaseLostError("任务租约已失效，拒绝回写解析产物", field="owner_epoch")
        cur = conn.execute(
            """INSERT INTO gaw_business.document_parse_artifacts(
                   org_id,project_id,lot_id,source_doc_id,source_version,source_sha256,
                   parser_policy,evidence_index_path,page_report_json,page_count,
                   degraded_page_count,created_at,owner_epoch)
               VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (org_id,project_id,lot_id,source_doc_id,source_version)
               DO UPDATE SET source_sha256=EXCLUDED.source_sha256,
                   parser_policy=EXCLUDED.parser_policy,
                   evidence_index_path=EXCLUDED.evidence_index_path,
                   page_report_json=EXCLUDED.page_report_json,
                   page_count=EXCLUDED.page_count,
                   degraded_page_count=EXCLUDED.degraded_page_count,
                   created_at=EXCLUDED.created_at,
                   owner_epoch=EXCLUDED.owner_epoch
               WHERE document_parse_artifacts.owner_epoch <= EXCLUDED.owner_epoch""",
            (
                str(scope.org_id),
                scope.project_id,
                scope.lot_id,
                source_doc_id,
                int(source_version),
                source_sha256,
                parser_policy,
                evidence_key,
                page_report_key,
                int(page_count),
                int(degraded_count),
                created_at,
                int(owner_epoch),
            ),
        )
        if int(cur.rowcount or 0) != 1:
            raise ParseLeaseLostError("旧租约无法覆盖解析产物", field="owner_epoch")
        updated = conn.execute(
            """UPDATE gaw_business.workbench_tasks
               SET state='completed', result_json=%s, lease_expires_at=NULL,
                   lease_until=NULL, updated_at=%s
               WHERE task_id=%s AND owner_worker=%s AND owner_epoch=%s
                 AND state='running'
               RETURNING task_id""",
            (result_json, created_at, job_id, worker_id, int(owner_epoch)),
        ).fetchone()
        if updated is None:
            raise ParseLeaseLostError("任务租约已失效，拒绝完结", field="owner_epoch")


__all__ = ["ParseLeaseLostError", "write_parse_artifact"]
