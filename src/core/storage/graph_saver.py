"""Private graph checkpoint opener shared by review runs.

Business services must not branch on storage dialects; this trusted storage
module owns the SQLite/PostgreSQL saver choice.
"""
from __future__ import annotations

import os
from contextlib import contextmanager
from collections.abc import Iterator

from langgraph.checkpoint.sqlite import SqliteSaver

from core.storage.db import ProjectPaths, connect_project_db


@contextmanager
def open_review_checkpointer(paths: ProjectPaths, *, dsn: str | None = None) -> Iterator[object]:
    dsn = dsn or os.environ.get("GAW_REVIEW_CHECKPOINT_DSN")
    if dsn:
        from core.storage.postgres.saver import open_postgres_saver
        with open_postgres_saver(dsn, schema="gaw_review_graph") as saver:
            yield saver
        return
    paths.ensure()
    paths.root.chmod(0o700)
    conn = connect_project_db(paths, "review_checkpoints.sqlite")
    try:
        yield SqliteSaver(conn)
    finally:
        conn.close()
