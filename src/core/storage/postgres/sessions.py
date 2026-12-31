"""PostgreSQL free-mode turns scoped by authenticated subject."""

import json
import uuid

from core.models import Scope
from core.storage.db import utc_now


class PostgresSessions:
    def __init__(self, backend) -> None:
        self.backend = backend

    def append_turn(self, *, subject_id: str, session_id: str, content: dict, state: str, request_digest: str) -> str:
        scope = Scope(project_id="SESSION", lot_id="LOT-01")
        with self.backend.scoped_transaction(scope, subject_id) as conn:
            row = conn.execute(
                "SELECT MAX(ordinal) AS ordinal FROM gaw_business.session_turns WHERE subject_id=%s AND session_id=%s",
                (subject_id, session_id),
            ).fetchone()
            ordinal = int(row["ordinal"] or 0) + 1
            turn_id = f"TURN-{uuid.uuid4().hex[:20]}"
            conn.execute(
                """INSERT INTO gaw_business.session_turns(subject_id,session_id,turn_id,ordinal,state,
                       parent_revision,request_digest,content_json,created_at)
                   VALUES(%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s)""",
                (subject_id, session_id, turn_id, ordinal, state,
                 ordinal - 1 if ordinal > 1 else None, request_digest,
                 json.dumps(content, ensure_ascii=False), utc_now()),
            )
        return turn_id

    def list_sessions(self, subject_id: str) -> list[dict]:
        scope = Scope(project_id="SESSION", lot_id="LOT-01")
        with self.backend.scoped_transaction(scope, subject_id) as conn:
            rows = conn.execute(
                """SELECT session_id, COUNT(*) AS turn_count, MAX(created_at) AS updated_at
                   FROM gaw_business.session_turns WHERE subject_id=%s
                   GROUP BY session_id ORDER BY updated_at DESC, session_id""",
                (subject_id,),
            ).fetchall()
        return [{"session_id": row["session_id"], "turn_count": int(row["turn_count"]), "updated_at": str(row["updated_at"])} for row in rows]

    def list_turns(self, subject_id: str, session_id: str) -> list[dict]:
        scope = Scope(project_id="SESSION", lot_id="LOT-01")
        with self.backend.scoped_transaction(scope, subject_id) as conn:
            rows = conn.execute(
                "SELECT * FROM gaw_business.session_turns WHERE subject_id=%s AND session_id=%s ORDER BY ordinal",
                (subject_id, session_id),
            ).fetchall()
        return [{"turn_id": row["turn_id"], "ordinal": int(row["ordinal"]), "state": row["state"], "content": row["content_json"], "created_at": str(row["created_at"])} for row in rows]
