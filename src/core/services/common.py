"""Shared service helpers for trusted scope and idempotent operations."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from core.errors import IdempotencyConflictError, InvalidInputError
from core.models import ActorContext, Scope
from core.storage.business import open_scoped_repository as load_repo
from core.storage.repository import Repository


def request_digest(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def find_idempotent(
    repo: Repository,
    scope: Scope,
    *,
    event_type: str,
    operation_key: str,
    actor: ActorContext,
    digest: str,
) -> sqlite3.Row | None:
    row = repo.find_operation(
        scope, event_type=event_type, operation_key=operation_key, operator=actor.operator
    )
    if row is None:
        return None
    if row["request_digest"] and row["request_digest"] != digest:
        raise IdempotencyConflictError("同一 operation_key 提交了不同请求内容")
    return row


def require_actor(actor: ActorContext) -> None:
    if not actor or not actor.operator:
        raise InvalidInputError("缺少受信操作者身份")


def safe_id(value: str) -> str:
    if not value or any(ch in value for ch in "/\\") or value in {".", ".."}:
        raise InvalidInputError("标识符含非法路径字符")
    return value
