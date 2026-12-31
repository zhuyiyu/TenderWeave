"""PostgreSQL repository port (same Phase 1 method contract)."""

from __future__ import annotations

from core.storage.repository import Repository


class PostgresRepository(Repository):
    """Repository backed by a scope-bound PgCompatConnection."""
