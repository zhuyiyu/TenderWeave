"""Minimal SQLite-SQL compatibility adapter over a PostgreSQL connection.

The Phase 1 repository deliberately speaks a small, stable SQL subset.  This
adapter keeps that port while PostgreSQL supplies the durable service-mode
storage.  It is not a general SQLite emulator: unsupported SQL fails closed.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping
from typing import Any

from core.errors import InvalidStateError
from core.models import Scope


class PgRow(Mapping[str, Any]):
    def __init__(self, columns: list[str], values: tuple[Any, ...]) -> None:
        self._columns = columns
        self._values = values

    def __getitem__(self, key: str | int) -> Any:
        if isinstance(key, int):
            return self._values[key]
        return self._values[self._columns.index(key)]

    def __iter__(self) -> Iterator[str]:
        return iter(self._columns)

    def __len__(self) -> int:
        return len(self._columns)

    def keys(self):  # type: ignore[no-untyped-def]
        return self._columns

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except (KeyError, ValueError):
            return default


class PgCursor:
    def __init__(self, cursor: Any) -> None:
        self._cursor = cursor
        self._columns = [item.name for item in cursor.description] if cursor.description else []

    @property
    def rowcount(self) -> int:
        return int(self._cursor.rowcount)

    @property
    def lastrowid(self) -> None:
        return None

    def _row(self, values: tuple[Any, ...]) -> PgRow:
        return PgRow(self._columns, values)

    @staticmethod
    def _values(row: Any) -> tuple[Any, ...]:
        if isinstance(row, Mapping):
            return tuple(row.values())
        return tuple(row)

    def fetchone(self) -> PgRow | None:
        row = self._cursor.fetchone()
        return None if row is None else self._row(self._values(row))

    def fetchall(self) -> list[PgRow]:
        return [self._row(self._values(row)) for row in self._cursor.fetchall()]

    def __iter__(self) -> Iterator[PgRow]:
        for row in self._cursor:
            yield self._row(self._values(row))


class _EmptyCursor:
    description = None
    rowcount = 0

    def fetchone(self):
        return None

    def fetchall(self):
        return []

    def __iter__(self):
        return iter(())


class PgCompatConnection:
    """A short-lived, scope-bound transaction exposing sqlite3-style execute()."""

    is_postgres = True

    def __init__(self, backend: Any, scope: Scope, subject: str) -> None:
        self.backend = backend
        self.scope = scope
        self.subject = subject
        self._conn = backend.connect()
        self._tx_depth = 0
        try:
            self._begin_scoped_tx()
        except Exception:
            self._conn.close()
            raise

    def _begin_scoped_tx(self) -> None:
        org_id = str(getattr(self.scope, "org_id", "") or "").strip()
        if not org_id:
            from core.errors import ScopeDeniedError
            raise ScopeDeniedError("scope.org_id 不能为空", field="org_id")
        self._conn.execute("BEGIN")
        self._conn.execute("SET LOCAL search_path = gaw_business, public")
        self._conn.execute(
            "SELECT set_config('gaw.project_id', %s, true), "
            "set_config('gaw.lot_id', %s, true), "
            "set_config('gaw.subject', %s, true), "
            "set_config('gaw.org_id', %s, true), "
            "set_config('gaw.workspace_id', %s, true)",
            (self.scope.project_id, self.scope.lot_id, self.subject, org_id,
             str(getattr(self.scope, "workspace_id", None) or "default")),
        )

    def _control_cursor(self) -> PgCursor:
        return PgCursor(_EmptyCursor())

    def _exec_control(self, sql: str, params: Iterable[Any] = ()) -> PgCursor:
        try:
            return PgCursor(self._conn.execute(sql, tuple(params)))
        except Exception as exc:
            raise InvalidStateError(
                "PostgreSQL 事务控制失败",
                details={"backend": "postgres", "cause": type(exc).__name__},
            ) from exc

    def _translate(self, sql: str) -> str:
        text = sql.strip()
        upper = text.upper()
        if upper.startswith("PRAGMA"):
            return "SELECT 1"
        text = re.sub(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", "INSERT INTO", text, flags=re.I)
        if re.search(r"\bON\s+CONFLICT\b", text, re.I) is None and text.upper().startswith("INSERT INTO"):
            text += " ON CONFLICT DO NOTHING"
        text = text.replace("?", "%s")
        text = re.sub(r"\binstr\s*\(", "strpos(", text, flags=re.I)
        text = re.sub(r"\bCOLLATE\s+BINARY\b", 'COLLATE "C"', text, flags=re.I)
        text = re.sub(r"\bjson_extract\(\s*([\w.]+)\s*,\s*'\$\.([A-Za-z_][\w]*)'\s*\)",
                      r"(\1::jsonb ->> '\2')", text, flags=re.I)
        return text

    def execute(self, sql: str, params: Iterable[Any] = ()) -> PgCursor:
        upper = sql.strip().upper()
        if upper == "BEGIN IMMEDIATE":
            if self._tx_depth == 0:
                # __init__/_begin_scoped_tx already opened the scoped outer tx.
                self._tx_depth = 1
                return self._control_cursor()
            self._exec_control(f"SAVEPOINT gaw_sp_{self._tx_depth}")
            self._tx_depth += 1
            return self._control_cursor()
        if upper == "COMMIT":
            if self._tx_depth > 1:
                self._tx_depth -= 1
                self._exec_control(f"RELEASE SAVEPOINT gaw_sp_{self._tx_depth}")
                return self._control_cursor()
            self._tx_depth = 0
            self.backend.assert_lease(self._conn)
            self._conn.commit()
            self._begin_scoped_tx()
            return self._control_cursor()
        if upper == "ROLLBACK":
            if self._tx_depth > 1:
                self._tx_depth -= 1
                self._exec_control(f"ROLLBACK TO SAVEPOINT gaw_sp_{self._tx_depth}")
                self._exec_control(f"RELEASE SAVEPOINT gaw_sp_{self._tx_depth}")
                return self._control_cursor()
            self._tx_depth = 0
            self._conn.rollback()
            self._begin_scoped_tx()
            return self._control_cursor()
        translated = self._translate(sql)
        try:
            cursor = self._conn.execute(translated, tuple(params))
        except Exception as exc:
            # Never expose driver detail through the adapter.
            raise InvalidStateError(
                "PostgreSQL 业务查询失败",
                details={"backend": "postgres", "cause": type(exc).__name__},
            ) from exc
        return PgCursor(cursor)

    def executescript(self, script: str) -> None:
        # Runtime services never issue schema DDL in service mode.
        return None

    def commit(self) -> None:
        self.backend.assert_lease(self._conn)
        self._conn.commit()
        self._tx_depth = 0
        self._begin_scoped_tx()

    def rollback(self) -> None:
        self._conn.rollback()
        self._tx_depth = 0
        self._begin_scoped_tx()

    def close(self) -> None:
        try:
            if self._tx_depth > 0:
                self._conn.rollback()
            else:
                self.backend.assert_lease(self._conn)
                self._conn.commit()
        except Exception:
            try:
                self._conn.rollback()
            except Exception:
                pass
            raise
        finally:
            self._conn.close()
