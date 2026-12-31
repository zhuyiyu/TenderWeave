"""Cross-project deterministic parse result cache facade."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from core.storage.parse_cache_store import ParseCacheStore


def _iso(value: datetime | None = None) -> str:
    return (value or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class ParseResultCache:
    """Cache identical deterministic parse outputs within one organization."""

    def __init__(
        self, backend: Any = None, *, projects_root: str | Path | None = None, assets_repo: Any = None
    ) -> None:
        self._store = ParseCacheStore(backend, projects_root=projects_root, assets_repo=assets_repo)

    def get(
        self,
        org_id: str,
        file_sha256: str,
        parser_id: str,
        parser_version: str,
        ocr_profile: str,
        *,
        increment_hit: bool = True,
    ) -> dict[str, Any] | None:
        return self._store.get(org_id, file_sha256, parser_id, parser_version, ocr_profile, increment_hit=increment_hit)

    def lookup(
        self,
        org_id: str,
        file_sha256: str,
        parser_id: str,
        parser_version: str,
        ocr_profile: str,
        *,
        now: str | None = None,
    ) -> dict[str, Any] | None:
        row = self.get(org_id, file_sha256, parser_id, parser_version, ocr_profile, increment_hit=True)
        if row is None:
            return None
        current = now or _iso()
        expires = str(row.get("expires_at") or "")
        if expires and expires <= current:
            return None
        return row

    def hit(
        self, org_id: str, file_sha256: str, parser_id: str, parser_version: str, ocr_profile: str
    ) -> dict[str, Any] | None:
        return self.lookup(org_id, file_sha256, parser_id, parser_version, ocr_profile)

    def store(self, record: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        return self._store.store(record, **kwargs)

    put = store
    save = store

    def delete(self, org_id: str, file_sha256: str, parser_id: str, parser_version: str, ocr_profile: str) -> bool:
        return self._store.delete(org_id, file_sha256, parser_id, parser_version, ocr_profile)


__all__ = ["ParseResultCache"]
