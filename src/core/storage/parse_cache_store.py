"""Storage adapters for cross-project parse result cache."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from core.errors import InvalidInputError
from core.models import Scope

_CACHE_FIELDS = (
    "org_id",
    "file_sha256",
    "parser_id",
    "parser_version",
    "ocr_profile",
    "evidence_index_blob_key",
    "page_report_json",
    "page_count",
    "origin_log_id",
    "hit_count",
    "created_at",
    "expires_at",
)


def _iso(value: datetime | None = None) -> str:
    return (value or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_row(row: Any) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    report_raw = data.get("page_report_json", "{}")
    data["page_report_json"] = report_raw if isinstance(report_raw, str) else json.dumps(report_raw, ensure_ascii=False)
    try:
        data["page_report"] = json.loads(data["page_report_json"] or "{}")
    except ValueError:
        data["page_report"] = {}
    data["hit_count"] = int(data.get("hit_count") or 0)
    data["page_count"] = int(data.get("page_count") or 0)
    return data


class ParseCacheStore:
    def __init__(
        self, backend: Any = None, *, projects_root: str | Path | None = None, assets_repo: Any = None
    ) -> None:
        self.backend = None
        self.assets_repo = None
        if assets_repo is not None:
            self.assets_repo = assets_repo
        elif projects_root is not None:
            from core.storage.assets_db import AssetPoolRepository

            self.assets_repo = AssetPoolRepository(Path(projects_root))
        elif backend is not None:
            if isinstance(backend, str):
                from core.storage.postgres.backend import PostgresBackend

                backend = PostgresBackend(backend)
            self.backend = backend
        else:
            dsn = os.environ.get("GAW_DATABASE_URL") or os.environ.get("GAW_POSTGRES_DSN") or ""
            if (os.environ.get("GAW_DB_BACKEND") or "").strip().lower() == "postgres" or dsn:
                from core.storage.postgres.backend import PostgresBackend

                self.backend = PostgresBackend(dsn or None)
            else:
                from core.storage.assets_db import AssetPoolRepository

                self.assets_repo = AssetPoolRepository(Path("projects"))

    @staticmethod
    def validate(org_id: str, file_sha256: str, parser_id: str, parser_version: str, ocr_profile: str) -> str:
        org = str(org_id or "").strip()
        if not org:
            raise InvalidInputError("org_id 不能为空", field="org_id")
        sha = str(file_sha256 or "").strip().lower()
        if len(sha) != 64 or any(ch not in "0123456789abcdef" for ch in sha):
            raise InvalidInputError("file_sha256 不合法", field="file_sha256")
        for value, field in (
            (parser_id, "parser_id"),
            (parser_version, "parser_version"),
            (ocr_profile, "ocr_profile"),
        ):
            if not str(value or "").strip():
                raise InvalidInputError(f"{field} 不能为空", field=field)
        return org

    @staticmethod
    def _pg_scope(org_id: str) -> Scope:
        return Scope(project_id="PARSE_CACHE", lot_id="PARSE_CACHE", org_id=org_id)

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
        org = self.validate(org_id, file_sha256, parser_id, parser_version, ocr_profile)
        if self.backend is not None:
            with self.backend.scoped_transaction(self._pg_scope(org), "parse_cache") as conn:
                row = conn.execute(
                    """SELECT * FROM gaw_assets.parse_result_cache
                       WHERE org_id=%s AND file_sha256=%s AND parser_id=%s
                         AND parser_version=%s AND ocr_profile=%s LIMIT 1""",
                    (org, file_sha256.lower(), parser_id, parser_version, ocr_profile),
                ).fetchone()
                if row is not None and increment_hit:
                    conn.execute(
                        """UPDATE gaw_assets.parse_result_cache SET hit_count=hit_count+1
                           WHERE org_id=%s AND file_sha256=%s AND parser_id=%s
                             AND parser_version=%s AND ocr_profile=%s""",
                        (org, file_sha256.lower(), parser_id, parser_version, ocr_profile),
                    )
                    row = conn.execute(
                        """SELECT * FROM gaw_assets.parse_result_cache
                           WHERE org_id=%s AND file_sha256=%s AND parser_id=%s
                             AND parser_version=%s AND ocr_profile=%s LIMIT 1""",
                        (org, file_sha256.lower(), parser_id, parser_version, ocr_profile),
                    ).fetchone()
            return _parse_row(row)
        self.assets_repo.initialize()
        with self.assets_repo._connection(write=increment_hit) as conn:
            row = conn.execute(
                """SELECT * FROM parse_result_cache
                   WHERE org_id=? AND file_sha256=? AND parser_id=?
                     AND parser_version=? AND ocr_profile=? LIMIT 1""",
                (org, file_sha256.lower(), parser_id, parser_version, ocr_profile),
            ).fetchone()
            if row is not None and increment_hit:
                conn.execute(
                    """UPDATE parse_result_cache SET hit_count=hit_count+1
                       WHERE org_id=? AND file_sha256=? AND parser_id=?
                         AND parser_version=? AND ocr_profile=?""",
                    (org, file_sha256.lower(), parser_id, parser_version, ocr_profile),
                )
                row = conn.execute(
                    """SELECT * FROM parse_result_cache
                       WHERE org_id=? AND file_sha256=? AND parser_id=?
                         AND parser_version=? AND ocr_profile=? LIMIT 1""",
                    (org, file_sha256.lower(), parser_id, parser_version, ocr_profile),
                ).fetchone()
        return _parse_row(row)

    def store(self, record: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        data = dict(record or {})
        data.update(kwargs)
        org = self.validate(
            data.get("org_id", "default"),
            data.get("file_sha256", ""),
            data.get("parser_id", ""),
            data.get("parser_version", ""),
            data.get("ocr_profile", ""),
        )
        report = data.get("page_report_json")
        if report is None:
            report = json.dumps(data.get("page_report") or {}, ensure_ascii=False)
        elif not isinstance(report, str):
            report = json.dumps(report, ensure_ascii=False)
        payload = {
            "org_id": org,
            "file_sha256": str(data["file_sha256"]).lower(),
            "parser_id": str(data["parser_id"]),
            "parser_version": str(data["parser_version"]),
            "ocr_profile": str(data["ocr_profile"]),
            "evidence_index_blob_key": str(data["evidence_index_blob_key"]),
            "page_report_json": report,
            "page_count": int(data.get("page_count") or 0),
            "origin_log_id": str(data["origin_log_id"]),
            "hit_count": int(data.get("hit_count") or 0),
            "created_at": str(data.get("created_at") or _iso()),
            "expires_at": str(data.get("expires_at") or _iso(datetime.now(UTC) + timedelta(days=7))),
        }
        if self.backend is not None:
            with self.backend.scoped_transaction(self._pg_scope(org), "parse_cache") as conn:
                conn.execute(
                    """INSERT INTO gaw_assets.parse_result_cache(
                           org_id,file_sha256,parser_id,parser_version,ocr_profile,
                           evidence_index_blob_key,page_report_json,page_count,
                           origin_log_id,hit_count,created_at,expires_at)
                       VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (org_id,file_sha256,parser_id,parser_version,ocr_profile)
                       DO UPDATE SET evidence_index_blob_key=EXCLUDED.evidence_index_blob_key,
                           page_report_json=EXCLUDED.page_report_json,
                           page_count=EXCLUDED.page_count,
                           origin_log_id=EXCLUDED.origin_log_id,
                           expires_at=EXCLUDED.expires_at""",
                    tuple(payload[key] for key in _CACHE_FIELDS),
                )
        else:
            self.assets_repo.initialize()
            with self.assets_repo._connection(write=True) as conn:
                conn.execute(
                    """INSERT INTO parse_result_cache(
                           org_id,file_sha256,parser_id,parser_version,ocr_profile,
                           evidence_index_blob_key,page_report_json,page_count,
                           origin_log_id,hit_count,created_at,expires_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT (org_id,file_sha256,parser_id,parser_version,ocr_profile)
                       DO UPDATE SET evidence_index_blob_key=excluded.evidence_index_blob_key,
                           page_report_json=excluded.page_report_json,
                           page_count=excluded.page_count,
                           origin_log_id=excluded.origin_log_id,
                           expires_at=excluded.expires_at""",
                    tuple(payload[key] for key in _CACHE_FIELDS),
                )
        return payload

    def delete(self, org_id: str, file_sha256: str, parser_id: str, parser_version: str, ocr_profile: str) -> bool:
        org = self.validate(org_id, file_sha256, parser_id, parser_version, ocr_profile)
        if self.backend is not None:
            with self.backend.scoped_transaction(self._pg_scope(org), "parse_cache") as conn:
                cur = conn.execute(
                    """DELETE FROM gaw_assets.parse_result_cache
                       WHERE org_id=%s AND file_sha256=%s AND parser_id=%s
                         AND parser_version=%s AND ocr_profile=%s""",
                    (org, file_sha256.lower(), parser_id, parser_version, ocr_profile),
                )
                return int(cur.rowcount or 0) > 0
        self.assets_repo.initialize()
        with self.assets_repo._connection(write=True) as conn:
            cur = conn.execute(
                """DELETE FROM parse_result_cache
                   WHERE org_id=? AND file_sha256=? AND parser_id=?
                     AND parser_version=? AND ocr_profile=?""",
                (org, file_sha256.lower(), parser_id, parser_version, ocr_profile),
            )
            return int(cur.rowcount or 0) > 0


__all__ = ["ParseCacheStore"]
