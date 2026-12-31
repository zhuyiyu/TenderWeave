"""PostgreSQL business row locks, task work rows and RLS artifact chunks."""

from core.storage.db import utc_now


class PostgresBusinessDialect:
    def lock_document(self, conn, scope):
        conn.execute(
            "SELECT 1 FROM working_document_state WHERE project_id=? AND lot_id=? FOR UPDATE",
            (scope.project_id, scope.lot_id),
        )

    def lock_export_marks(self, conn, scope):
        conn.execute(
            """INSERT INTO working_document_state(project_id,lot_id,document_revision,marks_revision,updated_at)
               VALUES(?,?,1,1,?) ON CONFLICT(project_id,lot_id) DO NOTHING""",
            (scope.project_id, scope.lot_id, utc_now()),
        )
        self.lock_document(conn, scope)

    def lock_ocr_unit(self, conn, scope, unit_id):
        # Every review locks the same immutable first revision. The next
        # statement can then see the revision committed by a competing writer.
        conn.execute(
            """SELECT revision FROM phase2b_ocr_units WHERE project_id=? AND lot_id=? AND ocr_unit_id=?
               ORDER BY revision LIMIT 1 FOR UPDATE""",
            (scope.project_id, scope.lot_id, unit_id),
        ).fetchone()

    def enqueue_work(self, conn, scope, task_id, kind):
        from core.storage.postgres.task_store import enqueue_work

        enqueue_work(conn, scope, task_id, kind)

    def finish_work(self, conn, scope, task_id, *, failed):
        conn.execute(
            "UPDATE task_work SET state=?,updated_at=? WHERE project_id=? AND lot_id=? AND task_id=?",
            ("failed" if failed else "done", utc_now(), scope.project_id, scope.lot_id, task_id),
        )


class PostgresArtifactPayloads:
    def __init__(self, backend):
        self.backend = backend

    def prepare(self, paths, scope, artifact_id, key, payload, *, lot_artifacts=False):
        return f"pg:{artifact_id}"

    def insert(self, conn, scope, artifact_id, payload):
        chunk_size = 1024 * 1024
        for chunk_no, offset in enumerate(range(0, len(payload), chunk_size)):
            conn.execute(
                "INSERT INTO artifact_blobs(project_id,lot_id,artifact_id,chunk_no,data) VALUES(?,?,?,?,?)",
                (scope.project_id, scope.lot_id, artifact_id, chunk_no, payload[offset:offset + chunk_size]),
            )

    def read(self, paths, scope, subject, artifact_id, key):
        with self.backend.scoped_transaction(scope, subject) as conn:
            rows = conn.execute(
                """SELECT data FROM gaw_business.artifact_blobs
                   WHERE project_id=%s AND lot_id=%s AND artifact_id=%s ORDER BY chunk_no""",
                (scope.project_id, scope.lot_id, artifact_id),
            ).fetchall()
        return b"".join(bytes(row["data"]) for row in rows)
