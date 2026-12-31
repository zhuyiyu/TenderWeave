"""Actions used to authorize the existing lot HTTP routes before body intake."""

from typing import Literal

from core.models import ActorContext, Scope
from core.security.access import AccessControl

MUTATING_METHODS = frozenset({"POST", "PATCH", "PUT", "DELETE"})
_AUTH_LIFECYCLE_PATHS = frozenset({
    "/api/v1/auth/login",
    "/api/v1/auth/cli-session",
    "/api/v1/auth/logout",
    "/api/v1/auth/pair",
})
AUTH_LIFECYCLE_PATHS = _AUTH_LIFECYCLE_PATHS
ReviewAction = Literal["review.finding.dispose", "lot.policy.set"]
DISPOSE_FINDING: ReviewAction = "review.finding.dispose"
SET_LOT_POLICY: ReviewAction = "lot.policy.set"


def require_review_confirmation(
    actor: ActorContext, scope: Scope, action: ReviewAction, access: AccessControl | None,
) -> str:
    approver = actor.approver_id()
    if access is not None:
        access.authorize(actor, scope, action)
    return approver


def lot_http_action(method: str, path: str, route: list[str]) -> str | None:
    del route
    if method == "GET" and "/artifacts/" in path:
        return "artifact.read"
    if "/decision" in path or path.endswith("/review"):
        return "workflow.review"
    return "lot.mutate" if method in MUTATING_METHODS else "lot.read"


def global_http_action(method: str, path: str) -> str | None:
    import re as _re

    if path.startswith("/api/v1/style/"):
        if method == "GET" and (path == "/api/v1/style/profiles"
                                or _re.fullmatch(r"/api/v1/style/profiles/[^/]+", path)
                                or path == "/api/v1/style/rules"):
            return "style.read"
        if method == "POST" and (
            path == "/api/v1/style/learn"
            or path == "/api/v1/style/profiles"
            or _re.fullmatch(r"/api/v1/style/profiles/[^/]+/confirm", path)
            or _re.fullmatch(r"/api/v1/style/profiles/[^/]+/rules", path)
            or _re.fullmatch(r"/api/v1/style/profiles/[^/]+/rules/[^/]+", path)
        ):
            return "style.write"
        if method in {"PATCH", "DELETE"} and (
            _re.fullmatch(r"/api/v1/style/profiles/[^/]+", path)
            or _re.fullmatch(r"/api/v1/style/profiles/[^/]+/rules/[^/]+", path)
        ):
            return "style.write"
    if path == "/api/v1/assets" and method == "GET":
        return "asset.read"
    return None
