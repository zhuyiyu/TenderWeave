"""SQLite checkpointer factory for Phase 2 (same project-scoped SqliteSaver)."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from langgraph.checkpoint.sqlite import SqliteSaver

from core.storage.db import ProjectPaths, connect_project_db


@contextmanager
def open_sqlite_saver(paths: ProjectPaths) -> Iterator[SqliteSaver]:
    conn = connect_project_db(paths, "checkpoints.db")
    try:
        yield SqliteSaver(conn)
    finally:
        conn.close()
