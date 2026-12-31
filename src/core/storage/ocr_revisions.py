"""Scoped OCR revision storage. Review writes run inside a caller-owned transaction."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from core.errors import NotFoundError, StaleRevisionError
from core.models import Scope
from core.storage.business import dialect
from core.storage.contracts import ScopedConnection

_INSERT = """INSERT INTO phase2b_ocr_units(
    project_id,lot_id,ocr_unit_id,revision,source_doc_id,physical_page_no,
    reading_order,extraction_method,adapter_version,model_id,ocr_unverified,
    review_state,raw_text,reviewed_text,reviewed_by,reviewed_at,reason,audit_id,created_at)
    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"""
_UNIT = "WHERE project_id=? AND lot_id=? AND ocr_unit_id=?"


class OcrRevisions:
    def __init__(self, conn: ScopedConnection, scope: Scope) -> None:
        self.conn = conn
        self.scope = scope
        self.scope_key = (scope.project_id, scope.lot_id)

    def list_current(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """SELECT u.* FROM phase2b_ocr_units u
               JOIN (SELECT ocr_unit_id,MAX(revision) AS revision
                     FROM phase2b_ocr_units WHERE project_id=? AND lot_id=?
                     GROUP BY ocr_unit_id) latest
                 ON latest.ocr_unit_id=u.ocr_unit_id AND latest.revision=u.revision
               WHERE u.project_id=? AND u.lot_id=?
               ORDER BY u.source_doc_id,u.physical_page_no,u.reading_order,u.ocr_unit_id""",
            (*self.scope_key, *self.scope_key),
        ).fetchall()
        return [dict(row) for row in rows]

    def insert_extraction(self, unit_id: str, source_doc_id: str, page_no: int,
                          model_id: str, text: str, audit_id: str, now: str) -> None:
        self.conn.execute(
            _INSERT,
            (*self.scope_key, unit_id, 1, source_doc_id, page_no, 0,
             "ocr_vision", "t86d-v1", model_id, 1, "pending", text,
             None, None, None, "", audit_id, now),
        )

    def current_for_review(self, unit_id: str, expected_revision: int | None,
                           authorize: Callable[[], None]) -> Any:
        dialect(self.conn).lock_ocr_unit(self.conn, self.scope, unit_id)
        authorize()
        current = self.conn.execute(
            f"SELECT * FROM phase2b_ocr_units {_UNIT} ORDER BY revision DESC LIMIT 1",
            (*self.scope_key, unit_id),
        ).fetchone()
        if current is None:
            raise NotFoundError("OCR 单元不存在", field="ocr_unit_id")
        if expected_revision is not None and int(current["revision"]) != expected_revision:
            self._stale(int(current["revision"]))
        return current

    def compare_and_swap(self, unit_id: str, current, *, review_state: str,
                         reviewed_text: str, reviewer: str, reason: str, audit_id: str, now: str) -> int:
        revision = int(current["revision"]) + 1
        key = (*self.scope_key, unit_id)
        result = self.conn.execute(
            _INSERT + " ON CONFLICT(project_id,lot_id,ocr_unit_id,revision) DO NOTHING",
            (*key, revision, current["source_doc_id"], current["physical_page_no"],
             current["reading_order"], current["extraction_method"], current["adapter_version"],
             current["model_id"], 1 if current["ocr_unverified"] else 0, review_state,
             current["raw_text"], reviewed_text or None, reviewer, now, reason, audit_id, now),
        )
        if result.rowcount != 1:
            latest = self.conn.execute(
                f"SELECT MAX(revision) AS revision FROM phase2b_ocr_units {_UNIT}", key,
            ).fetchone()
            self._stale(int(latest["revision"]))
        return revision

    @staticmethod
    def _stale(current_revision: int) -> None:
        raise StaleRevisionError(
            "OCR 修订已变化", field="expected_revision", details={"current_revision": current_revision},
        )
