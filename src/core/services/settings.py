"""Workspace setting resolution, mutations, and runtime policy."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field as dataclass_field, replace
from datetime import UTC, datetime
from threading import Lock
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import SecretStr

from core.errors import InvalidInputError, InvalidModelConfigError, ScopeDeniedError
from core.model_router import ModelRouterConfig, model_settings_error
from core.models import ActorContext
from core.plugins import DOCLING, DOCLING_ENABLED
from core.security.access import AccessControl
from core.services.ocr_adapter import OPENAI_PROTOCOL, OcrPlan, ocr_target
from core.services.outbound_http import OutboundPolicy, normalize_endpoint
from core.services.settings_probes import SettingsProbes
from core.services.settings_retrieval import (
    build_retrieval_projection,
    resolve_retrieval_runtime,
    retrieval_audit_delta,
)
from core.services.settings_values import (
    BUILTIN, DOCUMENT_KEYS, MIB, PRESETS, PROVIDER_FIELDS, RETRIEVAL_BOUNDS, RETRIEVAL_SLOTS, SLOTS, V11_SLOTS,
    ResolvedValues, catalog_rule, catalog_state, chosen, env_gateway_base, env_text, env_vision_base,
    invalid, normalize_catalog_policy, provider_fields, provider_key, safe_ua,
)
from core.storage.settings import SettingsRepository, SettingsSnapshot, SettingsError
from core.services.writing_prompts import (
    DEFAULTS as WRITING_PROMPT_DEFAULTS,
    KEYS as WRITING_PROMPT_KEYS,
    KEY_TO_SLOT as WRITING_PROMPT_KEY_TO_SLOT,
    build_bundle as build_writing_prompt_bundle,
    normalize as normalize_writing_prompt,
    sha12 as writing_prompt_sha12,
)


_NOTICE = "d050-v1"
_NOTICE_VENDOR = "d066-v2"
_NOTICE_REVIEW = "d066-v3"
_KEY_NAME = "api_key"
_DOCLING = ("docling", "local", _KEY_NAME)
_MINERU = ("mineru", "local", _KEY_NAME)
_VISION_SLOT = "ocr.vision"
_TENDER_VISION_MODEL = "deepseek-v4.1-flash"
_VISION_KEYS = {_VISION_SLOT, "ocr.mode", "ocr.allow_external_send"}
_UNASSIGNED = {"mode": "unassigned"}
_V11_TEXT_SLOTS = frozenset(slot for slot, _key, _env in V11_SLOTS)

# V1.4 REQ-03: no human-imposed token ceilings.  The conservative global
# fallback is a real modern context window; the legacy 32K value made every
# resolved slot look tiny and forced artificial batching.
DEFAULT_CONTEXT_WINDOW = 128_000
# Known modern families.  Values stay deliberately conservative; provider
# metadata from ``/v1/models`` overrides them whenever available.
_KNOWN_CONTEXT_WINDOWS: tuple[tuple[tuple[str, ...], int], ...] = (
    (("claude", "anthropic"), 200_000),
    (("gemini",), 1_000_000),
    (("gpt-", "chatgpt", "o1", "o3", "o4"), 128_000),
    (("deepseek",), 128_000),
    (("qwen", "qwq"), 128_000),
    (("glm", "chatglm"), 128_000),
    (("kimi", "moonshot"), 128_000),
    (("doubao", "hunyuan", "ernie"), 128_000),
)


def _positive_int(value: object) -> int | None:
    if type(value) is int:
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed > 0 else None
    return None


def known_context_window(model_id: str) -> int | None:
    """Return the conservative family context window for a model id."""
    name = str(model_id or "").rsplit("/", 1)[-1].strip().casefold()
    if not name:
        return None
    for prefixes, window in _KNOWN_CONTEXT_WINDOWS:
        if name.startswith(prefixes):
            return window
    return None


def _host_limit(name: str, default: int, lower: int, upper: int) -> int:
    raw = env_text(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise InvalidInputError(f"{name} 必须是正整数", field=name) from None
    if value <= 0:
        raise InvalidInputError(f"{name} 必须是正整数", field=name)
    return max(lower, min(value, upper))


@dataclass(frozen=True)
class ResolvedWorkbenchModel:
    requested_slot: str
    effective_slot: str
    provider_id: str
    model_id: str
    source: str
    config_revision: int
    base_url: str
    credential: str = dataclass_field(repr=False)
    timeout_secs: int = 120
    max_retries: int = 2
    client_ua: str | None = None
    context_window: int = DEFAULT_CONTEXT_WINDOW
    physical_max_output_tokens: int | None = None
    rpm: int = 30


def _target(base_url: str | None, protocol: str = OPENAI_PROTOCOL) -> str:
    return ocr_target(base_url, protocol) if base_url else ""


def _credential_value(value: str | None) -> str:
    text = (value or "").strip()
    if text and (len(text) > 512 or any(not " " <= char <= "~" for char in text)):
        raise SettingsError("SETTINGS_CREDENTIAL_UNAVAILABLE", 503)
    return text


def _endpoint_display(base_url: str | None) -> str | None:
    if not base_url:
        return None
    url = urlsplit(base_url)
    return f"{url.scheme}://{url.netloc}"


def _consent_tuple(plan: OcrPlan, notice_version: str | None = None) -> dict:
    return {"provider_id": plan.provider_id, "model_id": plan.model_id,
            "target": plan.target, "notice_version": notice_version or _NOTICE}


def _confirmed(plan: OcrPlan, confirmation: dict | None, notice_version: str | None = None) -> bool:
    if not confirmation or confirmation.get("confirmed") is not True:
        return False
    expected = _consent_tuple(plan, notice_version)
    actual_notice = str(confirmation.get("notice_version") or "")
    allowed_notices = {expected["notice_version"]}
    if expected["notice_version"] == _NOTICE:
        allowed_notices.add(_NOTICE_VENDOR)
    if actual_notice not in allowed_notices:
        return False
    return all(confirmation.get(key) == value for key, value in expected.items()
               if key != "notice_version")


def _consent_matches(plan: OcrPlan, consent: dict | None, notice_version: str) -> bool:
    if not consent:
        return False
    stored = str(consent.get("notice_version") or "")
    if notice_version == _NOTICE:
        allowed = {_NOTICE, _NOTICE_VENDOR}
    else:
        allowed = {notice_version}
    return stored in allowed and all(
        consent.get(key) == value for key, value in _consent_tuple(plan, notice_version).items()
        if key != "notice_version"
    )


class SettingsService:
    def __init__(self, repository: SettingsRepository, access: AccessControl) -> None:
        self.repository = repository
        self.access = access
        self._initialized = False
        self._init_lock = Lock()
        self._upload_bytes: int | None = None
        self._system: dict[str, Any] = {
            "human_auth_enabled": False, "pairing_enabled": False, "session_ttl_secs": None,
            "trusted_proxy_enabled": False, "mcp_enabled": False,
        }
        self._probes = SettingsProbes(self)

    @property
    def policy(self) -> OutboundPolicy:
        return OutboundPolicy.from_env()

    def initialize(self) -> None:
        with self._init_lock:
            if not self._initialized:
                self.repository.initialize()
                self._initialized = True

    def configure_api(self, *, upload_bytes: int, human_auth_enabled: bool, pairing_enabled: bool,
                      session_ttl_secs: int, trusted_proxy_enabled: bool, mcp_enabled: bool) -> None:
        self._upload_bytes = upload_bytes
        self._system = {"human_auth_enabled": human_auth_enabled, "pairing_enabled": pairing_enabled,
                        "session_ttl_secs": session_ttl_secs, "trusted_proxy_enabled": trusted_proxy_enabled,
                        "mcp_enabled": mcp_enabled}

    def hard_limits(self) -> dict[str, int]:
        upload = self._upload_bytes or _host_limit("GAW_MAX_UPLOAD_BYTES", 200 * MIB, 10 * MIB, 1024 * MIB)
        large = _host_limit("GAW_MAX_LARGE_UPLOAD_BYTES", 1024 * MIB, 10 * MIB, 1024 * MIB)
        expanded = _host_limit("GAW_MAX_EXPANDED_BYTES", 1152 * MIB, 10 * MIB, 1152 * MIB)
        if large < upload:
            large = upload
        return {
            "upload_bytes": upload,
            "large_upload_bytes": large,
            "expanded_bytes": expanded,
            "pdf_pages": 600,
        }

    def _resolved(self, snapshot: SettingsSnapshot) -> ResolvedValues:
        values = ResolvedValues.load(snapshot, self.hard_limits())
        # Before the plugin toggle existed, explicitly saving Docling in the Web UI enabled it.
        mode = values.values["ocr.mode"]
        if (values.values[DOCLING_ENABLED]["source"] == "default"
                and mode["source"] == "web" and mode["value"] == "docling_http"):
            try:
                self._check_docling_route(values, self.policy)
            except SettingsError:
                pass
            else:
                values.values[DOCLING_ENABLED] = chosen(True, "legacy_ocr_mode")
        return values

    @staticmethod
    def _check_docling_route(values: ResolvedValues, policy: OutboundPolicy | None) -> None:
        base = values.value("ocr.docling.base_url")
        if not base:
            raise invalid("ocr.docling.base_url")
        if values.value("ocr.docling.protocol") not in DOCLING.protocols:
            raise invalid("ocr.docling.protocol")
        if policy is None:
            raise SettingsError("SETTINGS_STORE_UNAVAILABLE", 503)
        policy.check_static(base, kind="docling")

    def _read(self, *, mode: str = "runtime", revision: int | None = None,
              allow_uninitialized: bool = False) -> SettingsSnapshot:
        if mode != "probe" and not allow_uninitialized:
            self.initialize()
        snapshot = self.repository.read(mode=mode, allow_uninitialized=allow_uninitialized and not self._initialized)
        if revision is not None and snapshot.revision != revision:
            raise SettingsError("SETTINGS_REVISION_CONFLICT", 409, {"current_revision": snapshot.revision})
        return snapshot

    def document_limits(self) -> dict[str, int]:
        return self._resolved(self._read(mode="read")).document_limits()

    def require_write(self, actor: ActorContext) -> None:
        if actor.actor_type != "human" or actor.request_id == "mcp":
            raise SettingsError("SCOPE_DENIED", 403)
        try:
            self.access.authorize_global(actor, "settings.manage")
        except ScopeDeniedError:
            raise SettingsError("SCOPE_DENIED", 403) from None

    def _can_write(self, actor: ActorContext) -> bool:
        try:
            self.require_write(actor)
        except SettingsError:
            return False
        return True

    @staticmethod
    def _env_key(owner: tuple[str, str, str], target: str) -> str:
        if owner[0] != "provider" or owner[1] != BUILTIN or not target:
            return ""
        try:
            matches = target == _target(env_gateway_base())
        except SettingsError:
            matches = False
        return _credential_value(env_text("GAW_MODEL_API_KEY")) if matches else ""

    def _key(self, snapshot: SettingsSnapshot, owner: tuple[str, str, str], target: str,
             action: dict | None = None) -> str:
        action = action or {}
        if action.get("api_key_action") == "replace":
            return _credential_value(action.get("api_key"))
        if action.get("api_key_action") != "clear":
            stored = self.repository.decrypt(snapshot, *owner, target)
            if stored is not None:
                return stored
        return self._env_key(owner, target)

    def _change_key(self, snapshot: SettingsSnapshot, owner: tuple[str, str, str], target: str,
                    action: dict | None) -> str | None:
        action = action or {}
        command = action.get("api_key_action", "keep")
        envelope = snapshot.credentials.get(owner)
        if command == "keep":
            if envelope and envelope["target"] != target:
                raise SettingsError("SETTINGS_CREDENTIAL_TARGET_CHANGED")
            if "api_key" in action:
                raise invalid("api_key")
        elif command == "clear":
            if "api_key" in action:
                raise invalid("api_key")
            if snapshot.credentials.pop(owner, None) is not None:
                return "cleared"
        elif command == "replace" and target:
            key = _credential_value(action.get("api_key"))
            if not key:
                raise invalid("api_key")
            if envelope and envelope["target"] == target and self._key(snapshot, owner, target) == key:
                return None
            snapshot.credentials[owner] = self.repository.encrypt(snapshot, *owner, target, key)
            return "changed"
        else:
            raise invalid("api_key_action")
        return None

    def _credential_view(self, snapshot: SettingsSnapshot, owner: tuple[str, str, str],
                         target: str, human: bool, *, load_key: bool = True) -> dict:
        envelope = snapshot.credentials.get(owner)
        source = "web" if envelope else "default"
        state = "missing"
        masked = None
        configured = bool(envelope)
        try:
            if not load_key or (envelope and not human):
                if envelope:
                    state = "ready" if envelope["target"] == target else "unavailable"
            else:
                key = self._key(snapshot, owner, target)
                if key:
                    configured = True
                    if not envelope:
                        source = "env"
                    state = "ready"
                    if human:
                        masked = "****" + (key[-4:] if len(key) > 4 else "")
        except SettingsError:
            state = "unavailable"
        return {"configured": configured, "has_secret": bool(configured), "source": source,
                "masked_tail": masked, "state": state}

    def _selected(self, values: ResolvedValues, selection: dict | None, source: str) -> tuple[str, dict | None]:
        if not selection or selection["mode"] != "selected":
            return "unconfigured", None
        provider_id, model_id = selection["provider_id"], selection["model_id"]
        try:
            fields, _ = provider_fields(values.snapshot, provider_id)
        except SettingsError:
            return "provider_disabled", None
        if not fields["enabled"]:
            return "provider_disabled", fields
        row = values.snapshot.models.get((provider_id, model_id))
        catalog = catalog_state(model_id, fields.get("catalog_policy"))
        explicit_enable = catalog_rule(model_id, fields.get("catalog_policy")) == "enable"
        default_vision = (
            row is None and source == "default" and provider_id == BUILTIN
            and model_id == _TENDER_VISION_MODEL)
        if ((row is None and source != "env" and not default_vision)
                or (row and not row["enabled"] and not explicit_enable)):
            return "model_disabled", fields
        if catalog == "blocked":
            return "model_blocked", fields
        if catalog == "disabled":
            return "model_disabled", fields
        if not fields["base_url"]:
            return "policy_blocked", fields
        return "ready", fields

    @staticmethod
    def _model_override_row(snapshot: SettingsSnapshot, model_id: str) -> dict:
        """Return a model-level override record when the user configured one."""
        raw = snapshot.overrides.get(f"model_overrides.{model_id}")
        if isinstance(raw, dict):
            return raw
        group = snapshot.overrides.get("model_overrides")
        if isinstance(group, dict):
            item = group.get(model_id)
            if isinstance(item, dict):
                return item
        return {}

    def _model_limits(self, snapshot: SettingsSnapshot, provider_id: str, model_id: str,
                      base_url: str) -> tuple[int, int | None]:
        """Resolve (context_window, physical_max_output_tokens) without fake ceilings.

        Priority 1: explicit user override; priority 2: cached provider
        ``/v1/models`` metadata; priority 3: known modern family; priority 4:
        the global 128K fallback.  The legacy 32K constant is never returned.
        """
        row = snapshot.models.get((provider_id, model_id)) or {}
        override = self._model_override_row(snapshot, model_id)
        metadata = self._probes.model_metadata(provider_id, _target(base_url), snapshot.revision, model_id)
        context = (
            _positive_int(row.get("context_window"))
            or _positive_int(override.get("context_window"))
            or _positive_int(metadata.get("context_window"))
            or known_context_window(model_id)
            or DEFAULT_CONTEXT_WINDOW
        )
        physical = (
            _positive_int(row.get("max_output_tokens"))
            or _positive_int(override.get("max_output_tokens"))
            or _positive_int(metadata.get("max_output_tokens"))
        )
        return max(context, 1024), physical

    def _resolve_workbench(self, snapshot: SettingsSnapshot, values: ResolvedValues,
                           slot: str, purpose: str) -> ResolvedWorkbenchModel:
        if slot not in _V11_TEXT_SLOTS and slot != "fresh_review_full":
            raise SettingsError("MODEL_NOT_CONFIGURED", 422,
                                {"slot": slot, "purpose": purpose, "reason": "unassigned"})
        if purpose not in {"regular", "classification"}:
            raise SettingsError("MODEL_NOT_CONFIGURED", 422,
                                {"slot": slot, "purpose": purpose, "reason": "unassigned"})
        strict_key = f"models.{slot}" if slot not in {"main", "fast"} else None
        strict_item = values.values.get(strict_key) if strict_key else None
        strict_value = strict_item.get("value") if isinstance(strict_item, dict) else None
        strict_web = bool(strict_item and strict_item.get("source") == "web")
        if strict_web and isinstance(strict_value, dict) and strict_value.get("mode") == "unassigned":
            raise SettingsError("MODEL_NOT_CONFIGURED", 422,
                                {"slot": slot, "purpose": purpose, "reason": "unassigned"})
        strict_selected = (
            strict_web and isinstance(strict_value, dict) and strict_value.get("mode") == "selected"
        )
        if slot == "main":
            keys = ["models.main"]
        elif slot == "fast":
            keys = ["models.fast", "models.main"]
        elif slot == "fresh_review_full":
            keys = (["models.fresh_review_full"] if strict_selected else
                    ["models.fresh_review_full", "models.bid_review", "models.main"])
        elif strict_selected:
            # An explicitly selected six-slot model is a hard route: a
            # disabled/blocked/missing target must fail instead of silently
            # falling through to the global main model.
            keys = [strict_key] if strict_key else []
        else:
            # Six-slot follow/missing never reads its deprecated dedicated
            # environment variable and never steals the fast tier.
            keys = ["models.main"]
        web_overridden = {key for key in keys if values.values.get(key, {}).get("source") == "web"}
        last_reason = "unassigned"
        seen: set[tuple[str, str]] = set()
        for layer in ("web", "env"):
            for key in keys:
                if layer == "env" and key in web_overridden:
                    continue
                item = values.values.get(key)
                if not item or item.get("source") != layer:
                    continue
                selection = item.get("value")
                if not isinstance(selection, dict) or selection.get("mode") != "selected":
                    continue
                provider_id, model_id = selection.get("provider_id"), selection.get("model_id")
                if not isinstance(provider_id, str) or not isinstance(model_id, str):
                    continue
                target = (provider_id, model_id)
                if target in seen:
                    continue
                seen.add(target)
                state, fields = self._selected(values, selection, layer)
                if state != "ready" or fields is None:
                    last_reason = state if state in {
                        "provider_disabled", "model_disabled", "model_blocked", "policy_blocked",
                        "credential_unavailable",
                    } else "unassigned"
                    continue
                base = fields["base_url"]
                try:
                    self.policy.check_static(base)
                except SettingsError:
                    last_reason = "policy_blocked"
                    continue
                try:
                    credential = self._key(snapshot, ("provider", provider_id, _KEY_NAME), _target(base))
                except SettingsError:
                    last_reason = "credential_unavailable"
                    continue
                if not credential and not fields["allow_no_key"]:
                    last_reason = "credential_unavailable"
                    continue
                context_window, physical_max_output_tokens = self._model_limits(
                    snapshot, provider_id, model_id, base)
                return ResolvedWorkbenchModel(
                    requested_slot=slot,
                    effective_slot=key.removeprefix("models."),
                    provider_id=provider_id,
                    model_id=model_id,
                    source=layer,
                    config_revision=snapshot.revision,
                    base_url=base,
                    credential=credential,
                    timeout_secs=int(values.value("models.timeout_secs")),
                    max_retries=int(values.value("models.max_retries")),
                    client_ua=values.value("models.client_ua"),
                    context_window=context_window,
                    physical_max_output_tokens=physical_max_output_tokens,
                )
        if slot == "fresh_review_full" and values.values.get("models.fresh_review_full", {}).get("source") == "default":
            state, fields = self._selected(
                values, values.value("models.fresh_review_full"), "default")
            if state == "ready" and fields is not None:
                return ResolvedWorkbenchModel(
                    requested_slot=slot, effective_slot="fresh_review_full",
                    provider_id=BUILTIN, model_id=_TENDER_VISION_MODEL, source="default",
                    config_revision=snapshot.revision, base_url=fields["base_url"], credential="",
                    timeout_secs=int(values.value("models.timeout_secs")),
                    max_retries=int(values.value("models.max_retries")),
                    client_ua=values.value("models.client_ua"),
                )
        raise SettingsError("MODEL_NOT_CONFIGURED", 422,
                            {"slot": slot, "purpose": purpose, "reason": last_reason})

    def resolve_workbench_model(self, slot: str, *, purpose: str = "regular") -> ResolvedWorkbenchModel:
        snapshot = self._read()
        return self._resolve_workbench(snapshot, self._resolved(snapshot), slot, purpose)
    def resolve_model_by_id(self, model_id: str, *,
                            anchor_slot: str = "bid_review") -> ResolvedWorkbenchModel:
        """Resolve an explicitly requested model on an enabled provider.

        This is a read-only, no-new-slot route for independent blind judges.
        The requested id may be bare or ``provider/model``; both compare
        against the same normalized model id.
        """
        from core.security.model_policy import assert_model_allowed

        requested = assert_model_allowed(model_id)
        snapshot = self._read()
        values = self._resolved(snapshot)
        try:
            anchor = self._resolve_workbench(snapshot, values, anchor_slot, "regular")
        except SettingsError:
            anchor = None
        bare = requested.rsplit("/", 1)[-1]
        if anchor is not None and bare in {anchor.model_id, anchor.model_id.rsplit("/", 1)[-1]}:
            return replace(anchor, requested_slot=anchor_slot, effective_slot=anchor_slot)
        provider_hint = requested.split("/", 1)[0] if "/" in requested else ""
        candidates: list[str] = []
        for provider_id in (provider_hint, anchor.provider_id if anchor else "", BUILTIN,
                            *snapshot.providers):
            if provider_id and provider_id not in candidates:
                candidates.append(provider_id)
        for provider_id in candidates:
            try:
                fields, _preset = provider_fields(snapshot, provider_id)
            except SettingsError:
                continue
            if not fields.get("enabled") or not fields.get("base_url"):
                continue
            base = str(fields["base_url"])
            try:
                self.policy.check_static(base)
            except SettingsError:
                continue
            policy = fields.get("catalog_policy") or {}
            if "/" in requested and provider_id == provider_hint:
                model_for_provider = requested.split("/", 1)[1]
            elif "/" in requested and provider_hint not in snapshot.providers:
                model_for_provider = requested
            else:
                model_for_provider = bare
            if "/" not in requested and (provider_id, model_for_provider) not in snapshot.models:
                suffix = f"/{requested}"
                matches = [key for (pid, key), row in snapshot.models.items()
                           if pid == provider_id and key.endswith(suffix) and row.get("enabled")]
                if matches:
                    model_for_provider = sorted(matches, key=len)[0]
            state = catalog_state(model_for_provider, policy)
            if state in {"blocked", "disabled"}:
                continue
            row = snapshot.models.get((provider_id, model_for_provider))
            if (row is not None and not row.get("enabled")
                    and catalog_rule(model_for_provider, policy) != "enable"):
                continue
            try:
                credential = self._key(snapshot, ("provider", provider_id, _KEY_NAME),
                                       _target(base))
            except SettingsError:
                continue
            if not credential and not fields.get("allow_no_key"):
                continue
            context_window, physical = self._model_limits(snapshot, provider_id,
                                                          model_for_provider, base)
            return ResolvedWorkbenchModel(
                requested_slot=anchor_slot, effective_slot=anchor_slot,
                provider_id=provider_id, model_id=model_for_provider, source="explicit",
                config_revision=snapshot.revision, base_url=base, credential=credential,
                timeout_secs=int(values.value("models.timeout_secs")),
                max_retries=int(values.value("models.max_retries")),
                client_ua=values.value("models.client_ua"), context_window=context_window,
                physical_max_output_tokens=physical,
            )
        raise SettingsError("MODEL_NOT_CONFIGURED", 422,
                            {"slot": anchor_slot, "model_id": requested, "reason": "unassigned"})


    def model_config(self, *, mode: str, stage_num: int | None, tier: str) -> ModelRouterConfig:
        try:
            snapshot = self._read()
            values = self._resolved(snapshot)
            keys = ("models.general", "models.fast") if mode == "free" else (
                f"models.stage.{stage_num}", f"models.{tier}", "models.fast",
            )
            selection, source = values.selection(*keys)
            state, fields = self._selected(values, selection, source)
            if selection is None or state != "ready" or fields is None:
                reason = "unassigned" if selection and selection["mode"] == "unassigned" else state
                raise InvalidModelConfigError("所选用途没有可用模型，请检查模型分配", code="MODEL_NOT_CONFIGURED",
                                              details={"reason": reason})
            base = fields["base_url"]
            policy = self.policy
            policy.check_static(base)
            owner = ("provider", fields["provider_id"], _KEY_NAME)
            key = self._key(snapshot, owner, _target(base))
            if not key and not fields["allow_no_key"]:
                if source == "env" and fields["provider_id"] == BUILTIN and not any(
                    name.startswith(f"provider.{BUILTIN}.") for name in snapshot.overrides
                ):
                    raise InvalidModelConfigError("环境模型缺少凭据", code="MODEL_NOT_CONFIGURED")
                raise SettingsError("SETTINGS_CREDENTIAL_UNAVAILABLE", 503)
            model_id = selection["model_id"]
            return ModelRouterConfig(base_url=base, api_key=SecretStr(key), tier_models={tier: model_id, "fast": model_id},
                                     general_model=model_id if mode == "free" else None,
                                     client_ua=values.value("models.client_ua"), allow_no_key=fields["allow_no_key"],
                                     timeout_secs=values.value("models.timeout_secs"),
                                     max_retries=values.value("models.max_retries"), policy=policy)
        except SettingsError as exc:
            raise model_settings_error(exc) from None

    def _vision_route(self, values: ResolvedValues) -> tuple[OcrPlan, bool, dict]:
        selection, source = values.selection(_VISION_SLOT)
        state, fields = self._selected(values, selection, source)
        if state != "ready" or selection is None or fields is None:
            raise invalid(_VISION_SLOT)
        legacy = source == "env" and fields["provider_id"] == BUILTIN and not any(
            provider_key(BUILTIN, field) in values.snapshot.overrides for field in ("base_url", "allow_no_key")
        )
        base = env_vision_base() if legacy else fields["base_url"]
        return OcrPlan(mode="vision_model", base_url=base, model_id=selection["model_id"],
                       provider_id=fields["provider_id"], protocol=OPENAI_PROTOCOL), legacy, fields

    def _ocr(self, values: ResolvedValues, *, confirmation: dict | None = None,
             credential: dict | None = None, load_key: bool = True,
             notice_version: str | None = None) -> tuple[OcrPlan, str | None]:
        mode = self._ocr_mode(values)
        common = {"language": values.value("ocr.language"), "timeout_secs": values.value("ocr.page_timeout_secs"),
                  "dpi": values.value("ocr.dpi"), "max_pages": values.value("ocr.max_pages"),
                  "revision": values.snapshot.revision, "user_agent": values.value("models.client_ua") or ""}
        if mode == "disabled":
            return OcrPlan(mode=mode, **common), None
        if mode == "docling_http":
            base = values.value("ocr.docling.base_url")
            protocol = values.value("ocr.docling.protocol")
            if load_key:
                self._check_docling_route(values, self.policy)
            key = self._key(values.snapshot, _DOCLING, _target(base, protocol), credential) if load_key else ""
            return OcrPlan(mode=mode, base_url=base, protocol=protocol, api_key=key, **common), None
        plan, legacy, fields = self._vision_route(values)
        owner = ("provider", fields["provider_id"], _KEY_NAME)
        consent = values.snapshot.consent
        allowed = values.value("ocr.allow_external_send")
        key_source_is_web = owner in values.snapshot.credentials
        source = None
        if allowed and _consent_matches(plan, consent, notice_version or _NOTICE):
            source = "web"
        elif (notice_version in {None, _NOTICE} and allowed and legacy
              and not key_source_is_web and all(
                  values.values[key]["source"] == "env"
                  for key in ("ocr.mode", "ocr.allow_external_send", "ocr.vision"))):
            source = "env"
        elif allowed and _confirmed(plan, confirmation, notice_version):
            source = "draft"
        if source is None:
            raise SettingsError("SETTINGS_OCR_CONSENT_REQUIRED", 422)
        key = self._key(values.snapshot, owner, plan.target) if load_key else ""
        if load_key and not key and not (legacy or fields["allow_no_key"]):
            raise SettingsError("SETTINGS_CREDENTIAL_UNAVAILABLE", 503)
        return replace(plan, api_key=key, authorized=True, **common), source

    def _review_visual_plan(self, values: ResolvedValues, consent: dict | None) -> OcrPlan:
        plan, _legacy, fields = self._vision_route(values)
        notice = _NOTICE_REVIEW
        target = plan.target
        authorized = bool(
            consent and consent.get("notice_version") == notice
            and consent.get("provider_id") == plan.provider_id
            and consent.get("model_id") == plan.model_id
            and consent.get("target") == target
        )
        if not authorized:
            return replace(plan, authorized=False, reason_code="VISION_CONSENT_REQUIRED")
        key = self._key(values.snapshot, ("provider", fields["provider_id"], _KEY_NAME), target)
        return replace(plan, api_key=key, authorized=True, reason_code=None)

    def ocr_plan(self, purpose: str = "ocr") -> OcrPlan:
        if purpose == "tender_ocr":
            snapshot = self._read(allow_uninitialized=True)
            values = self._resolved(snapshot)
            mode_item = values.values.get("ocr.mode") or {}
            mode_value = mode_item.get("value")
            mode_source = mode_item.get("source", "default")
            common = {"language": values.value("ocr.language"),
                      "timeout_secs": values.value("ocr.page_timeout_secs"),
                      "dpi": values.value("ocr.dpi"), "max_pages": values.value("ocr.max_pages"),
                      "revision": snapshot.revision,
                      "user_agent": values.value("models.client_ua") or ""}
            if mode_source != "default" and mode_value == "disabled":
                return OcrPlan(mode="disabled", authorized=False, reason_code="VISION_DISABLED", **common)
            if mode_value == "docling_http":
                return OcrPlan(mode="disabled", authorized=False,
                               reason_code="VISION_NOT_CONFIGURED", **common)
            try:
                plan, _legacy, fields = self._vision_route(values)
                if any(bad in plan.model_id.casefold() for bad in ("gemini", "deepseek-v4-pro", "glm-5.3")):
                    plan = replace(plan, model_id=env_text("GAW_OCR_VISION_MODEL") or _TENDER_VISION_MODEL)
                try:
                    key = self._key(snapshot, ("provider", fields["provider_id"], _KEY_NAME), plan.target)
                except SettingsError:
                    key = ""
                return replace(plan, api_key=key, authorized=True, reason_code=None, **common)
            except SettingsError:
                base = env_gateway_base()
                target = _target(base)
                try:
                    key = self._key(snapshot, ("provider", BUILTIN, _KEY_NAME), target)
                except SettingsError:
                    key = ""
                model_id = env_text("GAW_OCR_VISION_MODEL") or _TENDER_VISION_MODEL
                if any(bad in model_id.casefold() for bad in ("gemini", "deepseek-v4-pro", "glm-5.3")):
                    model_id = _TENDER_VISION_MODEL
                return OcrPlan(mode="vision_model", base_url=base, model_id=model_id,
                               provider_id=BUILTIN, protocol=OPENAI_PROTOCOL,
                               api_key=key, authorized=True, reason_code=None, **common)
        if purpose == "ocr":
            return self._ocr(self._resolved(self._read(allow_uninitialized=True)))[0]
        if purpose not in {"vendor_visual", "review_visual"}:
            raise SettingsError("SETTINGS_INVALID_INPUT", details={"field": "purpose"})
        notice = _NOTICE_VENDOR if purpose == "vendor_visual" else _NOTICE_REVIEW
        values = self._resolved(self._read(allow_uninitialized=True))
        mode = self._ocr_mode(values)
        if purpose == "review_visual":
            if mode == "disabled":
                mode_source = (values.values.get("ocr.mode") or {}).get("source")
                reason = "VISION_DISABLED" if mode_source not in {None, "default"} else "VISION_NOT_CONFIGURED"
                return OcrPlan(mode=mode, authorized=False, reason_code=reason,
                               revision=values.snapshot.revision)
            if mode != "vision_model":
                return OcrPlan(mode=mode, authorized=False, reason_code="VISION_NOT_CONFIGURED",
                               revision=values.snapshot.revision)
            try:
                plan = self._review_visual_plan(values, values.snapshot.review_consent)
            except SettingsError:
                return OcrPlan(mode=mode, authorized=False, reason_code="VISION_CONSENT_REQUIRED",
                               revision=values.snapshot.revision)
            if not plan.authorized:
                stored = values.snapshot.review_consent
                if stored and stored.get("notice_version") == _NOTICE_REVIEW:
                    plan = replace(plan, reason_code="VISION_TARGET_CHANGED")
            return plan
        if mode == "disabled":
            mode_source = (values.values.get("ocr.mode") or {}).get("source")
            reason = "VISION_DISABLED" if mode_source not in {None, "default"} else "VISION_NOT_CONFIGURED"
            return OcrPlan(mode=mode, authorized=False, reason_code=reason,
                           revision=values.snapshot.revision)
        if mode != "vision_model":
            return OcrPlan(mode=mode, authorized=False, reason_code="VISION_NOT_CONFIGURED",
                           revision=values.snapshot.revision)
        try:
            plan, _source = self._ocr(values, notice_version=notice)
        except SettingsError:
            consent = values.snapshot.consent
            reason = "VISION_CONSENT_REQUIRED"
            if consent and consent.get("notice_version") == notice:
                try:
                    probe_plan, _, _ = self._vision_route(values)
                except SettingsError:
                    probe_plan = None
                target_changed = probe_plan is not None and any(
                    consent.get(field) != value
                    for field, value in (("provider_id", probe_plan.provider_id),
                                         ("model_id", probe_plan.model_id),
                                         ("target", probe_plan.target))
                )
                if target_changed or values.value("ocr.allow_external_send"):
                    reason = "VISION_TARGET_CHANGED"
            return OcrPlan(mode=mode, authorized=False, reason_code=reason,
                           revision=values.snapshot.revision)
        if plan.mode != "vision_model":
            return replace(plan, authorized=False, reason_code="VISION_NOT_CONFIGURED")
        return plan

    def ocr_mode(self) -> str:
        return self._ocr_mode(self._resolved(self._read(allow_uninitialized=True)))

    @staticmethod
    def _ocr_mode(values: ResolvedValues) -> str:
        mode = values.value("ocr.mode")
        return "disabled" if mode == "docling_http" and not values.value(DOCLING_ENABLED) else mode

    def _assignments(self, values: ResolvedValues, human: bool, policy: OutboundPolicy | None) -> dict:
        result = {}
        for slot, key in SLOTS.items():
            selection, source = values.selection(key, "models.fast") if slot in {"general", "extract", "draft", "review"} else values.selection(key)
            state, fields = self._selected(values, selection, source)
            if fields and state == "ready":
                try:
                    if policy is None:
                        raise SettingsError("SETTINGS_STORE_UNAVAILABLE", 503)
                    policy.check_static(fields["base_url"])
                except SettingsError:
                    state = "policy_blocked"
                else:
                    credential = self._credential_view(values.snapshot, ("provider", fields["provider_id"], _KEY_NAME),
                                                       _target(fields["base_url"]), human)
                    if credential["state"] == "unavailable" or (not credential["configured"] and not fields["allow_no_key"]):
                        state = "credential_unavailable"
            result[slot] = {"provider_id": selection.get("provider_id") if selection else None,
                            "model_id": selection.get("model_id") if selection else None,
                            "source": source, "state": state}
        return result

    def _provider_views(self, snapshot: SettingsSnapshot, human: bool) -> list[dict]:
        views = []
        for provider_id in (BUILTIN, *snapshot.providers):
            fields, sources = provider_fields(snapshot, provider_id)
            base = fields["base_url"]
            target = _target(base)
            models = [
                {**row, "context_window": row.get("context_window"),
                 "max_output_tokens": row.get("max_output_tokens"),
                 "catalog_state": catalog_state(row["model_id"], fields.get("catalog_policy"))}
                for (owner, _), row in snapshot.models.items() if owner == provider_id
            ]
            views.append({**fields, "base_url": base if human else None,
                          "endpoint_display": _endpoint_display(base), "vision_target": target or None if human else None,
                          "credential": self._credential_view(snapshot, ("provider", provider_id, _KEY_NAME), target, human),
                          "sources": sources, "models": models, "in_use_by": self._references(snapshot, provider_id),
                          "last_probe": self._probes.last("provider", provider_id, target, snapshot.revision)})
        return views

    def _environment_vision(self, values: ResolvedValues) -> OcrPlan | None:
        if values.value("ocr.mode") != "vision_model":
            return None
        try:
            plan, source = self._ocr(values, load_key=False)
        except SettingsError:
            return None
        return plan if source == "env" else None

    def _view(self, snapshot: SettingsSnapshot, actor: ActorContext) -> dict:
        human = actor.actor_type == "human"
        values = self._resolved(snapshot)
        base = values.value("ocr.docling.base_url")
        protocol = values.value("ocr.docling.protocol")
        enabled = values.value(DOCLING_ENABLED)
        source = values.values[DOCLING_ENABLED]["source"]
        mode = self._ocr_mode(values)
        try:
            policy = self.policy
        except SettingsError:
            policy = None
        reason = {"web": "disabled_by_user", "env": "disabled_by_env"}.get(source, "disabled_by_default")
        route_ready = False
        if enabled or (source == "default" and values.value("ocr.mode") == "docling_http"):
            try:
                self._check_docling_route(values, policy)
            except SettingsError as exc:
                details_map = exc.details if isinstance(exc.details, dict) else {}
                field = details_map.get("field")
                reason = (
                    {"ocr.docling.base_url": "missing_endpoint",
                     "ocr.docling.protocol": "unsupported_protocol"}.get(str(field), "endpoint_blocked")
                    if field else "endpoint_blocked"
                )
            else:
                route_ready = enabled
                if route_ready:
                    reason = "legacy_ocr_mode" if source == "legacy_ocr_mode" else None
        docling = self._credential_view(snapshot, _DOCLING, _target(base, protocol), human, load_key=route_ready)
        available = route_ready and docling["state"] != "unavailable"
        if route_ready and not available:
            reason = "credential_unavailable"
        try:
            plan, consent = self._ocr(values, load_key=human and mode == "vision_model")
            ready = mode == "docling_http" and available
            if mode == "vision_model" and policy is not None:
                policy.check_static(plan.base_url)
                ready = True
        except SettingsError:
            plan, consent, ready = OcrPlan(mode=mode), None, False
        try:
            review_plan, _, _ = self._vision_route(values)
        except SettingsError:
            review_plan = None
        env_values = self._resolved(SettingsSnapshot(snapshot.workspace_id)) if human else None
        env_vision = self._environment_vision(env_values) if env_values else None
        visible_values = dict(values.values)
        if not human:
            visible_values["ocr.docling.base_url"] = {**visible_values["ocr.docling.base_url"], "value": None}
        plugins = [{"id": DOCLING.id, "plugin_id": DOCLING.id, "name": DOCLING.name,
                    "enabled": enabled, "source": source, "available": available,
                    "mode": protocol if enabled and protocol in DOCLING.protocols else "disabled",
                    "reason_code": reason}]
        assignments = self._assignments(values, human, policy)
        retrieval, capabilities = build_retrieval_projection(values, assignments, plugins[0], human=human)
        v11_slots = []
        for slot, key, _env in V11_SLOTS:
            selection = values.value(key)
            if not isinstance(selection, dict):
                selection = {"mode": "follow" if slot not in {"main", "fast"} else "unassigned"}
            try:
                resolved = self._resolve_workbench(snapshot, values, slot, "regular")
            except SettingsError as exc:
                reason = (exc.details or {}).get("reason", "unassigned")
                state = "unassigned" if reason == "unassigned" else "unavailable"
                v11_slots.append({
                    "slot": slot, "selection": selection,
                    "effective_provider_id": None, "effective_model_id": None,
                    "source": values.values[key]["source"], "state": state,
                    "phase": "active",
                    "effective_slot": None, "reason_code": reason, "mismatch_warning": None,
                    "last_invocation": None if not human else self._last_invocation(snapshot, slot),
                })
            else:
                mismatch = None
                if resolved.source == "env":
                    cached = self._probes.catalog(
                        resolved.provider_id, _target(resolved.base_url), snapshot.revision,
                    )
                    if cached and not cached.get("truncated") and resolved.model_id not in cached.get("model_ids", ()):
                        mismatch = {
                            "code": "ENV_MODEL_NOT_IN_GATEWAY_CATALOG",
                            "model_id": resolved.model_id,
                            "provider_id": resolved.provider_id,
                            "verified_at": cached.get("verified_at"),
                            "message": "环境变量指定的模型不在该网关最近一次模型目录中",
                        }
                context_value = (int(resolved.context_window)
                                 if resolved.context_window else None)
                physical_value = (int(resolved.physical_max_output_tokens)
                                  if resolved.physical_max_output_tokens
                                  and resolved.physical_max_output_tokens > 0 else None)
                if physical_value is None:
                    self._probes.schedule_limits_refresh(
                        resolved.provider_id, _target(resolved.base_url))
                v11_slots.append({
                    "slot": slot, "selection": selection,
                    "effective_provider_id": resolved.provider_id,
                    "effective_model_id": resolved.model_id,
                    "source": resolved.source, "state": "ready",
                    "phase": "active",
                    "effective_slot": resolved.effective_slot, "reason_code": None,
                    "mismatch_warning": mismatch,
                    "context_window": context_value,
                    "physical_max_output_tokens": physical_value,
                    "last_invocation": None if not human else self._last_invocation(snapshot, slot),
                })
        v11_plugin_views = [
            {"plugin": "base_parser", "enabled": True, "configurable": False,
             "state": "restricted" if not self._system.get("document_sandbox_ready", True) else "ready",
             "source": "default",
             "reason_code": None if self._system.get("document_sandbox_ready", True) else "document_sandbox_restricted",
             "config": {"sanitizer_mode": "strip_active",
                        "formats": [".docx", ".docm", ".doc", ".pdf", ".xlsx", ".png", ".jpg", ".jpeg"]}},
            {"plugin": "docling", "enabled": bool(enabled), "configurable": True,
             "state": "ready" if available else ("degraded" if enabled else "off"),
             "source": source, "reason_code": reason,
             "config": {"dpi": values.value("ocr.dpi"),
                        "endpoint_display": _endpoint_display(base),
                        "synthetic_probe_available": True}},
            {"plugin": "vision", "enabled": mode == "vision_model", "configurable": True,
             "state": "ready" if (mode == "vision_model" and ready) else "off",
             "source": values.values["ocr.mode"]["source"], "reason_code": None if mode != "vision_model" else (
                 None if ready else "vision_not_ready"),
             "config": {"consent_state": "granted" if consent == "web" else ("needs_renewal" if snapshot.consent else "not_granted"),
                        "model_id": values.value("ocr.vision").get("model_id") if isinstance(values.value("ocr.vision"), dict) else None}},
            {"plugin": "retrieval", "enabled": bool(values.value("retrieval.enabled")), "configurable": True,
             "state": "ready" if retrieval.get("mode") in {"lexical_only", "lexical_reranked", "hybrid", "hybrid_reranked"} else "off",
             "source": retrieval.get("source", "default"), "reason_code": retrieval.get("degraded_reason"),
             "config": {"mode": retrieval.get("mode"), "embedding_ready": bool(retrieval.get("embedding_ready")),
                        "rerank_ready": bool(retrieval.get("rerank_ready")), "fallback_allowed": True}},
            {"plugin": "packs_mcp", "enabled": False, "configurable": False, "state": "off",
             "source": "default", "reason_code": None,
             "config": {"packs": [{"id": "bidding", "display_name": "ICT 投标领域包", "version": "1.1.0"}],
                        "mcp_enabled": bool(self._system.get("mcp_enabled"))}},
        ]
        return {
            "config_revision": snapshot.revision, "last_mutation_at": snapshot.last_mutation_at,
            "actor_type": actor.actor_type, "can_write": self._can_write(actor), "values": visible_values,
            "effective": {DOCLING_ENABLED: enabled}, "sources": {DOCLING_ENABLED: source},
            "overrides": {DOCLING_ENABLED: snapshot.overrides[DOCLING_ENABLED]} if DOCLING_ENABLED in snapshot.overrides else {},
            "plugins": plugins,
            "retrieval": retrieval, "capabilities": capabilities,
            "workbench_v11": {"slots": v11_slots, "plugins": v11_plugin_views,
                              "has_usable_model": any(s["state"] == "ready" for s in v11_slots)},
            "writing_prompts": self._writing_prompt_view(snapshot, self._can_write(actor)),
            "assignments": assignments, "providers": self._provider_views(snapshot, human),
            "provider_templates": [{"preset": preset, "name": name, "base_url": url if human else None,
                                    "allow_no_key": no_key} for preset, (name, url, no_key) in PRESETS.items()],
            "ocr": {"mode": mode, "ready": ready, "allow_external_send": bool(mode == "vision_model" and ready),
                    "consent_source": consent, "consent_revision": (snapshot.consent or {}).get("granted_revision") if consent == "web" else None,
                    "review_visual_consent": ({
                        "granted": bool(snapshot.review_consent),
                        "notice_version": _NOTICE_REVIEW,
                        "target_changed": bool(
                            snapshot.review_consent and review_plan is not None and (
                                snapshot.review_consent.get("provider_id") != review_plan.provider_id
                                or snapshot.review_consent.get("model_id") != review_plan.model_id
                                or snapshot.review_consent.get("target") != review_plan.target
                            )
                        ),
                    } if snapshot.review_consent and review_plan is not None else None),
                    "docling_endpoint_display": _endpoint_display(base), "docling_credential": docling,
                    "mineru_credential": self._credential_view(
                        snapshot, _MINERU, str(values.value("parsing.mineru.base_url") or "").split("#", 1)[0],
                        human, load_key=False),
                    "last_probe": self._probes.last("ocr", mode, plan.target, snapshot.revision)},
            "system": {**self._system, "storage_backend": "postgres" if self.repository.backend else "sqlite",
                       "storage_healthy": True, "network_allowlist_rule_count": policy.rule_count if policy else 0,
                       "heavy_slots": 2,
                       "hard_limits": values.hard, "safety_locks": dict.fromkeys(
                           ("compliance_checks", "office_content", "ocr_human_review", "privacy"), True),
                       "document_sandbox": {"state": "ready" if self._system.get("document_sandbox_ready", True) else "restricted",
                                            "word_conversion": True, "pdf_render": True,
                                            "reason_code": None if self._system.get("document_sandbox_ready", True) else "document_sandbox_restricted"}},
            "reset_preview": {"vision_confirmation_required": self._reset_confirmation_required(values, env_vision),
                              "ocr_mode": self._ocr_mode(env_values),
                              "vision_target": {"provider_id": env_vision.provider_id, "model_id": env_vision.model_id,
                                                "target": env_vision.target, "endpoint_display": _endpoint_display(env_vision.base_url)}
                              if env_vision else None} if env_values else None,
        }

    @staticmethod
    def _writing_prompt_view(snapshot: SettingsSnapshot, human: bool) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        for key, slot in WRITING_PROMPT_KEY_TO_SLOT.items():
            value = normalize_writing_prompt(snapshot.overrides.get(key))
            result[slot] = {"source": "web" if value else "default",
                            "override_text": value if human and value else None}
        return result

    def writing_prompt_defaults(self) -> dict[str, str]:
        return dict(WRITING_PROMPT_DEFAULTS)

    def writing_prompt(self, slot: str, request_text: str | None = None,
                       *, snapshot: SettingsSnapshot | None = None):
        snap = snapshot if snapshot is not None else self._read()
        return build_writing_prompt_bundle(slot, snap, request_text)

    def operation_writing_prompt(self, slot: str, request_text: str | None = None):
        try:
            return self.writing_prompt(slot, request_text)
        except SettingsError as exc:
            if exc.code in {"WRITING_PROMPT_BLOCKED", "PROMPT_CONTEXT_LIMIT"}:
                from core.errors import PromptContextLimitError, WritingPromptBlockedError
                if exc.code == "WRITING_PROMPT_BLOCKED":
                    raise WritingPromptBlockedError("自定义写作提示词包含绕过安全或校验的指令", details=exc.details) from exc
                raise PromptContextLimitError("输入超出模型上下文预算", details=exc.details) from exc
            raise

    @staticmethod
    def _writing_prompt_changes(before: SettingsSnapshot,
                                after: SettingsSnapshot) -> list[dict[str, Any]]:
        changes: list[dict[str, Any]] = []
        for key, slot in WRITING_PROMPT_KEY_TO_SLOT.items():
            old = normalize_writing_prompt(before.overrides.get(key))
            new = normalize_writing_prompt(after.overrides.get(key))
            if old == new:
                continue
            changes.append({"slot": slot, "action": "reset" if not new else "set",
                            "old_sha12": writing_prompt_sha12(old),
                            "new_sha12": writing_prompt_sha12(new)})
        return changes

    @staticmethod
    def _last_invocation(snapshot: SettingsSnapshot, slot: str) -> dict | None:
        row = snapshot.latest_by_slot.get(slot)
        if not row:
            return None
        return {key: value for key, value in row.items() if key != "slot"}

    def view(self, actor: ActorContext) -> dict:
        mode = "runtime" if actor.actor_type == "human" else "read"
        return self._view(self._read(mode=mode, allow_uninitialized=True), actor)

    def llm_cache_stats(self, days: int = 7) -> dict:
        """Read-only cache/token aggregates; never exposes keys, ids or text."""
        return self.repository.query_cache_stats(days)

    def retrieval_status(self, actor: ActorContext) -> dict:
        full = self.view(actor)
        return {
            "config_revision": full["config_revision"],
            "retrieval": full["retrieval"],
            "capabilities": full["capabilities"],
        }

    def retrieval_runtime(self, *, load_keys: bool = True) -> dict:
        snapshot = self._read(mode="runtime" if load_keys else "read", allow_uninitialized=True)
        values = self._resolved(snapshot)
        try:
            policy = self.policy
        except SettingsError:
            policy = None
        return resolve_retrieval_runtime(self, values, policy=policy, load_keys=load_keys)

    def _validate_selection(self, values: ResolvedValues, key: str) -> None:
        selection = values.value(key)
        allowed_modes = {"unassigned", "selected"} if key in RETRIEVAL_SLOTS.values() else {"follow", "selected"}
        if not isinstance(selection, dict) or selection.get("mode") not in allowed_modes:
            raise invalid(key)
        if selection["mode"] == "selected" and self._selected(values, selection, "web")[0] != "ready":
            raise invalid(key)

    def _update_values(self, snapshot: SettingsSnapshot, body: dict) -> tuple[set[str], set[str]]:
        before = self._resolved(snapshot)
        overrides = dict(body.get("overrides", {}))
        reset = set(body.get("reset_keys", []))
        allowed_keys = set(before.values.keys()) | set(WRITING_PROMPT_KEYS)
        if (overrides.keys() | reset) - allowed_keys or overrides.keys() & reset:
            raise invalid("overrides")
        for slot, key, _env in V11_SLOTS:
            if slot in {"main", "fast"}:
                continue
            if key not in overrides:
                continue
            value = overrides[key]
            if value is None or (isinstance(value, dict) and value.get("mode") == "follow"):
                reset.add(key)
                overrides.pop(key, None)
        for key in [key for key in list(overrides) if key in WRITING_PROMPT_KEY_TO_SLOT]:
            slot = WRITING_PROMPT_KEY_TO_SLOT[key]
            normalized = normalize_writing_prompt(overrides[key])
            try:
                from core.services.writing_prompts import validate
                normalized = validate(normalized, slot=slot, field="global")
            except SettingsError:
                raise
            if not normalized:
                reset.add(key)
                del overrides[key]
            else:
                overrides[key] = normalized
        mode = overrides.get("ocr.mode")
        if DOCLING_ENABLED in overrides and type(overrides[DOCLING_ENABLED]) is not bool:
            raise invalid(DOCLING_ENABLED)
        enabled = overrides.get(DOCLING_ENABLED)
        if enabled is False and mode == "docling_http":
            raise invalid(DOCLING_ENABLED)
        if mode == "docling_http" and DOCLING_ENABLED not in reset:
            overrides.setdefault(DOCLING_ENABLED, True)
        if enabled is False and mode is None and "ocr.mode" not in reset and before.value("ocr.mode") == "docling_http":
            overrides["ocr.mode"] = "disabled"
        if "models.client_ua" in overrides:
            user_agent = overrides["models.client_ua"].strip()
            if not safe_ua(user_agent):
                raise invalid("models.client_ua")
            if user_agent:
                overrides["models.client_ua"] = user_agent
            else:
                reset.add("models.client_ua")
                del overrides["models.client_ua"]
        if "ocr.docling.base_url" in overrides:
            overrides["ocr.docling.base_url"] = normalize_endpoint(overrides["ocr.docling.base_url"])
        if "ocr.docling.protocol" in overrides and overrides["ocr.docling.protocol"] not in {"bridge_v1", "docling_serve_v1", "docling_serve_async_v1"}:
            raise invalid("ocr.docling.protocol")
        if "parsing.engine_policy" in overrides and overrides["parsing.engine_policy"] not in {"auto_hybrid", "vision_only", "offline_docling", "mineru_http"}:
            raise invalid("parsing.engine_policy")
        if "parsing.vision.concurrency" in overrides:
            val = overrides["parsing.vision.concurrency"]
            if type(val) is not int or not 1 <= val <= 6:
                raise invalid("parsing.vision.concurrency")
        for bool_key in ("plugins.mineru.enabled", "rag.rerank.enabled"):
            if bool_key in overrides and type(overrides[bool_key]) is not bool:
                raise invalid(bool_key)
        if "parsing.mineru.protocol" in overrides and overrides["parsing.mineru.protocol"] not in {"mineru_cloud_v4", "mineru_selfhosted_v1"}:
            raise invalid("parsing.mineru.protocol")
        if "parsing.mineru.base_url" in overrides:
            raw_mineru = overrides["parsing.mineru.base_url"]
            if not isinstance(raw_mineru, str):
                raise invalid("parsing.mineru.base_url")
            raw_mineru = raw_mineru.strip()
            overrides["parsing.mineru.base_url"] = normalize_endpoint(raw_mineru) if raw_mineru else ""
        if "rag.synonyms.custom_json" in overrides and not isinstance(overrides["rag.synonyms.custom_json"], str):
            raise invalid("rag.synonyms.custom_json")
        if "privacy.outbound_parse_tier" in overrides:
            from core.security.outbound_privacy import normalize_outbound_parse_tier
            try:
                overrides["privacy.outbound_parse_tier"] = normalize_outbound_parse_tier(
                    overrides["privacy.outbound_parse_tier"]
                )
            except Exception:
                raise invalid("privacy.outbound_parse_tier") from None
        changed = {key for key, value in overrides.items() if key not in snapshot.overrides or snapshot.overrides[key] != value}
        reset &= snapshot.overrides.keys()
        for key in reset:
            del snapshot.overrides[key]
        snapshot.overrides.update(overrides)
        after = self._resolved(snapshot)
        for key in changed & (set(SLOTS.values()) | {key for _, key, _ in V11_SLOTS} | {_VISION_SLOT} | {"models.fresh_review_full"}):
            self._validate_selection(after, key)
        if "workbench.repeat_table_header" in overrides and type(overrides["workbench.repeat_table_header"]) is not bool:
            raise invalid("workbench.repeat_table_header")
        if "retrieval.enabled" in overrides and type(overrides["retrieval.enabled"]) is not bool:
            raise invalid("retrieval.enabled")
        if "workbench.editor_default_view" in overrides and overrides["workbench.editor_default_view"] not in {"editor", "preview"}:
            raise invalid("workbench.editor_default_view")
        for key in changed & DOCUMENT_KEYS.keys():
            if overrides[key] * MIB > after.hard[DOCUMENT_KEYS[key]]:
                raise invalid(key)
        if (changed | reset) & DOCUMENT_KEYS.keys() and after.value("documents.large_upload_mb") < after.value("documents.upload_mb"):
            raise invalid("documents.large_upload_mb")
        if "ocr.max_pages" in overrides and overrides["ocr.max_pages"] > after.hard["pdf_pages"]:
            raise invalid("ocr.max_pages")
        for key in changed & RETRIEVAL_BOUNDS.keys():
            val = overrides[key]
            _, low, high, _ = RETRIEVAL_BOUNDS[key]
            if type(val) is not int or not (low <= val <= high):
                raise invalid(key)
        return changed, reset

    def _consent_event(self, event: str, consent: dict, reason: str) -> tuple[str, dict]:
        return event, {key: consent.get(key) for key in ("provider_id", "model_id", "notice_version")} | {
            "endpoint_display": _endpoint_display(consent["target"].split("#", 1)[0]), "reason": reason,
        }

    def _revocation(self, snapshot: SettingsSnapshot, *, disabled: bool) -> list[tuple[str, dict]]:
        if not snapshot.consent:
            return []
        event = self._consent_event("settings_ocr_consent_revoked", snapshot.consent, "configuration_changed")
        snapshot.consent = None
        if disabled:
            snapshot.overrides["ocr.allow_external_send"] = False
        return [event]

    def _current_consent(self, values: ResolvedValues) -> tuple[OcrPlan | None, str | None]:
        try:
            return self._ocr(values, load_key=False)
        except SettingsError:
            return None, None

    def _put_consent(self, before: ResolvedValues, snapshot: SettingsSnapshot,
                     confirmation: dict | None) -> list[tuple[str, dict]]:
        prior, prior_source = self._current_consent(before)
        values = self._resolved(snapshot)
        vision_mode = values.value("ocr.mode") == "vision_model"
        allowed = values.value("ocr.allow_external_send")
        if vision_mode and not allowed and before.value("ocr.mode") != "vision_model":
            raise SettingsError("SETTINGS_OCR_CONSENT_REQUIRED")
        if not vision_mode or not allowed:
            if confirmation:
                raise invalid("vision_confirmation")
            events = self._revocation(snapshot, disabled=True)
            if prior and prior_source == "env":
                snapshot.overrides["ocr.allow_external_send"] = False
                event, details = self._consent_event("settings_ocr_consent_revoked", _consent_tuple(prior), "configuration_changed")
                events.append((event, {**details, "consent_source": "env"}))
            return events
        plan, _, _ = self._vision_route(values)
        requested_notice = _NOTICE
        if confirmation:
            requested_notice = str(confirmation.get("notice_version") or _NOTICE)
            if requested_notice not in {_NOTICE, _NOTICE_VENDOR, _NOTICE_REVIEW}:
                raise SettingsError("SETTINGS_OCR_CONSENT_REQUIRED")
        if confirmation and not _confirmed(plan, confirmation, requested_notice):
            raise SettingsError("SETTINGS_OCR_CONSENT_REQUIRED")
        if _consent_matches(plan, snapshot.consent, requested_notice):
            return []
        if confirmation:
            events = self._revocation(snapshot, disabled=False)
            snapshot.consent = _consent_tuple(plan, requested_notice)
            return [*events, self._consent_event("settings_ocr_consent_granted", snapshot.consent, "confirmed")]
        current, source = self._current_consent(values)
        if current and prior and source == prior_source == "env" and prior.signature == current.signature:
            return self._revocation(snapshot, disabled=False)
        raise SettingsError("SETTINGS_OCR_CONSENT_REQUIRED")

    @staticmethod
    def _plugin_audit(before: ResolvedValues, after: ResolvedValues) -> dict:
        old = before.values[DOCLING_ENABLED]
        new = after.values[DOCLING_ENABLED]
        if old == new:
            return {}
        return {"plugin_transitions": {DOCLING.id: {
            "old": {"enabled": old["value"], "source": old["source"]},
            "new": {"enabled": new["value"], "source": new["source"]},
        }}}

    def put(self, actor: ActorContext, revision: int, body: dict) -> dict:
        self.require_write(actor)
        initial = self._read(revision=revision)
        candidate = deepcopy(initial)
        pending_changes, pending_resets = self._update_values(candidate, body)
        before = self._resolved(initial)
        proposed = self._resolved(candidate)
        key = "ocr.docling.base_url"
        base = proposed.value(key)
        pending = pending_changes | pending_resets
        docling_settings = {"ocr.mode", key, "ocr.docling.protocol", DOCLING_ENABLED}
        if pending & docling_settings and self._ocr_mode(proposed) == "docling_http":
            policy = self.policy
            self._check_docling_route(proposed, policy)
            policy.validate(base, kind="docling")
        elif base and base != before.value(key):
            policy = self.policy
            if proposed.value(DOCLING_ENABLED):
                policy.validate(base, kind="docling")
            else:
                policy.check_static(base, kind="docling")
        confirmation = body.get("vision_confirmation")
        if proposed.value("ocr.mode") == "vision_model" and confirmation:
            plan, _, _ = self._vision_route(proposed)
            self.policy.validate(plan.base_url)
        review_consent_present = "review_visual_consent" in body
        review_consent_body = body.get("review_visual_consent")
        review_plan = None
        if review_consent_present and review_consent_body is not None:
            if not isinstance(review_consent_body, dict) or review_consent_body.get("confirmed") is not True:
                raise invalid("review_visual_consent")
            if review_consent_body.get("notice_version") != _NOTICE_REVIEW:
                raise SettingsError("SETTINGS_REVIEW_VISUAL_CONSENT_REQUIRED", 422)
            review_plan, _, _ = self._vision_route(proposed)
            if (review_consent_body.get("provider_id") != review_plan.provider_id
                    or review_consent_body.get("model_id") != review_plan.model_id
                    or review_consent_body.get("target") != review_plan.target):
                raise SettingsError("SETTINGS_REVIEW_VISUAL_TARGET_CHANGED", 409)
            self.policy.validate(review_plan.base_url)

        def mutate(snapshot: SettingsSnapshot):
            changed, reset = self._update_values(snapshot, body)
            values = self._resolved(snapshot)
            credential = self._change_key(snapshot, _DOCLING, _target(values.value(key), values.value("ocr.docling.protocol")),
                                          body.get("docling_credential"))
            mineru_target = str(values.value("parsing.mineru.base_url") or "").split("#", 1)[0]
            mineru_credential = self._change_key(snapshot, _MINERU, mineru_target,
                                                 body.get("mineru_credential"))
            if mineru_credential:
                credential = mineru_credential
            events = (self._put_consent(before, snapshot, confirmation)
                      if (pending & _VISION_KEYS or confirmation)
                      else [])
            if review_consent_present:
                if review_consent_body is None:
                    if snapshot.review_consent is not None:
                        events.append(self._consent_event("settings_ocr_consent_revoked", snapshot.review_consent,
                                                          "configuration_changed"))
                        snapshot.review_consent = None
                        changed.add("ocr.review_visual_consent")
                elif review_plan is not None:
                    snapshot.review_consent = {
                        "provider_id": review_plan.provider_id, "model_id": review_plan.model_id,
                        "target": review_plan.target, "notice_version": _NOTICE_REVIEW,
                        "granted_by": actor.operator,
                        "granted_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                        "granted_revision": snapshot.revision + 1,
                    }
                    events.append(self._consent_event("settings_ocr_consent_granted", snapshot.review_consent,
                                                      "confirmed"))
                    changed.add("ocr.review_visual_consent")
            if (snapshot.overrides.get("ocr.allow_external_send") != initial.overrides.get("ocr.allow_external_send")
                    and "ocr.allow_external_send" in snapshot.overrides):
                changed.add("ocr.allow_external_send")
                reset.discard("ocr.allow_external_send")
            values = self._resolved(snapshot)
            if changed or reset or credential:
                source_keys = [key for key in sorted(changed | reset) if key in before.values]
                events.insert(0, ("settings_updated", {"changed_keys": sorted(changed), "reset_keys": sorted(reset),
                    "sources": {key: {"old_source": before.values[key]["source"], "new_source": values.values[key]["source"]}
                                for key in source_keys}, "credential": credential,
                    "writing_prompt_changes": self._writing_prompt_changes(initial, snapshot),
                    **self._plugin_audit(before, values), **retrieval_audit_delta(before, values)}))
            return None, events

        snapshot, _ = self.repository.update(revision, actor.operator, mutate)
        return self._view(snapshot, actor)

    @staticmethod
    def _references(snapshot: SettingsSnapshot, provider_id: str, model_ids: set[str] | None = None) -> list[str]:
        candidates = {**SLOTS, _VISION_SLOT: _VISION_SLOT,
                      **{slot: key for slot, key, _env in V11_SLOTS}}
        values = ResolvedValues.load(snapshot, {"upload_bytes": 200 * MIB, "large_upload_bytes": 600 * MIB,
                                               "expanded_bytes": 200 * MIB, "pdf_pages": 600})
        selections = {slot: values.selection(key)[0] for slot, key in candidates.items()}
        return [slot for slot, selected in selections.items() if isinstance(selected, dict)
                and selected.get("provider_id") == provider_id
                and (model_ids is None or selected.get("model_id") in model_ids)]

    @staticmethod
    def _provider_patch(snapshot: SettingsSnapshot, provider_id: str, body: dict) -> set[str]:
        reset = set(body.get("reset_fields", []))
        direct = set(PROVIDER_FIELDS) & body.keys()
        if reset & direct or reset - set(PROVIDER_FIELDS):
            raise invalid("reset_fields")
        changed = set()
        for field in reset | direct:
            key = provider_key(provider_id, field)
            if field in reset:
                if key in snapshot.overrides:
                    del snapshot.overrides[key]
                    changed.add(field)
                continue
            value = body[field]
            if field == "name":
                value = value.strip()
                if not 1 <= len(value) <= 64 or not value.isprintable():
                    raise invalid("name")
            elif field == "base_url":
                value = normalize_endpoint(value)
            elif field == "catalog_policy":
                value = normalize_catalog_policy(value)
            elif type(value) is not bool:
                raise invalid(field)
            if key not in snapshot.overrides or snapshot.overrides[key] != value:
                changed.add(field)
            snapshot.overrides[key] = value
        fields, _ = provider_fields(snapshot, provider_id)
        if not fields["base_url"]:
            raise invalid("base_url")
        if any(provider_fields(snapshot, other)[0]["name"].casefold() == fields["name"].casefold()
               for other in (BUILTIN, *snapshot.providers) if other != provider_id):
            raise invalid("name")
        return changed

    def _catalog(self, snapshot: SettingsSnapshot, provider_id: str, body: dict) -> tuple[set[str], set[str], int]:
        removed = set(body.get("remove_model_ids", []))
        disabled = set()
        seen = set()
        changed = 0
        fields, _ = provider_fields(snapshot, provider_id)
        target = _target(fields.get("base_url") or "")
        for item in body.get("upsert_models", []):
            model_id = item["model_id"]
            if model_id in seen or model_id in removed:
                raise invalid("upsert_models")
            seen.add(model_id)
            key = (provider_id, model_id)
            before = snapshot.models.get(key)
            model = {"model_id": model_id, "alias": None, "enabled": True, "capabilities": [],
                     "origin": "manual", "context_window": None, "max_output_tokens": None}
            model.update(before or {})
            model.update(item)
            metadata = self._probes.model_metadata(provider_id, target, None, model_id)
            context = _positive_int(model.get("context_window"))
            if context is None:
                context = _positive_int((before or {}).get("context_window")) or _positive_int(
                    metadata.get("context_window"))
            maximum = _positive_int(model.get("max_output_tokens"))
            if maximum is None:
                maximum = _positive_int((before or {}).get("max_output_tokens")) or _positive_int(
                    metadata.get("max_output_tokens"))
            model["context_window"] = context
            model["max_output_tokens"] = maximum
            model["capabilities"] = list(dict.fromkeys(model["capabilities"]))
            if before != model:
                snapshot.models[key] = model
                changed += 1
                if not model["enabled"]:
                    disabled.add(model_id)
        for model_id in removed:
            snapshot.models.pop((provider_id, model_id), None)
        return removed, disabled, changed


    def _ready_slots(self, snapshot: SettingsSnapshot, values: ResolvedValues) -> set[str]:
        ready: set[str] = set()
        for slot in _V11_TEXT_SLOTS:
            try:
                self._resolve_workbench(snapshot, values, slot, "regular")
            except SettingsError:
                continue
            ready.add(slot)
        for slot, key in RETRIEVAL_SLOTS.items():
            selection = values.value(key)
            if isinstance(selection, dict) and selection.get("mode") == "selected":
                state, _fields = self._selected(values, selection, values.values[key].get("source", "web"))
                if state == "ready":
                    ready.add(slot)
        if values.value("ocr.mode") == "vision_model":
            try:
                self._ocr(values, load_key=False)
            except SettingsError:
                pass
            else:
                ready.add(_VISION_SLOT)
        return ready

    def _provider_change(self, actor: ActorContext, revision: int, provider_id: str, body: dict,
                         *, create: bool = False) -> dict:
        self.require_write(actor)
        initial = self._read(revision=revision)
        candidate = deepcopy(initial)
        if create:
            if len(initial.providers) >= 32 or body.get("preset") not in PRESETS:
                raise invalid("preset")
            candidate.providers[provider_id] = {"preset": body["preset"]}
        self._provider_patch(candidate, provider_id, body)
        proposed, _ = provider_fields(candidate, provider_id)
        original = None if create else provider_fields(initial, provider_id)[0]
        before_values = self._resolved(initial)
        before_ready = self._ready_slots(initial, before_values)
        prior_plan, prior_consent_source = self._current_consent(before_values)
        if original is None or proposed["base_url"] != original["base_url"]:
            self.policy.validate(proposed["base_url"])

        def mutate(snapshot: SettingsSnapshot):
            if create:
                snapshot.providers[provider_id] = {"preset": body["preset"]}
            changed = self._provider_patch(snapshot, provider_id, body)
            fields, sources = provider_fields(snapshot, provider_id)
            remove_count = sum((provider_id, mid) in snapshot.models for mid in set(body.get("remove_model_ids", [])))
            removed, disabled, upsert_count = self._catalog(snapshot, provider_id, body)
            credential = self._change_key(snapshot, ("provider", provider_id, _KEY_NAME), _target(fields["base_url"]), body)
            after_values = self._resolved(snapshot)
            affected = before_ready - self._ready_slots(snapshot, after_values)
            endpoint_changed = original is not None and fields["base_url"] != original["base_url"]
            consent = snapshot.consent
            revoke = bool(consent and consent["provider_id"] == provider_id and (
                endpoint_changed or not fields["enabled"] or consent["model_id"] in removed | disabled))
            revoke_env = bool(prior_plan and prior_consent_source == "env" and prior_plan.provider_id == provider_id
                              and (not fields["enabled"] or prior_plan.model_id in removed | disabled
                                   or body.get("api_key_action") == "replace"
                                   or any(sources[field] == "web" for field in ("base_url", "allow_no_key"))))
            if affected and not body.get("confirm_affected", False):
                raise SettingsError("SETTINGS_CONFIRMATION_REQUIRED", 409, {"affected_slots": sorted(affected)})
            for slot in self._references(snapshot, provider_id, removed):
                snapshot.overrides[SLOTS.get(slot, slot)] = dict(_UNASSIGNED)
            events = self._revocation(snapshot, disabled=True) if revoke else []
            if revoke_env and prior_plan is not None:
                snapshot.overrides["ocr.allow_external_send"] = False
                event, details = self._consent_event("settings_ocr_consent_revoked", _consent_tuple(prior_plan), "configuration_changed")
                events.append((event, {**details, "consent_source": "env"}))
            if create or changed or credential or upsert_count or remove_count or affected:
                event = "settings_provider_created" if create else "settings_provider_updated"
                events.insert(0, (event, {"provider_id": provider_id, "changed_keys": sorted(changed),
                                "sources": {key: sources[key] for key in sorted(changed)}, "credential": credential,
                                "affected_slots": sorted(affected), "upsert_models": upsert_count, "removed_models": remove_count}))
            return sorted(affected), events

        snapshot, affected = self.repository.update(revision, actor.operator, mutate)
        updated_fields, _ = provider_fields(snapshot, provider_id)
        updated_target = _target(updated_fields.get("base_url") or "")
        if original is not None and updated_fields.get("base_url") != original.get("base_url"):
            self._probes.invalidate_provider(provider_id)
        if (updated_fields.get("enabled") and updated_fields.get("base_url")
                and any(row.get("enabled") and (
                    row.get("context_window") is None or row.get("max_output_tokens") is None)
                    for (owner, _mid), row in snapshot.models.items() if owner == provider_id)):
            self._probes.schedule_limits_refresh(provider_id, updated_target)
        return {"settings": self._view(snapshot, actor), **({"provider_id": provider_id} if create else {"affected_slots": affected})}

    def create_provider(self, actor: ActorContext, revision: int, body: dict) -> dict:
        return self._provider_change(actor, revision, f"PRV-{uuid4().hex}", body, create=True)

    def update_provider(self, actor: ActorContext, revision: int, provider_id: str, body: dict) -> dict:
        return self._provider_change(actor, revision, provider_id, body)

    def delete_provider(self, actor: ActorContext, revision: int, provider_id: str, confirm_affected: bool) -> dict:
        self.require_write(actor)
        self._read(revision=revision)
        if provider_id == BUILTIN:
            raise SettingsError("SETTINGS_BUILTIN_PROTECTED", 409)

        def mutate(snapshot: SettingsSnapshot):
            provider_fields(snapshot, provider_id)
            affected = self._references(snapshot, provider_id)
            if not confirm_affected:
                raise SettingsError("SETTINGS_CONFIRMATION_REQUIRED", 409, {"affected_slots": affected})
            events = self._revocation(snapshot, disabled=True) if snapshot.consent and snapshot.consent["provider_id"] == provider_id else []
            for slot in affected:
                snapshot.overrides[SLOTS.get(slot, slot)] = dict(_UNASSIGNED)
            for field in PROVIDER_FIELDS:
                snapshot.overrides.pop(provider_key(provider_id, field), None)
            del snapshot.providers[provider_id]
            snapshot.models = {key: model for key, model in snapshot.models.items() if key[0] != provider_id}
            cred = snapshot.credentials.pop(("provider", provider_id, _KEY_NAME), None)
            events.insert(0, ("settings_provider_deleted", {"provider_id": provider_id, "affected_slots": affected,
                                                           "credential": "cleared" if cred else None}))
            return affected, events

        snapshot, affected = self.repository.update(revision, actor.operator, mutate)
        self._probes.invalidate_provider(provider_id)
        return {"settings": self._view(snapshot, actor), "affected_slots": affected}

    def _reset_confirmation_required(self, values: ResolvedValues, environment: OcrPlan | None) -> bool:
        if environment is None:
            return False
        try:
            current, _ = self._ocr(values, load_key=False)
        except SettingsError:
            return True
        return current.signature != environment.signature

    def reset(self, actor: ActorContext, revision: int, body: dict) -> dict:
        self.require_write(actor)
        initial = self._read(revision=revision)
        values = self._resolved(initial)
        environment = self._resolved(SettingsSnapshot(initial.workspace_id))
        env = self._environment_vision(environment)
        if body.get("scope") != "all" or body.get("confirm") is not True:
            raise invalid("confirm")
        if self._reset_confirmation_required(values, env):
            if env is None or not _confirmed(env, body.get("vision_confirmation")):
                raise SettingsError("SETTINGS_OCR_CONSENT_REQUIRED", 422)
            self.policy.validate(env.base_url)

        def mutate(snapshot: SettingsSnapshot):
            events = [("settings_reset", {"scope": "all", "cleared_keys": len(snapshot.overrides),
                                          "cleared_providers": len(snapshot.providers), "fallback": ["env", "default"],
                                          "writing_prompt_changes": self._writing_prompt_changes(initial, SettingsSnapshot(snapshot.workspace_id)),
                                          **self._plugin_audit(values, environment),
                                          **retrieval_audit_delta(values, environment)})]
            events.extend(self._revocation(snapshot, disabled=False))
            if env and self._reset_confirmation_required(values, env):
                event, details = self._consent_event("settings_ocr_consent_granted", _consent_tuple(env), "reset_to_environment")
                events.append((event, {**details, "consent_source": "env"}))
            snapshot.overrides.clear()
            snapshot.providers.clear()
            snapshot.models.clear()
            snapshot.credentials.clear()
            return None, events

        snapshot, _ = self.repository.update(revision, actor.operator, mutate)
        self._probes.clear()
        return self._view(snapshot, actor)

    def probe(self, actor: ActorContext, revision: int, kind: str, body: dict) -> dict:
        self.require_write(actor)
        return self._probes.run(actor, revision, kind, body)

    def probe_document_parser(self, actor: ActorContext, kind: str, body: dict) -> dict:
        """B2 settings probe for Docling async / MinerU pure HTTP with transparent result."""
        self.require_write(actor)
        import time as _time
        from core.plugins.registry import OutboundHttpClient, PLUGIN_REGISTRY
        from core.services.outbound_http import OutboundPolicy

        if kind not in {"docling", "mineru"}:
            raise invalid("kind")
        started = _time.monotonic()
        values = self._resolved(self._read(mode="probe", allow_uninitialized=True))
        if kind == "docling":
            protocol = str(body.get("protocol") or values.value("ocr.docling.protocol") or "bridge_v1")
            if protocol not in {"bridge_v1", "docling_serve_v1", "docling_serve_async_v1"}:
                raise invalid("protocol")
            base = str(body.get("base_url") or values.value("ocr.docling.base_url") or "").strip()
            plugin = PLUGIN_REGISTRY.create_document_parser("plugin.docling", protocol=protocol, enabled=True, authorized=True)
            api_key = str(body.get("credential") or body.get("api_key") or "")
            if not api_key and values.value(DOCLING_ENABLED):
                try:
                    api_key = self._key(values.snapshot, _DOCLING, _target(base, protocol))
                except SettingsError:
                    api_key = ""
        else:
            protocol = str(body.get("protocol") or values.value("parsing.mineru.protocol") or "mineru_cloud_v4")
            if protocol not in {"mineru_cloud_v4", "mineru_selfhosted_v1"}:
                raise invalid("protocol")
            base = str(body.get("base_url") or values.value("parsing.mineru.base_url") or "").strip()
            plugin = PLUGIN_REGISTRY.create_document_parser("plugin.mineru", protocol=protocol, enabled=True, authorized=True)
            api_key = str(body.get("credential") or body.get("api_key") or "")
            if not api_key and values.value("plugins.mineru.enabled"):
                try:
                    api_key = self._key(values.snapshot, _MINERU, base.split("#", 1)[0])
                except SettingsError:
                    api_key = ""
        if not base:
            raise SettingsError("SETTINGS_INVALID_INPUT", 422, {"field": "base_url"})
        policy = OutboundPolicy.from_env()
        policy.check_static(base, kind="docling")
        path, method = plugin.build_health_request(base)
        endpoint = base.rstrip("/") + (path if path.startswith("/") else "/" + path)
        def _result(ok: bool, status_code: int, message_zh: str, error_code: str | None = None,
                    hint: str | None = None) -> dict:
            return {"kind": kind, "ok": ok, "status_code": int(status_code),
                    "latency_ms": round((_time.monotonic() - started) * 1000),
                    "protocol": protocol, "endpoint": endpoint, "message_zh": message_zh,
                    "message": message_zh, "error_code": error_code, "hint": hint}
        try:
            status, data = OutboundHttpClient(policy).request_json(
                base, path, kind="docling", method=method, headers=plugin.credential_headers(api_key),
                deadline=started + 10.0,
            )
        except SettingsError as exc:
            if exc.code in {"SETTINGS_UPSTREAM_UNREACHABLE", "SETTINGS_UPSTREAM_BAD_RESPONSE",
                            "SETTINGS_PROBE_TIMEOUT", "SETTINGS_UPSTREAM_LIMIT"}:
                details = dict(exc.details or {})
                status = int(details.get("upstream_status") or 0) if details else 0
                return _result(False, status, f"{kind} 连接测试失败：{exc.code}",
                               error_code=exc.code, hint="确认解析服务已启动且地址允许访问")
            raise
        except Exception as exc:
            return _result(False, 0, f"{kind} 连接失败：请检查地址、凭据与网络可达性",
                           error_code=type(exc).__name__, hint="确认解析服务已启动且地址允许访问")
        if not 200 <= status < 300:
            return _result(False, status, f"{kind} 服务返回异常状态 HTTP {status}",
                           error_code="SETTINGS_UPSTREAM_BAD_RESPONSE", hint="检查服务版本与健康检查路径")
        return _result(True, status, f"{kind} 连接测试通过")
