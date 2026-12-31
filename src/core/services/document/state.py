"""Working document version and review mark projections."""

from __future__ import annotations

import hashlib
from typing import Any

from core.errors import NotFoundError
from core.models import Scope
from core.contracts.working_document import DocumentMarkView, WorkingBlock, WorkingDocumentIR
from core.services.document.outline_state import dumps, loads, new_id
from core.storage.business import dialect
from core.storage.db import parse_utc, utc_now


_HIGH_RISK = {"needs_edit", "needs_evidence"}


def _state_row(conn, scope: Scope):
    return conn.execute(
        "SELECT * FROM working_document_state WHERE project_id=? AND lot_id=?",
        (scope.project_id, scope.lot_id),
    ).fetchone()


def _ensure_state(conn, scope: Scope) -> None:
    conn.execute(
        """INSERT INTO working_document_state(project_id,lot_id,document_revision,marks_revision,updated_at)
           VALUES(?,?,1,1,?) ON CONFLICT(project_id,lot_id) DO NOTHING""",
        (scope.project_id, scope.lot_id, utc_now()),
    )


def _bump_state(conn, scope: Scope, *, document: bool = False, marks: bool = False) -> None:
    _ensure_state(conn, scope)
    if document:
        conn.execute(
            "UPDATE working_document_state SET document_revision=document_revision+1, updated_at=? WHERE project_id=? AND lot_id=?",
            (utc_now(), scope.project_id, scope.lot_id),
        )
    if marks:
        conn.execute(
            "UPDATE working_document_state SET marks_revision=marks_revision+1, updated_at=? WHERE project_id=? AND lot_id=?",
            (utc_now(), scope.project_id, scope.lot_id),
        )


def _lock_document(conn, scope: Scope) -> None:
    _ensure_state(conn, scope)
    dialect(conn).lock_document(conn, scope)


def _record_block_version(conn, scope: Scope, document_kind: str, document_id: str, block: WorkingBlock,
                          *, tombstone: bool = False) -> None:
    identity = (scope.project_id, scope.lot_id, document_kind, document_id, block.paragraph_id or block.block_id)
    target = block.target or {}
    conn.execute(
        "UPDATE document_block_versions SET is_current=0 WHERE project_id=? AND lot_id=? AND document_kind=? "
        "AND document_id=? AND paragraph_id=? AND is_current=1 AND content_revision<>?",
        (*identity, block.content_revision),
    )
    conn.execute(
        """INSERT INTO document_block_versions(project_id,lot_id,document_kind,document_id,paragraph_id,
           content_revision,block_kind,target_kind,target_id,target_revision,body_revision,field,
           paragraph_index,locator_json,content_digest,is_current,is_tombstone,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)
           ON CONFLICT(project_id,lot_id,document_kind,document_id,paragraph_id,content_revision) DO UPDATE
           SET is_current=1""",
        (*identity, block.content_revision, block.block_kind, target.get("target_kind"), target.get("target_id"),
         target.get("target_revision"), target.get("body_revision"), target.get("field"), block.paragraph_index,
         dumps(block.locator), hashlib.sha256(block.text.encode()).hexdigest(), int(tombstone), utc_now()),
    )


def _load_mark(conn, scope: Scope, mark_id: str):
    row = conn.execute(
        "SELECT * FROM document_marks WHERE project_id=? AND lot_id=? AND mark_id=?",
        (scope.project_id, scope.lot_id, mark_id),
    ).fetchone()
    if row is None:
        raise NotFoundError("标记不存在", field="mark_id")
    return row


def _visible_blocks(doc: WorkingDocumentIR):
    for block in doc.blocks:
        yield block
        for cell in block.cells or ():
            if "block_id" in cell:
                yield WorkingBlock(**{key: value for key, value in cell.items() if key in WorkingBlock.model_fields})


def _content_revision(doc: WorkingDocumentIR, row) -> int | None:
    if row["document_kind"] != "working":
        return int(row["content_revision"])
    for block in _visible_blocks(doc):
        if (block.paragraph_id or block.block_id) == row["paragraph_id"]:
            return block.content_revision
    return None


def _assist_event(conn, scope: Scope, task_id: str, revision: int, state: str,
                  event: str, details: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO task_events(project_id,lot_id,task_id,event_id,revision,event_type,state,occurred_at,details_json) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (scope.project_id, scope.lot_id, task_id, new_id("EVT"), revision, event, state, utc_now(), dumps(details)),
    )


def _mark_view(row, current_revision: int | None) -> DocumentMarkView:
    effective = row["state"]
    binding = row["resolved_content_revision"] if effective == "resolved" else row["content_revision"]
    if effective != "dismissed" and (current_revision is None or binding != current_revision):
        effective = "needs_recheck"
    return DocumentMarkView(
        mark_id=row["mark_id"], document_kind=row["document_kind"],
        document_id=row["document_id"], paragraph_id=row["paragraph_id"],
        paragraph_index=int(row["paragraph_index"]), content_revision=int(row["content_revision"]),
        revision=int(row["revision"]), mark_type=row["mark_type"], note=row["note"],
        quote=row["quote"], state=row["state"], effective_state=effective,
        locator=loads(row["locator_json"], {}) if "locator_json" in row.keys() else {}, operator=row["operator"],
        created_at=parse_utc(row["created_at"]), updated_at=parse_utc(row["updated_at"]),
        resolved_by=row["resolved_by"], resolved_at=parse_utc(row["resolved_at"]) if row["resolved_at"] else None,
        resolved_content_revision=row["resolved_content_revision"], resolution_reason=row["resolution_reason"],
        dismissed_by=row["dismissed_by"], dismissed_at=parse_utc(row["dismissed_at"]) if row["dismissed_at"] else None,
        can_resolve=effective in {"open", "needs_recheck"}, can_dismiss=effective != "dismissed", can_edit_note=effective != "dismissed",
    )
