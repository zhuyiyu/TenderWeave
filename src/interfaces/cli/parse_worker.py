"""Standalone deep parse worker entrypoint (gaw-parse-worker)."""

from __future__ import annotations

import argparse
import os
import time
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TenderWeave deep document parse worker")
    parser.add_argument("--once", action="store_true", help="Process at most one job")
    parser.add_argument("--max-jobs", type=int, default=0, help="0 means unlimited")
    parser.add_argument("--worker-id", default=None)
    parser.add_argument(
        "--blob-root", type=Path, default=Path(os.environ.get("GAW_BLOB_LOCAL_ROOT", "projects/.blobs"))
    )
    args = parser.parse_args(argv)

    from core.runtime.job_queue import PgSkipLockedJobQueue
    from core.services.parsing.worker import ParseDeepWorker
    from core.storage.blob_store import blob_store_from_env
    from core.storage.postgres.backend import PostgresBackend

    dsn = os.environ.get("GAW_DATABASE_URL") or os.environ.get("GAW_POSTGRES_DSN", "")
    backend = PostgresBackend(dsn or None)
    queue = PgSkipLockedJobQueue(backend)
    blob_store = blob_store_from_env(args.blob_root)
    worker = ParseDeepWorker(
        queue,
        blob_store,
        backend=backend,
        worker_id=args.worker_id,
        projects_root=os.environ.get("GAW_WORKSPACE_ROOT") or None,
    )
    processed = 0
    while True:
        result = worker.process_next()
        if result is not None:
            processed += 1
            if args.once or (args.max_jobs and processed >= args.max_jobs):
                return 0
            continue
        if args.once or (args.max_jobs and processed >= args.max_jobs):
            return 0
        time.sleep(float(os.environ.get("GAW_PARSE_WORKER_POLL_SECONDS", "0.5")))


if __name__ == "__main__":
    raise SystemExit(main())
