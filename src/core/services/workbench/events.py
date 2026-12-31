"""Unified append-only workspace_events bus and read-only SSE source."""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, cast

from core.errors import InvalidInputError
from core.models import ActorContext, Scope
from core.services.workbench.repository import WorkbenchRepository, iso, json_dump, json_load, new_id

_LOGGER = logging.getLogger(__name__)

WorkspaceEventType = Literal[
    "tender.updated", "deviation.updated", "draft.updated", "vendor.updated",
    "gaps.updated", "template.updated", "style.updated", "review.updated",
    "human_lock.changed",
]
WorkspaceModule = Literal[
    "tender", "deviation", "draft", "vendors", "gaps", "template", "style", "review",
]
_EVENT_TYPES = frozenset({
    "tender.updated", "deviation.updated", "draft.updated", "vendor.updated",
    "gaps.updated", "template.updated", "style.updated", "review.updated",
    "human_lock.changed",
})
_MODULES = frozenset({"tender", "deviation", "draft", "vendors", "gaps", "template", "style", "review"})
_NUMERIC_SUFFIXES = ("_count", "_revision", "_version", "_rounds", "_bytes", "_ms")
_SAFE_NUMERIC_KEYS = frozenset({
    "assembled_chapters", "circuit_breaker", "human_uploaded", "human_locked",
    "changed_count", "locked_skipped", "registered_count", "confirmed_count",
    "bound_count", "applied_count", "finding_count", "gap_count", "event_count",
    "slot_version", "revision",
})
_SAFE_STRING_KEYS = frozenset({
    "profile_id", "profile", "action_id", "module", "module_id", "project_id", "lot_id",
    "status", "state", "code", "kind", "stage", "reason_code", "artifact_sha256",
    "event_type", "plan_id", "template_id", "request_id", "run_id", "audit_id",
    "source_doc_id", "role", "command",
})
_SAFE_STRING_RE = re.compile(r"^[A-Za-z0-9._-]{1,48}$")
_SAFE_ID_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*(?:_id|_sha256|_hash)$")
_SAFE_NUMERIC_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*(?:" + "|".join(_NUMERIC_SUFFIXES) + r")$")
_SAFE_FORBIDDEN_VALUE = ("sk-", "ghp_", "AKIA", "Bearer ", "://", "=")


def sanitize_summary(value: Any, *, depth: int = 0) -> Any:
    """Strict whitelist projection; unknown/sensitive keys and non-scalars are dropped."""
    if depth > 2 or not isinstance(value, dict):
        return None
    cleaned: dict[str, Any] = {}
    for key, item in value.items():
        key_text = str(key)
        if isinstance(item, (bool, int)):
            if key_text in _SAFE_NUMERIC_KEYS or _SAFE_NUMERIC_KEY_RE.fullmatch(key_text):
                cleaned[key_text] = item
            continue
        if isinstance(item, str):
            if key_text not in _SAFE_STRING_KEYS and not _SAFE_ID_KEY_RE.fullmatch(key_text):
                continue
            text = item.strip()
            if not _SAFE_STRING_RE.fullmatch(text):
                continue
            if any(token in text for token in _SAFE_FORBIDDEN_VALUE):
                continue
            cleaned[key_text] = text
    return cleaned

@dataclass(frozen=True)
class WorkspaceEventRecord:
    org_id: str
    project_id: str
    lot_id: str
    revision: int
    event_id: str
    event_type: str
    module: str
    target_ids: tuple[str, ...] = ()
    summary: dict[str, Any] = field(default_factory=dict)
    actor_type: str = "human"
    actor_id: str = "local_user"
    delegated_by: str | None = None
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "org_id": self.org_id, "project_id": self.project_id, "lot_id": self.lot_id,
            "revision": self.revision, "event_id": self.event_id,
            "event_type": self.event_type, "module": self.module,
            "target_ids": list(self.target_ids), "summary": dict(self.summary),
            "actor_type": self.actor_type, "actor_id": self.actor_id,
            "delegated_by": self.delegated_by, "created_at": self.created_at,
        }

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)

    def model_dump(self) -> dict[str, Any]:
        return self.to_dict()


@dataclass(frozen=True)
class WorkspaceEventPage:
    items: list[WorkspaceEventRecord]
    latest_revision: int
    min_retained_revision: int = 1
    has_more: bool = False

    @property
    def events(self) -> list[WorkspaceEventRecord]:
        return self.items

    def to_dict(self) -> dict[str, Any]:
        return {
            "items": [item.to_dict() for item in self.items],
            "events": [item.to_dict() for item in self.items],
            "latest_revision": self.latest_revision,
            "min_retained_revision": self.min_retained_revision,
            "has_more": self.has_more,
        }

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def model_dump(self) -> dict[str, Any]:
        return self.to_dict()


class WorkspaceEventBus(Protocol):
    def emit(self, conn: Any, scope: Scope, actor: ActorContext, *,
             event_type: WorkspaceEventType, module: WorkspaceModule,
             target_ids: list[str] | tuple[str, ...] | Any,
             summary: dict[str, Any] | None = None) -> WorkspaceEventRecord: ...
    def list_after(self, scope: Scope, actor: ActorContext, *, after_revision: int = 0,
                   limit: int = 100) -> WorkspaceEventPage: ...
    def latest_revision(self, scope: Scope, actor: ActorContext) -> int: ...


class SqliteWorkspaceEventBus:
    """Single-node transaction-coupled implementation (portable to PG LISTEN/NOTIFY)."""
    def __init__(self, repo: WorkbenchRepository) -> None:
        self.repo = repo

    def emit(self, conn: Any, scope: Scope, actor: ActorContext, *,
             event_type: WorkspaceEventType, module: WorkspaceModule,
             target_ids: list[str] | tuple[str, ...] | Any,
             summary: dict[str, Any] | None = None) -> WorkspaceEventRecord:
        if event_type not in _EVENT_TYPES:
            raise InvalidInputError("事件类型不合法", field="event_type")
        if module not in _MODULES:
            raise InvalidInputError("事件模块不合法", field="module")
        try:
            conn.execute(
                "CREATE TRIGGER IF NOT EXISTS workspace_events_no_update "
                "BEFORE UPDATE ON workspace_events BEGIN "
                "SELECT RAISE(ABORT, 'workspace_events is append-only'); END")
            conn.execute(
                "CREATE TRIGGER IF NOT EXISTS workspace_events_no_delete "
                "BEFORE DELETE ON workspace_events BEGIN "
                "SELECT RAISE(ABORT, 'workspace_events is append-only'); END")
        except Exception as exc:
            _LOGGER.warning("workspace_events_trigger_ensure_failed %s", type(exc).__name__)
        row = conn.execute(
            "SELECT COALESCE(MAX(revision),0)+1 AS next_revision FROM workspace_events "
            "WHERE project_id=? AND lot_id=?", (scope.project_id, scope.lot_id)).fetchone()
        revision = int(row["next_revision"] if row is not None else 1)
        event_id = new_id("EVT")
        created_at = iso()
        org_id = str(getattr(scope, "org_id", "default") or "default")
        actor_type = str(getattr(actor, "actor_type", "human") or "human")
        if actor_type not in {"human", "agent", "service", "worker"}:
            actor_type = "service"
        actor_id = str(getattr(actor, "operator", "local_user") or "local_user")
        delegated_by = getattr(actor, "delegated_by", None)
        targets = [str(item) for item in (target_ids or []) if str(item).strip()][:100]
        safe_summary = sanitize_summary(summary or {}) or {}
        conn.execute(
            "INSERT INTO workspace_events(org_id,project_id,lot_id,revision,event_id,event_type,"
            "module,target_ids_json,summary_json,actor_type,actor_id,delegated_by,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (org_id, scope.project_id, scope.lot_id, revision, event_id, event_type, module,
             json_dump(targets), json_dump(safe_summary), actor_type, actor_id,
             str(delegated_by) if delegated_by else None, created_at),
        )
        return WorkspaceEventRecord(
            org_id=org_id, project_id=scope.project_id, lot_id=scope.lot_id,
            revision=revision, event_id=event_id, event_type=event_type, module=module,
            target_ids=tuple(targets), summary=cast(dict[str, Any], safe_summary),
            actor_type=actor_type, actor_id=actor_id,
            delegated_by=str(delegated_by) if delegated_by else None, created_at=created_at,
        )

    @staticmethod
    def _record(row: Any) -> WorkspaceEventRecord:
        return WorkspaceEventRecord(
            org_id=str(row["org_id"]), project_id=str(row["project_id"]),
            lot_id=str(row["lot_id"]), revision=int(row["revision"]),
            event_id=str(row["event_id"]), event_type=str(row["event_type"]),
            module=str(row["module"]),
            target_ids=tuple(str(item) for item in (json_load(row["target_ids_json"], []) or [])),
            summary=cast(dict[str, Any], json_load(row["summary_json"], {}) or {}),
            actor_type=str(row["actor_type"]), actor_id=str(row["actor_id"]),
            delegated_by=row["delegated_by"], created_at=str(row["created_at"]),
        )

    def min_retained_revision(self, scope: Scope, actor: ActorContext) -> int:
        raw = (os.environ.get("GAW_EVENT_MIN_RETAINED_REVISION") or "").strip()
        if raw.isdigit() and int(raw) >= 1:
            return int(raw)
        with self.repo.open_readonly(scope, actor) as (_paths, conn, _repo):
            row = conn.execute(
                "SELECT MIN(revision) AS first_rev FROM workspace_events "
                "WHERE project_id=? AND lot_id=?", (scope.project_id, scope.lot_id)).fetchone()
            if row is None or row["first_rev"] is None:
                return 1
            return int(row["first_rev"])

    def list_after(self, scope: Scope, actor: ActorContext, *, after_revision: int = 0,
                   limit: int = 100) -> WorkspaceEventPage:
        if not isinstance(after_revision, int) or isinstance(after_revision, bool) or after_revision < 0:
            raise InvalidInputError("after_revision 必须是非负整数", field="after_revision")
        limit = max(1, min(int(limit or 100), 500))
        with self.repo.open_readonly(scope, actor) as (_paths, conn, _repo):
            rows = conn.execute(
                "SELECT * FROM workspace_events WHERE project_id=? AND lot_id=? AND revision>? "
                "ORDER BY revision ASC LIMIT ?",
                (scope.project_id, scope.lot_id, after_revision, limit + 1)).fetchall()
            latest = conn.execute(
                "SELECT COALESCE(MAX(revision),0) AS latest_revision FROM workspace_events "
                "WHERE project_id=? AND lot_id=?", (scope.project_id, scope.lot_id)).fetchone()
            latest_revision = int(latest["latest_revision"]) if latest is not None else 0
        has_more = len(rows) > limit
        items = [self._record(row) for row in rows[:limit]]
        return WorkspaceEventPage(items=items, latest_revision=latest_revision,
                                  min_retained_revision=self.min_retained_revision(scope, actor),
                                  has_more=has_more)

    def latest_revision(self, scope: Scope, actor: ActorContext) -> int:
        with self.repo.open_readonly(scope, actor) as (_paths, conn, _repo):
            row = conn.execute(
                "SELECT COALESCE(MAX(revision),0) AS latest_revision FROM workspace_events "
                "WHERE project_id=? AND lot_id=?", (scope.project_id, scope.lot_id)).fetchone()
            return int(row["latest_revision"]) if row is not None else 0
