"""PostgreSQL connections, RLS scope context, advisory locks and epoch fencing."""

from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from collections.abc import Iterator

from core.errors import InvalidStateError, ScopeDeniedError, UpstreamUnavailableError
from core.models import Scope
from core.storage.postgres.schema import PHASE2_PG_SCHEMA

_current_lease: ContextVar[tuple[Scope, str, int] | None] = ContextVar("gaw_lease", default=None)


@contextmanager
def execution_lease(scope: Scope, task_id: str, epoch: int):
    token = _current_lease.set((scope, task_id, epoch))
    try:
        yield
    finally:
        _current_lease.reset(token)


def current_lease() -> tuple[Scope, str, int] | None:
    return _current_lease.get()


class PostgresBackend:
    def __init__(self, dsn: str | None = None) -> None:
        self.dsn = dsn or os.environ.get("GAW_POSTGRES_DSN", "")
        if not self.dsn:
            dsn_file = os.environ.get("GAW_POSTGRES_DSN_FILE")
            if dsn_file:
                self.dsn = Path(dsn_file).read_text(encoding="utf-8").strip()
        if not self.dsn:
            raise ScopeDeniedError("未配置 GAW_POSTGRES_DSN")

    def connect(self):
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:  # pragma: no cover
            raise ScopeDeniedError("psycopg 未安装，PostgreSQL 后端不可用") from exc
        try:
            conn = psycopg.connect(self.dsn, autocommit=False, row_factory=dict_row)
            conn.execute("SET TIME ZONE 'UTC'")
            conn.commit()
            return conn
        except psycopg.OperationalError as exc:
            raise UpstreamUnavailableError(
                "PostgreSQL 连接暂不可用，请稍后重试",
                details={"backend": "postgres", "cause": type(exc).__name__},
            ) from exc

    def assert_runtime_role(self) -> None:
        """Fail closed when a service deployment accidentally uses an owner role."""
        if os.environ.get("GAW_PG_REQUIRE_APP_ROLE", "").lower() not in {"1", "true", "yes"}:
            return
        conn = self.connect()
        try:
            row = conn.execute(
                """SELECT current_user AS role, rolsuper, rolbypassrls
                   FROM pg_roles WHERE rolname = current_user"""
            ).fetchone()
            if row is None or row["role"] != "gaw_app" or bool(row["rolsuper"]) or bool(row["rolbypassrls"]):
                raise ScopeDeniedError("PostgreSQL 运行角色必须是受限 gaw_app（非 owner/非 bypass）")
        finally:
            conn.close()

    def init_schema(self) -> None:
        conn = self.connect()
        import psycopg

        try:
            try:
                with conn.transaction():
                    conn.execute(PHASE2_PG_SCHEMA)
            except psycopg.OperationalError as exc:
                raise UpstreamUnavailableError(
                    "PostgreSQL 初始化期间连接中断，请稍后重试",
                    details={"backend": "postgres", "cause": type(exc).__name__},
                ) from exc
        finally:
            conn.close()
        from core.storage.postgres.saver import setup_postgres_saver

        setup_postgres_saver(self.dsn)
        # Settings keep their own schema version and migration transaction.
        from core.storage.settings import SettingsRepository

        SettingsRepository(Path("."), self).initialize()

    def assert_lease_current(self) -> None:
        lease = current_lease()
        if lease is None:
            return
        lease_scope, _task_id, _epoch = lease
        with self.scoped_transaction(lease_scope, "worker") as conn:
            self.assert_lease(conn)

    def assert_lease(self, conn) -> None:
        lease = current_lease()
        if lease is None:
            return
        lease_scope, task_id, epoch = lease
        row = conn.execute(
            """SELECT owner_epoch FROM gaw_business.tasks
               WHERE project_id=%s AND lot_id=%s AND task_id=%s""",
            (lease_scope.project_id, lease_scope.lot_id, task_id),
        ).fetchone()
        if row is None or int(row["owner_epoch"]) != int(epoch):
            raise InvalidStateError(
                "执行租约已失效（owner_epoch 不一致），拒绝提交",
                field="owner_epoch",
                details={"expected": int(epoch), "actual": int(row["owner_epoch"]) if row else None},
            )

    @contextmanager
    def scoped_transaction(self, scope: Scope, subject: str) -> Iterator[object]:
        org_id = str(getattr(scope, "org_id", "") or "").strip()
        if not org_id:
            raise ScopeDeniedError("scope.org_id 不能为空", field="org_id")
        conn = self.connect()
        import psycopg

        try:
            try:
                with conn.transaction():
                    conn.execute("SET LOCAL search_path = gaw_business, public")
                    conn.execute(
                        "SELECT set_config('gaw.project_id', %s, true), "
                        "set_config('gaw.lot_id', %s, true), "
                        "set_config('gaw.subject', %s, true), "
                        "set_config('gaw.org_id', %s, true), "
                        "set_config('gaw.workspace_id', %s, true)",
                        (
                            scope.project_id,
                            scope.lot_id,
                            subject,
                            org_id,
                            str(getattr(scope, "workspace_id", None) or "default"),
                        ),
                    )
                    yield conn
                    self.assert_lease(conn)
            except psycopg.OperationalError as exc:
                raise UpstreamUnavailableError(
                    "PostgreSQL 连接在操作期间中断，请稍后重试",
                    details={"backend": "postgres", "cause": type(exc).__name__},
                ) from exc
        finally:
            conn.close()

    @contextmanager
    def advisory_lock(self, scope: Scope) -> Iterator[None]:
        """Session-level advisory lock on a dedicated physical connection."""
        conn = self.connect()
        import psycopg

        key = f"gaw:{scope.project_id}:{scope.lot_id}"
        try:
            try:
                conn.execute("SELECT pg_advisory_lock(hashtext(%s))", (key,))
                conn.commit()
                yield
            except psycopg.OperationalError as exc:
                raise UpstreamUnavailableError(
                    "PostgreSQL 锁连接中断，请稍后重试",
                    details={"backend": "postgres", "cause": type(exc).__name__},
                ) from exc
        finally:
            try:
                conn.execute("SELECT pg_advisory_unlock(hashtext(%s))", (key,))
                conn.commit()
            except Exception:
                # The connection is already gone; the server releases the
                # session lock automatically. Do not mask the primary error.
                pass
            finally:
                conn.close()


class EpochFencer:
    """CAS epoch checks for one task/lock owner."""

    def __init__(self, backend: PostgresBackend) -> None:
        self.backend = backend

    def assert_current(self, scope: Scope, task_id: str, owner_epoch: int) -> None:
        with self.backend.scoped_transaction(scope, "system") as conn:
            row = conn.execute(
                "SELECT owner_epoch FROM gaw_business.tasks WHERE project_id=%s AND lot_id=%s AND task_id=%s",
                (scope.project_id, scope.lot_id, task_id),
            ).fetchone()
            if row is None or int(row["owner_epoch"]) != owner_epoch:
                raise InvalidStateError("任务 epoch 已失效，拒绝旧 worker 写入", field="owner_epoch")

    def cas_claim(self, scope: Scope, task_id: str, expected_revision: int, owner_epoch: int) -> None:
        with self.backend.scoped_transaction(scope, "system") as conn:
            cur = conn.execute(
                "UPDATE gaw_business.tasks SET state='running', revision=revision+1, "
                "owner_epoch=%s, updated_at=now() WHERE project_id=%s AND lot_id=%s "
                "AND task_id=%s AND revision=%s AND state='queued'",
                (owner_epoch, scope.project_id, scope.lot_id, task_id, expected_revision),
            )
            if cur.rowcount != 1:
                raise InvalidStateError("任务领取 CAS 失败", field="owner_epoch")
