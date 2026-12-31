"""Ledger queries and evidence registration."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from core.errors import (
    InvalidStateError,
    NotFoundError,
    OriginalsHashMismatchError,
    map_os_error,
)
from core.grounding.anchor_verifier import compact, verify_quote_against_units
from core.models import (
    ActorContext,
    EvidenceView,
    ExportLedger,
    ExportResult,
    LedgerPage,
    LedgerQuery,
    RegisterEvidence,
)
from core.storage.evidence import build_evidence_snapshot, evidence_digest
from core.storage.originals import OriginalsStore
from core.storage.outputs import write_lot_text
from core.storage.text import strip_invisible_and_ws
from core.services.common import find_idempotent, load_repo, request_digest
from core.storage.db import ProjectPaths, transaction
from core.storage.lock import lot_lock
from core.storage.repository import Repository


def _strict_quote_matches(quote: str, page_or_section: str, units: list[tuple[str, str]]) -> bool:
    """Require a whitespace-normalized exact substring match (never fuzzy LCS)."""
    needle = compact(strip_invisible_and_ws(quote))
    if not needle:
        return False
    candidates = [text for page, text in units if page == page_or_section]
    if not candidates:
        candidates = [text for page, text in units if page in {"全文", "附件/配置清单"}]
        if len(units) == 1:
            candidates = [units[0][1]]
    return any(needle in compact(strip_invisible_and_ws(text)) for text in candidates)


def validate_source_anchor(paths: ProjectPaths, repo: Repository, scope: Any, *, source_doc_id: str, source_quote: str, page_or_section: str) -> tuple[Any, Any]:
    """Validate original hash, quote (6–500 chars) and unit anchor on the caller's connection."""
    quote = str(source_quote or "")
    if not 6 <= len(quote.strip()) <= 500:
        raise InvalidStateError("证据引文长度必须为 6–500 字", field="source_quote")
    source = repo.get_source(scope, source_doc_id)
    store = OriginalsStore(paths)
    try:
        original = store.read_original(scope.lot_id, source["relative_path"])
    except NotFoundError:
        raise
    except OSError as exc:
        raise map_os_error(exc, operation="读取证据原件", field="source_doc_id") from exc
    if original.sha256 != source["sha256"]:
        raise OriginalsHashMismatchError(f"原件 SHA-256 与登记值不一致，拒绝登记证据: {source_doc_id}", field="source_doc_id")
    units = [(row["page_or_section"], row["raw_text"]) for row in repo.get_units(scope, source_doc_id)]
    check = verify_quote_against_units(quote, page_or_section, units)
    if not check.passed:
        raise InvalidStateError(f"证据锚点校验失败: {check.reason}", field="source_quote")
    if not _strict_quote_matches(quote, page_or_section, units):
        raise InvalidStateError("证据锚点校验失败: 引文未与原文精确匹配（数字、日期、时间、单位必须逐字一致）", field="source_quote")
    unit = repo.get_unit_by_page(scope, source_doc_id, page_or_section)
    if unit is None:
        raise NotFoundError("证据页码/章节不存在", field="page_or_section")
    return source, unit


def persist_evidence_in_tx(repo: Repository, scope: Any, actor: ActorContext, *, evidence_id: str, source_doc_id: str, unit_id: int, source_quote: str, locator_json: dict[str, Any], source_sha256: str, source_version: str, audit_event_type: str | None = None, operation_key: str | None = None, request_digest: str | None = None, audit_details: dict[str, Any] | None = None) -> dict[str, Any]:
    """Persist evidence snapshot, ledger item and optional audit inside an active transaction."""
    project = repo.get_project()
    snapshot = build_evidence_snapshot(evidence_id=evidence_id, source_doc_id=source_doc_id, unit_id=unit_id, source_quote=source_quote, locator=locator_json, source_sha256=source_sha256, source_version=source_version)
    ev_digest = evidence_digest(snapshot)
    repo.insert_evidence(scope=scope, evidence_id=evidence_id, source_doc_id=source_doc_id, unit_id=unit_id, source_quote=source_quote, locator_json={**locator_json, "evidence_digest": ev_digest}, operator=actor.operator)
    previous = repo.current_item(scope, evidence_id)
    evidence_ext: dict[str, Any] = {"verification_status": "pending_verification", "evidence_digest": ev_digest, "evidence_snapshot": snapshot}
    if previous is not None and previous["ext_json"]:
        prior = json.loads(previous["ext_json"])
        if prior.get("evidence_snapshot"):
            evidence_ext["evidence_snapshot_before"] = prior["evidence_snapshot"]
    repo.add_item(scope=scope, item_id=evidence_id, item_kind="evidence", stage=3, body={"evidence_id": evidence_id, "source_doc_id": source_doc_id, "unit_id": unit_id, "source_quote": source_quote, "locator": locator_json}, operator=actor.operator, pack_id=project["pack_id"], pack_version=project["pack_version"], status="candidate", ext_json=evidence_ext, source_doc_id=source_doc_id, source_unit_id=unit_id, evidence_id=evidence_id)
    if audit_event_type:
        details: dict[str, Any] = {"evidence_id": evidence_id, "source_doc_id": source_doc_id, "sha256": source_sha256, "evidence_digest": ev_digest}
        if audit_details:
            details.update(audit_details)
        repo.append_audit(scope=scope, event_type=audit_event_type, target_type="evidence", target_id=evidence_id, operator=actor.operator, operation_key=operation_key, request_digest=request_digest, details=details)
    return {"evidence_id": evidence_id, "evidence_digest": ev_digest, "evidence_snapshot": snapshot}

class LedgerService:
    def __init__(self, projects_root: Path) -> None:
        self.projects_root = projects_root.resolve()

    def query_ledger(self, req: LedgerQuery, actor: ActorContext) -> LedgerPage:
        _, conn, repo = load_repo(self.projects_root, req.scope, actor)
        try:
            sql = "SELECT * FROM ledger_items WHERE project_id=? AND lot_id=?"
            params: list[object] = [req.scope.project_id, req.scope.lot_id]
            if not req.include_history:
                sql += " AND is_current=1"
            if req.item_kind:
                sql += " AND item_kind=?"
                params.append(req.item_kind)
            if req.item_id:
                sql += " AND item_id=?"
                params.append(req.item_id)
            if req.status:
                sql += " AND status=?"
                params.append(req.status)
            if req.stage is not None:
                sql += " AND stage=?"
                params.append(req.stage)
            sql += " ORDER BY stage, item_id, revision"
            offset = int(req.cursor or "0")
            sql += " LIMIT ? OFFSET ?"
            params.extend([req.limit + 1, offset])
            rows = conn.execute(sql, params).fetchall()
            page_rows = rows[: req.limit]
            next_cursor = str(offset + req.limit) if len(rows) > req.limit else None
            return LedgerPage(
                items=repo.item_views(req.scope, page_rows), next_cursor=next_cursor
            )
        finally:
            conn.close()

    def export_ledger(self, req: ExportLedger, actor: ActorContext) -> ExportResult:
        page = self.query_ledger(
            LedgerQuery(
                scope=req.scope,
                include_history=req.include_history,
                limit=500,
            ),
            actor,
        )
        payload = page.model_dump_json(indent=2)
        paths = ProjectPaths.for_project(self.projects_root, req.scope.project_id)
        with lot_lock(paths, req.scope.lot_id):
            relative = write_lot_text(
                paths, req.scope.lot_id, req.out_path, payload
            )
        return ExportResult(
            scope=req.scope,
            relative_path=relative,
            item_count=len(page.items),
            sha256=hashlib.sha256(payload.encode("utf-8")).hexdigest(),
        )

    def register_evidence(self, req: RegisterEvidence, actor: ActorContext) -> EvidenceView:
        paths, conn, repo = load_repo(self.projects_root, req.scope, actor)
        req_digest = request_digest(req.model_dump(mode="json"))
        try:
            existing = find_idempotent(repo, req.scope, event_type="evidence_registered", operation_key=req.operation_key, actor=actor, digest=req_digest)
            if existing is not None:
                details = json.loads(existing["details_json"])
                return repo.evidence_view(req.scope, details["evidence_id"])
            source, unit = validate_source_anchor(paths, repo, req.scope, source_doc_id=req.source_doc_id, source_quote=req.source_quote, page_or_section=req.page_or_section)
            if repo.find_evidence(req.scope, req.evidence_id) is not None:
                raise InvalidStateError("证据编号已存在", field="evidence_id")
            with lot_lock(paths, req.scope.lot_id), transaction(conn):
                persist_evidence_in_tx(repo, req.scope, actor, evidence_id=req.evidence_id, source_doc_id=req.source_doc_id, unit_id=int(unit["unit_id"]), source_quote=req.source_quote, locator_json=req.locator_json, source_sha256=str(source["sha256"]), source_version=str(source["version_label"]), audit_event_type="evidence_registered", operation_key=req.operation_key, request_digest=req_digest, audit_details={"page_or_section": req.page_or_section})
            return repo.evidence_view(req.scope, req.evidence_id)
        finally:
            conn.close()
