"""PostgresSaver factory for service-mode graph checkpoints."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from core.errors import DomainError, ScopeDeniedError


class _LeasedSaverMixin:
    _gaw_backend = None

    def _gaw_check(self) -> None:
        if self._gaw_backend is not None:
            self._gaw_backend.assert_lease_current()

    def put(self, *args, **kwargs):
        self._gaw_check()
        return super().put(*args, **kwargs)

    def put_writes(self, *args, **kwargs):
        self._gaw_check()
        return super().put_writes(*args, **kwargs)

    def delete_thread(self, *args, **kwargs):
        self._gaw_check()
        return super().delete_thread(*args, **kwargs)


@contextmanager
def open_postgres_saver(dsn: str, *, setup: bool = False, backend: object | None = None,
                        schema: str = "gaw_graph") -> Iterator[object]:
    if not dsn:
        raise ScopeDeniedError("未配置 PostgreSQL DSN，不能启用 PostgresSaver")
    try:
        from langgraph.checkpoint.postgres import PostgresSaver
    except ImportError as exc:  # pragma: no cover
        raise ScopeDeniedError("langgraph-checkpoint-postgres 未安装") from exc
    try:
        from psycopg.conninfo import conninfo_to_dict, make_conninfo

        info = conninfo_to_dict(dsn)
        if schema not in {"gaw_graph", "gaw_review_graph"}:
            raise ScopeDeniedError("不支持的 graph schema")
        info["options"] = f"-c search_path={schema}"
        saver_dsn = make_conninfo(**info)
        with PostgresSaver.from_conn_string(saver_dsn) as saver:
            if setup:
                saver.setup()
            if backend is None:
                yield saver
            else:
                class LeasedPostgresSaver(_LeasedSaverMixin, type(saver)):
                    _gaw_backend = backend

                leased = LeasedPostgresSaver.__new__(LeasedPostgresSaver)
                leased.__dict__.update(saver.__dict__)
                yield leased
    except DomainError:
        raise
    except Exception as exc:
        raise ScopeDeniedError(f"PostgresSaver 初始化失败: {type(exc).__name__}: {exc}") from exc


def setup_postgres_saver(dsn: str) -> None:
    """Run saver migrations outside any long business transaction."""
    with open_postgres_saver(dsn, setup=True):
        return None
