"""SQLite free-mode turns scoped by authenticated subject."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

from core.storage.db import connect, transaction, utc_now

_SESSION_SQL = """
CREATE TABLE IF NOT EXISTS session_turns (
    project_id TEXT NOT NULL DEFAULT '',
    lot_id TEXT NOT NULL DEFAULT '',
    subject_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL CHECK (ordinal > 0),
    state TEXT NOT NULL CHECK (state IN ('queued','completed','failed','superseded')),
    parent_revision INTEGER,
    request_digest TEXT NOT NULL,
    content_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(content_json) AND json_type(content_json) = 'object'),
    created_at TEXT NOT NULL,
    PRIMARY KEY (subject_id, session_id, turn_id),
    UNIQUE (subject_id, session_id, ordinal)
);
CREATE INDEX IF NOT EXISTS session_turns_order ON session_turns(subject_id, session_id, ordinal);
"""



class SqliteSessions:
    def __init__(self, projects_root: Path, *, enabled: bool = True) -> None:
        self.path = projects_root.resolve() / "general.db"
        self.enabled = enabled
        if not enabled:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = connect(self.path)
        try:
            conn.executescript(_SESSION_SQL)
        finally:
            conn.close()

    def append_turn(
        self,
        *,
        subject_id: str,
        session_id: str,
        content: dict,
        state: str = "completed",
        request_digest: str = "",
    ) -> str:
        if not self.enabled:
            from core.errors import UpstreamUnavailableError
            raise UpstreamUnavailableError("PostgreSQL 会话存储尚未接线")
        conn = connect(self.path)
        try:
            with transaction(conn):
                row = conn.execute(
                    "SELECT MAX(ordinal) AS ordinal FROM session_turns WHERE subject_id=? AND session_id=?",
                    (subject_id, session_id),
                ).fetchone()
                ordinal = int(row["ordinal"] or 0) + 1
                turn_id = f"TURN-{uuid.uuid4().hex[:20]}"
                conn.execute(
                    """INSERT INTO session_turns(subject_id,session_id,turn_id,ordinal,state,
                           parent_revision,request_digest,content_json,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?)""",
                    (
                        subject_id,
                        session_id,
                        turn_id,
                        ordinal,
                        state,
                        ordinal - 1 if ordinal > 1 else None,
                        request_digest,
                        json.dumps(content, ensure_ascii=False),
                        utc_now(),
                    ),
                )
            return turn_id
        finally:
            conn.close()

    def list_sessions(self, subject_id: str) -> list[dict]:
        if not self.enabled:
            from core.errors import UpstreamUnavailableError
            raise UpstreamUnavailableError("PostgreSQL 会话存储尚未接线")
        conn = connect(self.path)
        try:
            rows = conn.execute(
                """SELECT session_id, COUNT(*) AS turn_count, MAX(created_at) AS updated_at
                   FROM session_turns WHERE subject_id=?
                   GROUP BY session_id ORDER BY updated_at DESC, session_id""",
                (subject_id,),
            ).fetchall()
            return [
                {
                    "session_id": row["session_id"],
                    "turn_count": int(row["turn_count"]),
                    "updated_at": row["updated_at"],
                }
                for row in rows
            ]
        finally:
            conn.close()

    def list_turns(self, subject_id: str, session_id: str) -> list[dict]:
        if not self.enabled:
            from core.errors import UpstreamUnavailableError
            raise UpstreamUnavailableError("PostgreSQL 会话存储尚未接线")
        conn = connect(self.path)
        try:
            rows = conn.execute(
                "SELECT * FROM session_turns WHERE subject_id=? AND session_id=? ORDER BY ordinal",
                (subject_id, session_id),
            ).fetchall()
            return [
                {
                    "turn_id": row["turn_id"],
                    "ordinal": int(row["ordinal"]),
                    "state": row["state"],
                    "content": json.loads(row["content_json"]),
                    "created_at": row["created_at"],
                }
                for row in rows
            ]
        finally:
            conn.close()
