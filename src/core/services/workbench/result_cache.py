"""Scoped deterministic LLM result cache (V1.3 REQ-08).

Rows live in ``workbench_llm_result_cache``; every key embeds the full model,
prompt and context fingerprint.  Hits are only served when a real
``origin_log_id`` with ``status='ok'``, ``cache_hit=false`` and non-zero input
tokens still exists in this exact project/lot.  A hit never fabricates tokens.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from core.errors import InvalidInputError
from core.models import Scope
from core.storage.business import db_bool

MAX_ENTRIES = 500
MAX_TOTAL_BYTES = 32 * 1024 * 1024
MAX_ITEM_BYTES = 2 * 1024 * 1024

# ``visual_image`` (V1.4 REQ-02) caches one embedded-image vision extraction per
# ``image_sha256``.  It is still scoped to the exact project/lot and still needs
# a live real ``origin_log_id``, so a hit can never fabricate tokens or leak a
# picture reading across projects/lots.
NAMESPACES = frozenset({"tender_batch", "review_slice", "copilot_quick", "visual_image"})


def cache_key(*, namespace: str, scope: Scope, provider_id: str, model_id: str,
              thinking: str, schema_version: str, prompt_version: str,
              prompt_override_sha12: str, context_fp: str, input_sha256: str) -> str:
    if namespace not in NAMESPACES:
        raise InvalidInputError("缓存命名空间不合法", field="cache_namespace")
    payload = [namespace, scope.project_id, scope.lot_id, provider_id, model_id,
               thinking, schema_version, prompt_version, prompt_override_sha12,
               context_fp, input_sha256]
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def text_sha(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


class WorkbenchResultCache:
    def __init__(self, conn: Any, scope: Scope, *,
                 max_entries: int = MAX_ENTRIES,
                 max_total_bytes: int = MAX_TOTAL_BYTES,
                 max_item_bytes: int = MAX_ITEM_BYTES) -> None:
        self.conn = conn
        self.scope = scope
        self.max_entries = max_entries
        self.max_total_bytes = max_total_bytes
        self.max_item_bytes = max_item_bytes

    def _origin_alive(self, origin_log_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM llm_invocation_logs WHERE project_id=? AND lot_id=? AND log_id=? "
            "AND status='ok' AND cache_hit=? AND input_tokens>0",
            (self.scope.project_id, self.scope.lot_id, origin_log_id,
             db_bool(self.conn, False)),
        ).fetchone()
        return row is not None

    def invalidate(self, namespace: str, key: str) -> None:
        """Remove one dirty entry so the caller can fall back to a real call."""
        self._delete(namespace, key)

    def _delete(self, namespace: str, key: str) -> None:
        self.conn.execute(
            "DELETE FROM workbench_llm_result_cache WHERE project_id=? AND lot_id=? "
            "AND cache_namespace=? AND cache_key=?",
            (self.scope.project_id, self.scope.lot_id, namespace, key),
        )

    def fetch(self, namespace: str, key: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT result_json,result_bytes,origin_log_id,expires_at FROM workbench_llm_result_cache "
            "WHERE project_id=? AND lot_id=? AND cache_namespace=? AND cache_key=?",
            (self.scope.project_id, self.scope.lot_id, namespace, key),
        ).fetchone()
        if row is None:
            return None
        from core.services.workbench.repository import iso
        if str(row["expires_at"]) <= iso():
            self._delete(namespace, key)
            return None
        origin = str(row["origin_log_id"] or "")
        if not origin or not self._origin_alive(origin):
            self._delete(namespace, key)
            return None
        raw = row["result_json"]
        try:
            payload = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            self._delete(namespace, key)
            return None
        if not isinstance(payload, dict):
            self._delete(namespace, key)
            return None
        self.conn.execute(
            "UPDATE workbench_llm_result_cache SET hit_count=hit_count+1,last_hit_at=? "
            "WHERE project_id=? AND lot_id=? AND cache_namespace=? AND cache_key=?",
            (iso(), self.scope.project_id, self.scope.lot_id, namespace, key),
        )
        return {"result": payload, "origin_log_id": origin}

    def fetch_validated(
        self, namespace: str, key: str, validate: Callable[[dict[str, Any]], Any],
    ) -> dict[str, Any] | None:
        """Fetch and schema-check one entry; invalid payloads are invalidated.

        A cached model output that no longer matches the current schema must
        never be served, and leaving the dirty row would keep poisoning later
        calls, so it is deleted here before the caller falls back to a real call.
        """
        cached = self.fetch(namespace, key)
        if cached is None:
            return None
        result = cached.get("result")
        if not isinstance(result, dict):
            self.invalidate(namespace, key)
            return None
        try:
            validate(result)
        except Exception:
            self.invalidate(namespace, key)
            return None
        return cached

    def store(self, namespace: str, key: str, result: dict[str, Any], *,
              provider_id: str, model_id: str, thinking: str,
              schema_version: str, prompt_version: str,
              prompt_override_sha12: str, origin_log_id: str,
              ttl_seconds: int | None = None) -> bool:
        if not origin_log_id or not self._origin_alive(origin_log_id):
            return False
        payload = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(payload) > self.max_item_bytes:
            return False
        from core.services.workbench.repository import iso
        now = datetime.now(UTC)
        expires = iso(now + timedelta(seconds=ttl_seconds) if ttl_seconds else now + timedelta(days=30))
        self.conn.execute(
            """INSERT INTO workbench_llm_result_cache(
                   project_id,lot_id,cache_namespace,cache_key,provider_id,model_id,thinking,
                   schema_version,prompt_version,prompt_override_sha12,result_json,result_bytes,
                   origin_log_id,hit_count,created_at,expires_at,last_hit_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?,?)
               ON CONFLICT(project_id,lot_id,cache_namespace,cache_key) DO UPDATE SET
                   provider_id=excluded.provider_id,model_id=excluded.model_id,
                   thinking=excluded.thinking,schema_version=excluded.schema_version,
                   prompt_version=excluded.prompt_version,
                   prompt_override_sha12=excluded.prompt_override_sha12,
                   result_json=excluded.result_json,result_bytes=excluded.result_bytes,
                   origin_log_id=excluded.origin_log_id,created_at=excluded.created_at,
                   expires_at=excluded.expires_at,last_hit_at=excluded.last_hit_at""",
            (self.scope.project_id, self.scope.lot_id, namespace, key,
             provider_id, model_id, thinking, schema_version, prompt_version,
             prompt_override_sha12, payload.decode("utf-8"), len(payload),
             origin_log_id, iso(), expires, iso()),
        )
        self._enforce_limits()
        return True

    def _enforce_limits(self) -> None:
        from core.services.workbench.repository import iso
        self.conn.execute(
            "DELETE FROM workbench_llm_result_cache WHERE project_id=? AND lot_id=? AND expires_at<=?",
            (self.scope.project_id, self.scope.lot_id, iso()),
        )
        total = self.conn.execute(
            "SELECT COUNT(*) AS n,COALESCE(SUM(result_bytes),0) AS b FROM workbench_llm_result_cache "
            "WHERE project_id=? AND lot_id=?",
            (self.scope.project_id, self.scope.lot_id),
        ).fetchone()
        count, size = int(total["n"]), int(total["b"])
        if count <= self.max_entries and size <= self.max_total_bytes:
            return
        for row in self.conn.execute(
            "SELECT cache_namespace,cache_key,result_bytes FROM workbench_llm_result_cache "
            "WHERE project_id=? AND lot_id=? ORDER BY last_hit_at ASC",
            (self.scope.project_id, self.scope.lot_id),
        ).fetchall():
            if count <= self.max_entries and size <= self.max_total_bytes:
                break
            self._delete(str(row["cache_namespace"]), str(row["cache_key"]))
            count -= 1
            size -= int(row["result_bytes"])
