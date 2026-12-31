"""Small server-side ACL port used by API/MCP adapters.

Phase 2a local mode keeps the in-process policy; a deployment that enables
strict ACLs must explicitly grant subject/scope capabilities.  The policy is
never derived from request bodies, MCP tool arguments or ActorContext defaults.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

from core.errors import ScopeDeniedError
from core.models import ActorContext, Scope

_ACL_SCOPE = Scope(project_id="ACL", lot_id="LOT-01")
_AGENT_FORBIDDEN_ACTIONS = frozenset({"gate.override", "org.manage", "settings.manage"})


@dataclass(frozen=True)
class Grant:
    project_id: str
    lot_id: str
    capabilities: frozenset[str]


class AccessControl:
    def __init__(self, *, enforce: bool = False, backend: object | None = None) -> None:
        self.enforce = enforce
        self.backend = backend
        self._lock = threading.RLock()
        self._grants: dict[str, list[Grant]] = {}
        self._global: dict[str, frozenset[str]] = {}

    def grant_global(self, subject_id: str, *capabilities: str) -> None:
        if self.backend is not None:
            with self.backend.scoped_transaction(_ACL_SCOPE, subject_id) as conn:
                conn.execute(
                    """INSERT INTO gaw_business.acl_grants(subject_id,project_id,lot_id,capabilities_json)
                       VALUES(%s,'*','*',%s::jsonb)
                       ON CONFLICT (subject_id,project_id,lot_id)
                       DO UPDATE SET capabilities_json=EXCLUDED.capabilities_json""",
                    (subject_id, __import__("json").dumps(list(capabilities))),
                )
            return
        with self._lock:
            self._global[subject_id] = self._global.get(subject_id, frozenset()) | frozenset(capabilities)

    def authorize_global(self, actor: ActorContext, action: str) -> None:
        if actor.actor_type == "agent" and action in _AGENT_FORBIDDEN_ACTIONS:
            raise ScopeDeniedError("Agent 无权执行该操作", field="actor_type", details={"action": action})
        if not self.enforce:
            return
        if self.backend is not None:
            with self.backend.scoped_transaction(_ACL_SCOPE, actor.operator) as conn:
                row = conn.execute(
                    """SELECT capabilities_json FROM gaw_business.acl_grants
                       WHERE subject_id=%s AND project_id='*' AND lot_id='*' LIMIT 1""",
                    (actor.operator,),
                ).fetchone()
            caps = row["capabilities_json"] if row is not None else []
            if action in caps or "*" in caps:
                return
            raise ScopeDeniedError(f"主体 {actor.operator} 无权执行 {action}", field="capability")
        with self._lock:
            caps = self._global.get(actor.operator, frozenset())
        if action not in caps and "*" not in caps:
            raise ScopeDeniedError(f"主体 {actor.operator} 无权执行 {action}", field="capability")

    def grant(self, subject_id: str, scope: Scope, *capabilities: str) -> None:
        if self.backend is not None:
            with self.backend.scoped_transaction(scope, subject_id) as conn:
                conn.execute(
                    """INSERT INTO gaw_business.acl_grants(subject_id,project_id,lot_id,capabilities_json)
                       VALUES(%s,%s,%s,%s::jsonb)
                       ON CONFLICT (subject_id,project_id,lot_id)
                       DO UPDATE SET capabilities_json=EXCLUDED.capabilities_json""",
                    (subject_id, scope.project_id, scope.lot_id, __import__("json").dumps(list(capabilities))),
                )
            return
        with self._lock:
            self._grants.setdefault(subject_id, []).append(
                Grant(scope.project_id, scope.lot_id, frozenset(capabilities))
            )

    def revoke(self, subject_id: str, scope: Scope | None = None) -> None:
        """Revoke grants for a subject selected by trusted server-side administration."""
        if self.backend is not None:
            with self.backend.scoped_transaction(scope or _ACL_SCOPE, subject_id) as conn:
                if scope is None:
                    conn.execute("DELETE FROM gaw_business.acl_grants WHERE subject_id=%s", (subject_id,))
                else:
                    conn.execute(
                        "DELETE FROM gaw_business.acl_grants WHERE subject_id=%s AND project_id=%s AND lot_id IN (%s,'*')",
                        (subject_id, scope.project_id, scope.lot_id),
                    )
            return
        with self._lock:
            if scope is None:
                self._grants.pop(subject_id, None)
                return
            self._grants[subject_id] = [
                grant
                for grant in self._grants.get(subject_id, [])
                if not (grant.project_id == scope.project_id and grant.lot_id in {scope.lot_id, "*"})
            ]

    def has_global_capability(self, actor: ActorContext, capability: str) -> bool:
        if not self.enforce:
            return actor.actor_type == "human"
        if self.backend is not None:
            with self.backend.scoped_transaction(_ACL_SCOPE, actor.operator) as conn:
                row = conn.execute(
                    """SELECT 1 FROM gaw_business.acl_grants
                       WHERE subject_id=%s AND project_id='*'
                         AND (capabilities_json ? %s OR capabilities_json ? '*') LIMIT 1""",
                    (actor.operator, capability),
                ).fetchone()
                return row is not None
        with self._lock:
            caps = self._global.get(actor.operator, frozenset())
        return capability in caps or "*" in caps

    def list_managed_project_ids(self, actor: ActorContext) -> list[str]:
        if not self.enforce:
            return []
        if self.backend is not None:
            with self.backend.scoped_transaction(_ACL_SCOPE, actor.operator) as conn:
                rows = conn.execute(
                    """SELECT DISTINCT project_id FROM gaw_business.acl_grants
                       WHERE subject_id=%s AND project_id<>'*'
                         AND (capabilities_json ? 'project.manage' OR capabilities_json ? '*')""",
                    (actor.operator,),
                ).fetchall()
                return sorted(str(row["project_id"]) for row in rows)
        with self._lock:
            return sorted({grant.project_id for grant in self._grants.get(actor.operator, [])
                           if "project.manage" in grant.capabilities or "*" in grant.capabilities})

    def has_capability(self, actor: ActorContext, capability: str) -> bool:
        """Return whether the subject is granted a capability anywhere.

        Used only for capability projection (``whoami``), never for a
        project-scoped mutation; live mutations still call ``authorize``.
        """
        if not self.enforce:
            return actor.actor_type == "human" and capability in {"project", "project.manage"}
        if self.backend is not None:
            with self.backend.scoped_transaction(_ACL_SCOPE, actor.operator) as conn:
                row = conn.execute(
                    """SELECT 1 FROM gaw_business.acl_grants
                       WHERE subject_id=%s AND capabilities_json ? %s LIMIT 1""",
                    (actor.operator, capability),
                ).fetchone()
                if row is not None:
                    return True
                row = conn.execute(
                    """SELECT 1 FROM gaw_business.acl_grants
                       WHERE subject_id=%s AND capabilities_json ? '*' LIMIT 1""",
                    (actor.operator,),
                ).fetchone()
                return row is not None
        with self._lock:
            caps = self._global.get(actor.operator, frozenset())
            if capability in caps or "*" in caps:
                return True
            return any(capability in grant.capabilities or "*" in grant.capabilities
                       for grant in self._grants.get(actor.operator, []))

    def authorize_project(self, actor: ActorContext, project_id: str, capability: str) -> None:
        if actor.actor_type == "agent" and capability in _AGENT_FORBIDDEN_ACTIONS:
            raise ScopeDeniedError("Agent 无权执行该操作", field="actor_type", details={"action": capability})
        if not self.enforce:
            return
        if self.backend is not None:
            with self.backend.scoped_transaction(Scope(project_id=project_id, lot_id="LOT-01"), actor.operator) as conn:
                row = conn.execute(
                    """SELECT 1 FROM gaw_business.acl_grants
                       WHERE subject_id=%s AND (project_id=%s OR project_id='*')
                         AND (capabilities_json ? %s OR capabilities_json ? '*') LIMIT 1""",
                    (actor.operator, project_id, capability),
                ).fetchone()
            if row is not None:
                return
        else:
            with self._lock:
                grants = self._grants.get(actor.operator, [])
            if any(grant.project_id == project_id
                   and (capability in grant.capabilities or "*" in grant.capabilities)
                   for grant in grants):
                return
            with self._lock:
                caps = self._global.get(actor.operator, frozenset())
            if capability in caps or "*" in caps:
                return
        raise ScopeDeniedError(
            f"主体 {actor.operator} 无权执行 {capability}", field="capability",
            details={"project_id": project_id, "action": capability},
        )

    def visible_project(self, actor: ActorContext, project_id: str) -> bool:
        if not self.enforce:
            return True
        if self.backend is not None:
            with self.backend.scoped_transaction(Scope(project_id=project_id, lot_id="LOT-01"), actor.operator) as conn:
                row = conn.execute(
                    """SELECT 1 FROM gaw_business.acl_grants
                       WHERE subject_id=%s AND project_id=%s
                         AND (capabilities_json ? 'lot.read' OR capabilities_json ? '*')
                       LIMIT 1""",
                    (actor.operator, project_id),
                ).fetchone()
            return row is not None
        with self._lock:
            return any(
                grant.project_id == project_id and ("lot.read" in grant.capabilities or "*" in grant.capabilities)
                for grant in self._grants.get(actor.operator, [])
            )

    def allowed(self, actor: ActorContext, scope: Scope, action: str) -> bool:
        if not self.enforce:
            return True
        try:
            self.authorize(actor, scope, action)
            return True
        except ScopeDeniedError:
            return False

    def authorize(self, actor: ActorContext, scope: Scope, action: str) -> None:
        if actor.actor_type == "agent" and action in _AGENT_FORBIDDEN_ACTIONS:
            raise ScopeDeniedError("Agent 无权执行该操作", field="actor_type", details={"action": action})
        if not self.enforce:
            return
        if self.backend is not None:
            with self.backend.scoped_transaction(scope, actor.operator) as conn:
                row = conn.execute(
                    """SELECT capabilities_json FROM gaw_business.acl_grants
                       WHERE subject_id=%s AND project_id=%s AND lot_id IN (%s,'*')""",
                    (actor.operator, scope.project_id, scope.lot_id),
                ).fetchone()
            if row is not None:
                caps = row["capabilities_json"]
                if action in caps or "*" in caps:
                    return
            raise ScopeDeniedError(
                f"主体 {actor.operator} 无权执行 {action}",
                field="scope",
                details={"project_id": scope.project_id, "lot_id": scope.lot_id, "action": action},
            )
        with self._lock:
            grants = self._grants.get(actor.operator, [])
            for grant in grants:
                if grant.project_id != scope.project_id:
                    continue
                if grant.lot_id not in {scope.lot_id, "*"}:
                    continue
                if action in grant.capabilities or "*" in grant.capabilities:
                    return
        raise ScopeDeniedError(
            f"主体 {actor.operator} 无权执行 {action}",
            field="scope",
            details={"project_id": scope.project_id, "lot_id": scope.lot_id, "action": action},
        )
