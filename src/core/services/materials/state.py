"""Shared lot material state and trusted rule resolution."""

from __future__ import annotations

import json
import uuid
from typing import Any

from core.models import Scope
from core.storage.db import utc_now


RULES_VERSION = "phase2b-det-v1"


ALLOWED_OWNERS = {"vendor", "shared", "bidder", "commercial_team"}


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:20].upper()}"


def _loads(value: Any) -> Any:
    if value in (None, ""):
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


class MaterialState:
    def _review_rules(self):
        return self.packs.load("bidding").material_review_rules()

    @staticmethod
    def _ensure_state(conn, scope: Scope) -> None:
        conn.execute(
            """INSERT INTO phase2b_lot_state(project_id,lot_id,updated_at)
               VALUES(?,?,?) ON CONFLICT(project_id,lot_id) DO NOTHING""",
            (scope.project_id, scope.lot_id, utc_now()),
        )

    def _requirements(self, conn, scope: Scope) -> list[Any]:
        return conn.execute(
            """SELECT * FROM ledger_items WHERE project_id=? AND lot_id=?
               AND item_kind='requirement' AND is_current=1 ORDER BY item_id""",
            (scope.project_id, scope.lot_id),
        ).fetchall()

    def _review_state(self, conn, scope: Scope, item_id: str, revision: int) -> str:
        row = conn.execute(
            """SELECT state FROM requirement_material_reviews
               WHERE project_id=? AND lot_id=? AND item_id=? AND item_revision=?""",
            (scope.project_id, scope.lot_id, item_id, revision),
        ).fetchone()
        return str(row["state"]) if row else ""
