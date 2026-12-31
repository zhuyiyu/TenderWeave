"""Enterprise identity seam: IdentityProvider protocols and 5-role RBAC mapping."""

from __future__ import annotations

import base64
import json
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

from core.errors import ScopeDeniedError, UnauthenticatedError
from core.models import ActorContext, Scope

RoleName = Literal["owner", "admin", "bid_lead", "reviewer", "viewer"]

RBAC_ROLE_GLOBAL_CAPABILITIES: dict[RoleName, frozenset[str]] = {
    "owner": frozenset(
        {"org.manage", "settings.manage", "project.create", "project.manage", "pack.read", "audit.read"}
    ),
    "admin": frozenset({"settings.manage", "project.create", "project.manage", "pack.read", "audit.read"}),
    "bid_lead": frozenset({"project.create", "project.manage", "pack.read"}),
    "reviewer": frozenset({"pack.read", "audit.read"}),
    "viewer": frozenset({"pack.read"}),
}

RBAC_ROLE_SCOPE_CAPABILITIES: dict[RoleName, frozenset[str]] = {
    "owner": frozenset(
        {
            "lot.read",
            "lot.write",
            "lot.mutate",
            "artifact.read",
            "artifact.export",
            "workflow.review",
            "ocr.external_send",
            "gate.override",
        }
    ),
    "admin": frozenset(
        {
            "lot.read",
            "lot.write",
            "lot.mutate",
            "artifact.read",
            "artifact.export",
            "workflow.review",
            "ocr.external_send",
            "gate.override",
        }
    ),
    "bid_lead": frozenset(
        {
            "lot.read",
            "lot.write",
            "lot.mutate",
            "artifact.read",
            "artifact.export",
            "workflow.review",
            "ocr.external_send",
            "gate.override",
        }
    ),
    "reviewer": frozenset({"lot.read", "artifact.read", "workflow.review"}),
    "viewer": frozenset({"lot.read", "artifact.read"}),
}

RBAC_ROLE_CAPABILITIES: dict[RoleName, frozenset[str]] = {
    role: RBAC_ROLE_GLOBAL_CAPABILITIES[role] | RBAC_ROLE_SCOPE_CAPABILITIES[role]
    for role in ("owner", "admin", "bid_lead", "reviewer", "viewer")
}

_AGENT_STRIPPED_CAPABILITIES = frozenset({"gate.override", "org.manage", "settings.manage"})
_ROLE_NAMES = frozenset({"owner", "admin", "bid_lead", "reviewer", "viewer"})
_ACTOR_TYPES = frozenset({"human", "agent", "service", "worker"})


@dataclass(frozen=True)
class AuthenticatedIdentity:
    subject_id: str
    org_id: str
    display_name: str
    roles: tuple[RoleName, ...]
    actor_type: Literal["human", "agent", "service", "worker"] = "human"
    delegated_by: str | None = None

    @property
    def can_approve(self) -> bool:
        return self.actor_type == "human" and bool(self.subject_id.strip()) and bool(self.roles)


@runtime_checkable
class IdentityProvider(Protocol):
    def authenticate(
        self, *, headers: Mapping[str, str], cookies: Mapping[str, str]
    ) -> AuthenticatedIdentity | None: ...

    def resolve_capabilities(self, identity: AuthenticatedIdentity, scope: Scope | None = None) -> frozenset[str]: ...


def can_approve_identity(identity: AuthenticatedIdentity) -> bool:
    """Agent/service/worker identities can never approve human gates."""
    return identity.actor_type == "human" and bool(identity.subject_id.strip()) and bool(identity.roles)


def _clean_roles(raw: Any, *, fallback: tuple[RoleName, ...] = ("viewer",)) -> tuple[RoleName, ...]:
    values = raw if isinstance(raw, (list, tuple, set, frozenset)) else []
    roles = tuple(dict.fromkeys(str(item).strip().lower() for item in values))
    valid = tuple(role for role in roles if role in _ROLE_NAMES)
    return valid or fallback  # type: ignore[return-value]


def _clean_actor_type(raw: Any) -> Literal["human", "agent", "service", "worker"]:
    value = str(raw or "human").strip().lower()
    return value if value in _ACTOR_TYPES else "human"  # type: ignore[return-value]


def identity_from_actor(
    actor: ActorContext, *, roles: tuple[RoleName, ...] = ("owner",), display_name: str | None = None
) -> AuthenticatedIdentity:
    return AuthenticatedIdentity(
        subject_id=actor.operator,
        org_id=str(actor.org_id or "default").strip() or "default",
        display_name=display_name or actor.operator,
        roles=_clean_roles(roles, fallback=("owner",)),
        actor_type=actor.actor_type,
        delegated_by=actor.delegated_by,
    )


def actor_from_identity(identity: AuthenticatedIdentity, *, request_id: str = "api") -> ActorContext:
    approver = identity.subject_id if identity.can_approve else None
    return ActorContext(
        operator=identity.subject_id,
        approver=approver,
        request_id=request_id,
        org_id=str(identity.org_id or "default").strip() or "default",
        delegated_by=identity.delegated_by,
        actor_type=identity.actor_type,
    )


def resolve_identity_capabilities(identity: AuthenticatedIdentity, scope: Scope | None = None) -> frozenset[str]:
    del scope  # role mapping is static; scope is accepted for protocol symmetry
    capabilities: set[str] = set()
    for role in identity.roles:
        if role in RBAC_ROLE_CAPABILITIES:
            capabilities.update(RBAC_ROLE_CAPABILITIES[role])
    if not can_approve_identity(identity):
        capabilities.discard("gate.override")
    if identity.actor_type == "agent":
        capabilities.difference_update(_AGENT_STRIPPED_CAPABILITIES)
    return frozenset(capabilities)


def authorize_identity_action(
    identity: AuthenticatedIdentity, action: str, access: Any | None = None, scope: Scope | None = None
) -> None:
    """Enforce role RBAC plus the cross-cutting agent approval redline."""
    if identity.actor_type == "agent" and action in _AGENT_STRIPPED_CAPABILITIES:
        raise ScopeDeniedError("Agent 令牌无权执行此能力", field="actor_type", details={"action": action})
    if action == "gate.override" and not can_approve_identity(identity):
        raise ScopeDeniedError(
            "仅具名自然人可强制放行门禁",
            field="actor_type",
            details={"action": action, "actor_type": identity.actor_type},
        )
    caps = resolve_identity_capabilities(identity, scope)
    if action not in caps and "*" not in caps:
        raise ScopeDeniedError(
            "当前角色无权执行此操作", field="capability", details={"action": action, "roles": list(identity.roles)}
        )
    if access is not None and getattr(access, "backend", None) is not None and scope is not None:
        # Let the durable ACL port enforce grants when configured.
        access.authorize(actor_from_identity(identity), scope, action)


def _bearer_from_headers(headers: Mapping[str, str]) -> str | None:
    values = [value for key, value in headers.items() if str(key).lower() == "authorization"]
    if len(values) != 1 or not isinstance(values[0], str):
        return None
    scheme, _, token = values[0].partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def _cookie_value(cookies: Mapping[str, str], name: str = "gaw_session") -> str:
    for key, value in cookies.items():
        if str(key) == name and isinstance(value, str):
            return value.strip()
    return ""


class LocalSingleUserIdentityProvider:
    """Default local provider wrapping AuthRegistry and mapping local humans to owner."""

    def __init__(
        self,
        auth_registry: Any | None = None,
        *,
        subject_id: str = "local_user",
        org_id: str = "default",
        roles: tuple[RoleName, ...] = ("owner",),
        display_name: str = "本机用户",
    ) -> None:
        self.auth_registry = auth_registry
        self.subject_id = subject_id
        self.org_id = str(org_id or "default").strip() or "default"
        self.roles = _clean_roles(roles, fallback=("owner",))
        self.display_name = display_name

    def authenticate(self, *, headers: Mapping[str, str], cookies: Mapping[str, str]) -> AuthenticatedIdentity | None:
        if self.auth_registry is None:
            return AuthenticatedIdentity(
                subject_id=self.subject_id,
                org_id=self.org_id,
                display_name=self.display_name,
                roles=self.roles,
                actor_type="human",
            )
        token = _bearer_from_headers(headers) or _cookie_value(cookies)
        if not token:
            return None
        principal = self.auth_registry.resolve(token)
        if principal is None:
            return None
        return identity_from_actor(
            ActorContext(
                operator=principal.subject_id,
                org_id=getattr(principal, "org_id", None) or self.org_id,
                actor_type=getattr(principal, "actor_type", "human"),
                delegated_by=getattr(principal, "delegated_by", None),
            ),
            roles=self.roles,
            display_name=principal.subject_id,
        )

    def resolve_capabilities(self, identity: AuthenticatedIdentity, scope: Scope | None = None) -> frozenset[str]:
        return resolve_identity_capabilities(identity, scope)


LocalSingleUserProvider = LocalSingleUserIdentityProvider


class HeaderProxyIdentityProvider:
    """OIDC verified-JWT provider for reverse-proxy deployments.

    Only a cryptographically verified JWT Bearer is accepted; bare custom
    proxy headers are never trusted.  JWKS are fetched only from an explicitly
    configured URL (or injected for tests).
    """

    def __init__(
        self,
        jwks_url: str | None = None,
        *,
        issuer: str | None = None,
        audience: str | None = None,
        jwks: Mapping[str, Any] | None = None,
        jwt_key: Any | None = None,
        roles_claim: str = "roles",
        org_claim: str = "org_id",
        subject_claim: str = "sub",
        name_claim: str = "name",
        actor_type_claim: str = "actor_type",
        delegated_by_claim: str = "delegated_by",
        algorithms: tuple[str, ...] = ("RS256",),
    ) -> None:
        self.jwks_url = jwks_url or os.environ.get("GAW_OIDC_JWKS_URL") or None
        self.issuer = issuer or os.environ.get("GAW_OIDC_ISSUER") or None
        self.audience = audience or os.environ.get("GAW_OIDC_AUDIENCE") or None
        self._jwks = dict(jwks) if jwks is not None else None
        self._jwt_key = jwt_key
        self.roles_claim = roles_claim
        self.org_claim = org_claim
        self.subject_claim = subject_claim
        self.name_claim = name_claim
        self.actor_type_claim = actor_type_claim
        self.delegated_by_claim = delegated_by_claim
        self.algorithms = tuple(algorithms)

    def _load_jwks(self) -> Mapping[str, Any] | None:
        if self._jwks is not None:
            return self._jwks
        if not self.jwks_url:
            return None
        from urllib.parse import urlsplit

        parsed = urlsplit(self.jwks_url)
        if parsed.scheme.lower() != "https" or not parsed.hostname or parsed.query:
            return None
        try:
            from core.services.outbound_http import OutboundPolicy, request_json

            status, data = request_json(
                OutboundPolicy.from_env(),
                f"https://{parsed.netloc}",
                parsed.path or "/",
                kind="model",
                method="GET",
                deadline=time.monotonic() + 5.0,
                limit=256 * 1024,
            )
            if 200 <= status < 300 and isinstance(data, Mapping):
                self._jwks = dict(data)
                return self._jwks
        except Exception:
            return None
        return None

    def _fallback_rs256(self, token: str) -> Mapping[str, Any] | None:
        parts = token.split(".")
        if len(parts) != 3:
            return None

        def _b64(part: str) -> bytes:
            return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))

        try:
            header = json.loads(_b64(parts[0]).decode("utf-8"))
        except Exception:
            return None
        if not isinstance(header, Mapping) or header.get("alg") != "RS256":
            return None
        try:
            from cryptography.hazmat.primitives import hashes
            from cryptography.hazmat.primitives.asymmetric import padding, rsa

            key = self._jwt_key
            if key is None:
                jwks = self._load_jwks()
                keys = jwks.get("keys") if isinstance(jwks, Mapping) else None
                kid = header.get("kid")
                selected = (
                    next(
                        (
                            item
                            for item in keys
                            if isinstance(item, Mapping)
                            and item.get("kty") == "RSA"
                            and (kid is None or item.get("kid") == kid)
                        ),
                        None,
                    )
                    if isinstance(keys, list)
                    else None
                )
                if selected is None:
                    return None
                modulus = int.from_bytes(_b64(str(selected.get("n") or "")), "big")
                exponent = int.from_bytes(_b64(str(selected.get("e") or "")), "big")
                key = rsa.RSAPublicNumbers(exponent, modulus).public_key()
            if not isinstance(key, rsa.RSAPublicKey):
                key = key.public_key() if hasattr(key, "public_key") else None
            if key is None:
                return None
            signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")
            key.verify(_b64(parts[2]), signing_input, padding.PKCS1v15(), hashes.SHA256())
            payload = json.loads(_b64(parts[1]).decode("utf-8"))
        except Exception:
            return None
        if not isinstance(payload, Mapping):
            return None
        subject = payload.get(self.subject_claim)
        if not isinstance(subject, str) or not subject.strip():
            return None
        exp = payload.get("exp")
        if isinstance(exp, bool) or not isinstance(exp, (int, float)) or float(exp) <= time.time():
            return None
        if self.issuer is not None and str(payload.get("iss") or "") != self.issuer:
            return None
        if self.audience is not None:
            aud = payload.get("aud")
            audiences = [str(item) for item in aud] if isinstance(aud, list) else [str(aud or "")]
            if self.audience not in audiences:
                return None
        return payload

    def _decode(self, token: str) -> Mapping[str, Any] | None:
        try:
            import jwt  # type: ignore[import-not-found]
        except ImportError:
            jwt = None  # type: ignore[assignment]
        if jwt is None:
            return self._fallback_rs256(token)
        try:
            key = self._jwt_key
            if key is None:
                jwks = self._load_jwks()
                if not jwks:
                    return None
                header = jwt.get_unverified_header(token)
                kid = header.get("kid")
                keys = jwks.get("keys") if isinstance(jwks.get("keys"), list) else []
                selected = next(
                    (item for item in keys if isinstance(item, Mapping) and (kid is None or item.get("kid") == kid)),
                    None,
                )
                if selected is None:
                    return None
                key = jwt.PyJWK.from_dict(dict(selected)).key
            payload = jwt.decode(
                token,
                key,
                algorithms=list(self.algorithms),
                issuer=self.issuer,
                audience=self.audience,
                options={"require": ["sub", "exp"]},
            )
            return payload if isinstance(payload, Mapping) else None
        except Exception:
            return None

    def authenticate(self, *, headers: Mapping[str, str], cookies: Mapping[str, str]) -> AuthenticatedIdentity | None:
        del cookies
        token = _bearer_from_headers(headers)
        if not token:
            return None
        claims = self._decode(token)
        if not claims:
            return None
        subject = str(claims.get(self.subject_claim) or "").strip()
        org_id = str(claims.get(self.org_claim) or "default").strip() or "default"
        if not subject:
            return None
        roles = _clean_roles(claims.get(self.roles_claim), fallback=("viewer",))
        display = str(claims.get(self.name_claim) or subject)
        return AuthenticatedIdentity(
            subject_id=subject,
            org_id=org_id,
            display_name=display,
            roles=roles,
            actor_type=_clean_actor_type(claims.get(self.actor_type_claim)),
            delegated_by=(str(claims.get(self.delegated_by_claim)) if claims.get(self.delegated_by_claim) else None),
        )

    def resolve_capabilities(self, identity: AuthenticatedIdentity, scope: Scope | None = None) -> frozenset[str]:
        return resolve_identity_capabilities(identity, scope)


OidcHeaderProvider = HeaderProxyIdentityProvider


def identity_provider_from_env(auth_registry: Any | None = None) -> IdentityProvider:
    mode = (os.environ.get("GAW_AUTH_PROVIDER") or "local").strip().lower()
    if mode == "oidc":
        return HeaderProxyIdentityProvider()
    return LocalSingleUserIdentityProvider(auth_registry)


def require_verified_header_token(token: str | None) -> None:
    """Explicitly reject naked unverified proxy headers as identity input."""
    if token and not token.startswith("eyJ"):
        raise UnauthenticatedError("不受信任的身份头，必须使用已验签 JWT Bearer")


__all__ = [
    "AuthenticatedIdentity",
    "HeaderProxyIdentityProvider",
    "IdentityProvider",
    "LocalSingleUserIdentityProvider",
    "LocalSingleUserProvider",
    "OidcHeaderProvider",
    "RBAC_ROLE_CAPABILITIES",
    "RBAC_ROLE_GLOBAL_CAPABILITIES",
    "RBAC_ROLE_SCOPE_CAPABILITIES",
    "RoleName",
    "actor_from_identity",
    "authorize_identity_action",
    "can_approve_identity",
    "identity_from_actor",
    "identity_provider_from_env",
    "require_verified_header_token",
    "resolve_identity_capabilities",
]
