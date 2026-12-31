"""SQLite business locking and safe lot artifact files."""

from core.storage.outputs import read_lot_artifact_bytes, read_lot_bytes, write_lot_artifact_bytes, write_lot_bytes


class SqliteBusinessDialect:
    # BEGIN IMMEDIATE is the write fence. SQLite has no separate queue work row.
    def lock_document(self, conn, scope):
        pass

    def lock_export_marks(self, conn, scope):
        pass

    def lock_ocr_unit(self, conn, scope, unit_id):
        pass

    def enqueue_work(self, conn, scope, task_id, kind):
        pass

    def finish_work(self, conn, scope, task_id, *, failed):
        pass


class SqliteArtifactPayloads:
    def prepare(self, paths, scope, artifact_id, key, payload, *, lot_artifacts=False):
        if lot_artifacts:
            return write_lot_artifact_bytes(paths, scope.lot_id, key, payload)
        write_lot_bytes(paths, scope.lot_id, key, payload)
        return key

    def insert(self, conn, scope, artifact_id, payload):
        # The file was published through the guarded writer before metadata insertion.
        pass

    def read(self, paths, scope, subject, artifact_id, key):
        if key.startswith("05_artifacts/"):
            prefix = f"05_artifacts/{scope.lot_id}/"
            return read_lot_artifact_bytes(paths, scope.lot_id, key.removeprefix(prefix))
        return read_lot_bytes(paths, scope.lot_id, key)
