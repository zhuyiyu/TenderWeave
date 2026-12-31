"""Bounded, non-persistent diagnostics for configured or draft targets."""

from __future__ import annotations

import io
import logging
import time
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import UTC, datetime
from threading import Lock, Thread
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from core.model_router import client_headers
from core.services.ocr_adapter import OcrPlan, OcrVisionAdapter, ocr_target
from core.services.outbound_http import normalize_endpoint, request_json
from core.services.settings_values import (
    BUILTIN, PRESETS, PROVIDER_FIELDS, catalog_state, invalid, provider_fields,
)
from core.storage.settings import SettingsError, SettingsSnapshot

if TYPE_CHECKING:
    from core.models import ActorContext
    from core.services.settings import SettingsService


_log = logging.getLogger(__name__)
_TTL = 300
_LIMITS_TTL = 3600
_LIMITS_FAILED_COOLDOWN = 60.0
_LIMITS_REFRESH_SECONDS = 2.0
_CAPABILITIES = ("chat", "reasoning", "vision", "long_context")
_CONTEXT_WINDOW_KEYS = ("context_window", "context_length", "max_context_tokens", "input_token_limit")
_MAX_OUTPUT_KEYS = ("max_output_tokens", "max_completion_tokens", "output_token_limit")
_NESTED_LIMIT_HOLDERS = ("top_provider", "limits", "meta", "metadata", "model_info", "provider")
PROBE_SECONDS = 10
probe_deadline: ContextVar[float | None] = ContextVar("settings_probe_deadline", default=None)
_admission_lock = Lock()
_admissions: deque[tuple[float, str]] = deque()
_active_probes = 0


@contextmanager
def _probe_slot(account: str):
    global _active_probes
    with _admission_lock:
        now = time.monotonic()
        while _admissions and _admissions[0][0] <= now - 60:
            _admissions.popleft()
        if (_active_probes >= 4 or len(_admissions) >= 60
                or sum(subject == account for _, subject in _admissions) >= 20):
            raise SettingsError("SETTINGS_PROBE_LIMIT", 429)
        _admissions.append((now, account))
        _active_probes += 1
    try:
        yield
    finally:
        with _admission_lock:
            _active_probes -= 1


def _fixture_png() -> bytes:
    from PIL import Image, ImageDraw, ImageFont

    stream = io.BytesIO()
    with Image.new("RGB", (460, 150), "white") as image:
        draw = ImageDraw.Draw(image)
        draw.text((24, 28), "OCR TEST 123", fill="black", font=ImageFont.load_default(size=44))
        image.save(stream, "PNG")
    return stream.getvalue()


def _public_text(text: str) -> str:
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())[:200]


def _positive_int(value: object) -> int | None:
    """Accept only genuine positive integers from a provider catalog payload."""
    if type(value) is int:
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed > 0 else None
    return None


def _model_limits(row: dict) -> dict[str, int]:
    """Read real context/output limits from a ``/v1/models`` row.

    Providers disagree on field names, so the documented aliases are all
    accepted at top level and in the common nested metadata holders.
    """
    holders = [row]
    for key in _NESTED_LIMIT_HOLDERS:
        nested = row.get(key)
        if isinstance(nested, dict):
            holders.append(nested)
    limits: dict[str, int] = {}
    for holder in holders:
        for key in _CONTEXT_WINDOW_KEYS:
            value = _positive_int(holder.get(key))
            if value is not None:
                limits.setdefault("context_window", value)
        for key in _MAX_OUTPUT_KEYS:
            value = _positive_int(holder.get(key))
            if value is not None:
                limits.setdefault("max_output_tokens", value)
    return limits


def _limits_metadata(models: list[dict]) -> dict[str, dict[str, int]]:
    result: dict[str, dict[str, int]] = {}
    for item in models:
        if not isinstance(item, dict):
            continue
        model_id = item.get("model_id")
        if not isinstance(model_id, str) or not model_id:
            continue
        limits: dict[str, int] = {}
        for name in ("context_window", "max_output_tokens"):
            value = item.get(name)
            if type(value) is int and value > 0:
                limits[name] = value
        if limits:
            result[model_id] = limits
    return result


def _catalog(data: dict, key: str, status: int,
             saved: dict[str, list[str]] | None = None,
             policy: dict | None = None) -> tuple[list[dict], bool]:
    rows = data.get("data")
    if not isinstance(rows, list):
        raise SettingsError("SETTINGS_UPSTREAM_BAD_RESPONSE", 502, {"upstream_status": status})
    models = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        model_id = row.get("id")
        if not isinstance(model_id, str) or not 1 <= len(model_id) <= 128 or model_id in seen:
            continue
        if (key and key in model_id) or any(not c.isprintable() or c.isspace() for c in model_id):
            continue
        state = catalog_state(model_id, policy)
        if state == "blocked":
            continue
        if len(models) == 512:
            return models, True
        seen.add(model_id)
        metadata = row.get("capabilities")
        capabilities = [name for name in _CAPABILITIES if name in metadata] if isinstance(metadata, list) else []
        stored = saved.get(model_id) if saved is not None else None
        limits = _model_limits(row)
        models.append({"model_id": model_id, "suggested_capabilities": capabilities,
                       "capabilities": list(stored) if stored is not None else list(capabilities),
                       "catalog_state": state,
                       "context_window": limits.get("context_window"),
                       "max_output_tokens": limits.get("max_output_tokens")})
    return models, False


class SettingsProbes:
    def __init__(self, service: SettingsService) -> None:
        self.service = service
        self._guard = Lock()
        self._recent: dict[tuple[str, str, str, int], tuple[float, dict]] = {}
        self._catalogs: dict[tuple[str, str, int], tuple[float, dict]] = {}
        self._limits: dict[tuple[str, str], tuple[float, dict[str, dict[str, int]]]] = {}
        self._limits_inflight: set[tuple[str, str]] = set()
        self._limits_failed_at: dict[tuple[str, str], float] = {}

    def clear(self) -> None:
        with self._guard:
            self._recent.clear()
            self._limits.clear()
            self._limits_failed_at.clear()

    def remember_limits(self, provider_id: str, target: str,
                        metadata: dict[str, dict[str, int]]) -> None:
        clean: dict[str, dict[str, int]] = {}
        for model_id, limits in (metadata or {}).items():
            if not isinstance(model_id, str) or not model_id or not isinstance(limits, dict):
                continue
            item: dict[str, int] = {}
            for name in ("context_window", "max_output_tokens"):
                value = limits.get(name)
                if type(value) is int and value > 0:
                    item[name] = value
            if item:
                clean[model_id] = item
        now = time.monotonic()
        with self._guard:
            self._limits = {key: value for key, value in self._limits.items()
                            if now - value[0] < _LIMITS_TTL}
            self._limits[(provider_id, target)] = (now, clean)
            self._limits_failed_at.pop((provider_id, target), None)

    def invalidate_provider(self, provider_id: str) -> None:
        with self._guard:
            self._limits = {key: value for key, value in self._limits.items()
                            if key[0] != provider_id}
            self._catalogs = {key: value for key, value in self._catalogs.items()
                              if key[0] != provider_id}
            self._recent = {key: value for key, value in self._recent.items()
                            if key[1] != provider_id}
            self._limits_failed_at = {key: value for key, value in self._limits_failed_at.items()
                                      if key[0] != provider_id}

    def last(self, kind: str, owner: str, target: str, revision: int) -> dict | None:
        with self._guard:
            stored = self._recent.get((kind, owner, target, revision))
            return dict(stored[1]) if stored and time.monotonic() - stored[0] < _TTL else None

    def remember_catalog(self, provider_id: str, target: str, revision: int,
                         model_ids: list[str], truncated: bool,
                         metadata: dict[str, dict[str, int]] | None = None) -> None:
        now = time.monotonic()
        with self._guard:
            self._catalogs = {key: value for key, value in self._catalogs.items()
                              if now - value[0] < _TTL}
            self._catalogs[(provider_id, target, revision)] = (now, {
                "model_ids": frozenset(model_ids), "truncated": truncated,
                "metadata": dict(metadata or {}),
                "verified_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            })
        if metadata:
            self.remember_limits(provider_id, target, metadata)

    def catalog(self, provider_id: str, target: str, revision: int) -> dict | None:
        with self._guard:
            stored = self._catalogs.get((provider_id, target, revision))
            return dict(stored[1]) if stored and time.monotonic() - stored[0] < _TTL else None

    def model_metadata(self, provider_id: str, target: str, revision: int | None,
                       model_id: str) -> dict[str, int]:
        """Return cached real ``context_window`` / ``max_output_tokens`` values."""
        now = time.monotonic()
        with self._guard:
            stored = self._catalogs.get((provider_id, target, revision))
            if stored and now - stored[0] < _TTL:
                metadata = stored[1].get("metadata") or {}
                item = metadata.get(model_id)
                if isinstance(item, dict) and item:
                    return dict(item)
            limits = self._limits.get((provider_id, target))
            if limits and now - limits[0] < _LIMITS_TTL:
                item = limits[1].get(model_id)
                if isinstance(item, dict):
                    return dict(item)
        return {}

    def _has_valid_limits(self, provider_id: str, target: str) -> bool:
        now = time.monotonic()
        with self._guard:
            stored = self._limits.get((provider_id, target))
            return bool(stored and now - stored[0] < _LIMITS_TTL)

    def _persist_limits(self, provider_id: str, target: str,
                        metadata: dict[str, dict[str, int]]) -> None:
        self.remember_limits(provider_id, target, metadata)
        try:
            self.service.repository.upsert_model_limits(provider_id, metadata)
        except Exception:
            _log.warning("settings_limits_persist_failed", extra={"provider_id": provider_id})

    def schedule_limits_refresh(self, provider_id: str, target: str) -> bool:
        """Best-effort daemon refresh with single-flight, cooldown and 2s cap."""
        if not provider_id or not target:
            return False
        key = (provider_id, target)
        now = time.monotonic()
        with self._guard:
            if key in self._limits_inflight:
                return False
            failed = self._limits_failed_at.get(key)
            if failed is not None and now - failed < _LIMITS_FAILED_COOLDOWN:
                return False
            stored = self._limits.get(key)
            if stored is not None and now - stored[0] < _LIMITS_TTL:
                return False
            self._limits_inflight.add(key)
        base_url = target.split("#", 1)[0] if "#" in target else target
        try:
            thread = Thread(target=self._refresh_limits_worker,
                            args=(provider_id, target, base_url),
                            name=f"gaw-limits-{provider_id[:8]}", daemon=True)
            thread.start()
        except Exception:
            with self._guard:
                self._limits_inflight.discard(key)
                self._limits_failed_at[key] = time.monotonic()
            return False
        return True

    def _refresh_limits_worker(self, provider_id: str, target: str, base_url: str) -> None:
        key = (provider_id, target)
        deadline = time.monotonic() + _LIMITS_REFRESH_SECONDS
        try:
            policy = self.service.policy
            policy.validate(base_url, deadline=deadline)
            snapshot = self.service._read(mode="probe", allow_uninitialized=True)
            fields, _ = provider_fields(snapshot, provider_id)
            if not fields.get("base_url") or ocr_target(fields["base_url"], "openai_compatible") != target:
                raise SettingsError("SETTINGS_UPSTREAM_UNREACHABLE", 502)
            credential = self.service._key(snapshot, ("provider", provider_id, "api_key"), target)
            if not credential and not fields.get("allow_no_key"):
                raise SettingsError("SETTINGS_CREDENTIAL_UNAVAILABLE", 503)
            user_agent = self.service._resolved(snapshot).value("models.client_ua") or ""
            headers = client_headers(f"gaw-limits-refresh:{provider_id[:8]}", user_agent=user_agent)
            if credential:
                headers["Authorization"] = f"Bearer {credential}"
            status, data = request_json(
                policy, base_url, "/models", headers=headers, deadline=deadline, method="GET")
            if not 200 <= status < 300:
                raise SettingsError("SETTINGS_UPSTREAM_BAD_RESPONSE", 502, {"upstream_status": status})
            saved = {
                model_id: row.get("capabilities", [])
                for (owner, model_id), row in snapshot.models.items() if owner == provider_id
            }
            models, _truncated = _catalog(data, credential, status, saved, fields.get("catalog_policy"))
            metadata = _limits_metadata(models)
            self._persist_limits(provider_id, target, metadata)
        except Exception as exc:
            with self._guard:
                self._limits_failed_at[key] = time.monotonic()
            _log.info("settings_limits_refresh_failed",
                      extra={"provider_id": provider_id, "error_type": type(exc).__name__})
        finally:
            with self._guard:
                self._limits_inflight.discard(key)

    def _remember(self, kind: str, owner: str, target: str, revision: int, summary: dict) -> None:
        now = time.monotonic()
        with self._guard:
            self._recent = {key: value for key, value in self._recent.items() if now - value[0] < _TTL}
            self._recent[kind, owner, target, revision] = (now, summary)

    @staticmethod
    def _provider(snapshot: SettingsSnapshot, body: dict) -> tuple[str | None, dict, dict]:
        provider_id = body.get("provider_id")
        draft = body.get("draft", {})
        if provider_id is not None:
            fields, _ = provider_fields(snapshot, provider_id)
            if "preset" in draft and draft["preset"] != fields["preset"]:
                raise invalid("preset")
        else:
            if not draft:
                raise invalid("provider_id")
            preset = draft.get("preset", "openai_compatible")
            if preset not in PRESETS:
                raise invalid("preset")
            if preset == BUILTIN:
                fields, _ = provider_fields(snapshot, BUILTIN)
            else:
                fields, _ = provider_fields(snapshot, "draft", preset=preset)
        fields.update({key: draft[key] for key in PROVIDER_FIELDS if key in draft})
        if not fields["base_url"] or not fields["enabled"]:
            raise invalid("base_url" if not fields["base_url"] else "enabled")
        fields["base_url"] = normalize_endpoint(fields["base_url"])
        return provider_id, fields, draft

    def _model_request(self, snapshot: SettingsSnapshot, kind: str, body: dict, probe_id: str,
                       deadline: float, observed: dict) -> dict:
        provider_id, fields, draft = self._provider(snapshot, body)
        base_url = fields["base_url"]
        target = ocr_target(base_url, "openai_compatible")
        observed.update(owner=provider_id, target=target, provider_id=provider_id)
        key = self.service._key(snapshot, ("provider", provider_id or "draft", "api_key"), target, draft)
        if not key and not fields["allow_no_key"]:
            raise SettingsError("SETTINGS_CREDENTIAL_UNAVAILABLE", 503)
        user_agent = self.service._resolved(snapshot).value("models.client_ua") or ""
        headers = client_headers(f"gaw-probe:{kind}:{provider_id or 'draft'}:{probe_id}", user_agent=user_agent)
        if key:
            headers["Authorization"] = f"Bearer {key}"
        requested_model = body.get("model_id")
        legacy_model = body.get("test_model_id")
        if requested_model and legacy_model and requested_model != legacy_model:
            raise invalid("model_id")
        model_id = requested_model or legacy_model
        if model_id and key and key in model_id:
            raise invalid("test_model_id")
        if model_id and catalog_state(model_id, fields.get("catalog_policy")) == "blocked":
            raise invalid("model_id")
        payload = ({"model": model_id, "temperature": 0, "max_tokens": 256,
                    "messages": [{"role": "system", "content": "直接输出 PONG，不要解释，不要展开思考过程。"},
                                 {"role": "user", "content": "PING"}]} if model_id else None)
        def _still_current() -> None:
            self.service._read(mode="probe", revision=snapshot.revision)

        status, data = request_json(self.service.policy, base_url, "/chat/completions" if model_id else "/models",
                                    headers=headers, deadline=deadline, method="POST" if model_id else "GET",
                                    payload=payload, before_send=_still_current)
        observed["status"] = status
        if not 200 <= status < 300:
            if status in {401, 403}:
                code = "SETTINGS_UPSTREAM_AUTH_FAILED"
            elif model_id and status == 404:
                code = "SETTINGS_MODEL_NOT_FOUND"
            elif not model_id and status in {404, 405}:
                code = "SETTINGS_MODELS_UNSUPPORTED"
            else:
                code = "SETTINGS_UPSTREAM_BAD_RESPONSE"
            raise SettingsError(code, 502, {"upstream_status": status})
        if model_id:
            choices = data.get("choices")
            if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                raise SettingsError("SETTINGS_UPSTREAM_BAD_RESPONSE", 502, {"upstream_status": status})
            message = choices[0].get("message") if isinstance(choices[0], dict) else None
            reply = message.get("content") if isinstance(message, dict) else ""
            if not isinstance(reply, str) or not reply.strip():
                raise SettingsError("SETTINGS_UPSTREAM_BAD_RESPONSE", 502, {"upstream_status": status})
            raw_usage = data.get("usage")
            usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
            return {"kind": kind, "upstream_status": status, "tested_model_id": model_id,
                    "ok": True, "status_code": status,
                    "latency_ms": round((time.monotonic() - observed.get("started", time.monotonic())) * 1000),
                    "model_id": model_id, "reply_preview": _public_text(reply)[:120],
                    "input_tokens": usage.get("prompt_tokens") if isinstance(usage.get("prompt_tokens"), int) else None,
                    "output_tokens": usage.get("completion_tokens") if isinstance(usage.get("completion_tokens"), int) else None,
                    "error_code": None, "message": "模型连通测试通过", "hint": None}
        saved = {
            model_id: row.get("capabilities", [])
            for (owner, model_id), row in snapshot.models.items()
            if owner == (provider_id or "")
        }
        models, truncated = _catalog(data, key, status, saved, fields.get("catalog_policy"))
        metadata = _limits_metadata(models)
        observed["limits_metadata"] = metadata
        if kind == "models":
            if provider_id:
                self.remember_catalog(provider_id, target, snapshot.revision,
                                      [str(item["model_id"]) for item in models], truncated, metadata)
            return {"models": models, "truncated": truncated}
        return {"kind": kind, "upstream_status": status, "model_count": len(models)}

    def _best_effort_provider_limits(self, snapshot: SettingsSnapshot, body: dict,
                                     provider_id: str, target: str, deadline: float) -> dict[str, dict[str, int]] | None:
        if time.monotonic() >= deadline:
            return None
        try:
            _provider_id, fields, _draft = self._provider(snapshot, body)
            base_url = fields["base_url"]
            key = self.service._key(snapshot, ("provider", provider_id, "api_key"), target)
            user_agent = self.service._resolved(snapshot).value("models.client_ua") or ""
            headers = client_headers(f"gaw-probe:limits:{provider_id[:8]}", user_agent=user_agent)
            if key:
                headers["Authorization"] = f"Bearer {key}"
            status, data = request_json(
                self.service.policy, base_url, "/models", headers=headers, deadline=deadline, method="GET")
            if not 200 <= status < 300:
                return None
            saved = {
                model_id: row.get("capabilities", [])
                for (owner, model_id), row in snapshot.models.items() if owner == provider_id
            }
            models, _truncated = _catalog(data, key, status, saved, fields.get("catalog_policy"))
            return _limits_metadata(models)
        except Exception:
            return None

    def _ocr_plan(self, snapshot: SettingsSnapshot, body: dict) -> OcrPlan:
        if "draft" in body:
            snapshot = deepcopy(snapshot)
            self.service._update_values(snapshot, {"overrides": body["draft"]})
        plan, _ = self.service._ocr(self.service._resolved(snapshot), confirmation=body.get("vision_confirmation"),
                                    credential=body.get("docling_credential"))
        if plan.mode == "disabled":
            raise SettingsError("OCR_DISABLED", 422)
        return plan

    def _ocr_request(self, actor: ActorContext, snapshot: SettingsSnapshot, body: dict,
                     probe_id: str, deadline: float, observed: dict) -> dict:
        plan = self._ocr_plan(snapshot, body)
        observed.update(owner=plan.mode, target=plan.target)
        policy = self.service.policy
        adapter = OcrVisionAdapter(plan=plan, policy=policy)

        def latest_plan() -> OcrPlan:
            self.service.require_write(actor)
            current = self.service._read(mode="probe", revision=snapshot.revision, allow_uninitialized=True)
            return self._ocr_plan(current, body)

        result = adapter.extract_page(_fixture_png(), doc_id="DOC-SETTINGS-OCR-TEST", physical_page_no=1,
                                      deadline=deadline, session_id=f"gaw-probe:ocr:{plan.mode}:{probe_id}",
                                      before_send=latest_plan, probe=True)
        observed["status"] = result.upstream_status
        return {"kind": "ocr", "upstream_status": result.upstream_status,
                "text_preview": _public_text(result.text), "needs_human_confirmation": True}

    def run(self, actor: ActorContext, revision: int, kind: str, body: dict) -> dict:
        if kind not in {"provider", "models", "ocr"}:
            raise invalid()
        started = time.monotonic()
        probe_id = uuid4().hex[:16]
        draft = any(name in body for name in ("draft", "docling_credential", "vision_confirmation"))
        observed: dict = {"started": started}
        result: dict[str, Any] = {}
        error_code = None
        deadline = min(started + PROBE_SECONDS, probe_deadline.get() or float("inf"))
        with _probe_slot(actor.operator):
            try:
                if time.monotonic() >= deadline:
                    raise SettingsError("SETTINGS_PROBE_TIMEOUT", 504)
                snapshot = self.service._read(mode="probe", revision=revision, allow_uninitialized=kind == "ocr")
                if kind == "ocr":
                    result = self._ocr_request(actor, snapshot, body, probe_id, deadline, observed)
                else:
                    result = self._model_request(snapshot, kind, body, probe_id, deadline, observed)
                if time.monotonic() >= deadline:
                    raise SettingsError("SETTINGS_PROBE_TIMEOUT", 504)
                if kind in {"models", "provider"} and not draft:
                    provider_id = observed.get("provider_id")
                    target = observed.get("target")
                    if provider_id and target:
                        metadata = observed.get("limits_metadata")
                        if kind == "provider" and metadata is None and not self._has_valid_limits(provider_id, target):
                            metadata = self._best_effort_provider_limits(
                                snapshot, body, provider_id, target, deadline)
                        if metadata is not None:
                            self._persist_limits(provider_id, target, metadata)
            except SettingsError as exc:
                error_code = exc.code
                details = dict(exc.details or {})
                observed["status"] = details.get("upstream_status")
                raise SettingsError(exc.code, exc.status, {**details, "probe_id": probe_id,
                                     "elapsed_ms": round((time.monotonic() - started) * 1000)}) from None
            except Exception:
                error_code = "SETTINGS_STORE_UNAVAILABLE"
                raise SettingsError(error_code, 503) from None
            finally:
                elapsed_ms = round((time.monotonic() - started) * 1000)
                summary = {"probe_id": probe_id, "occurred_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                           "outcome": "error" if error_code else "success", "error_code": error_code,
                           "elapsed_ms": elapsed_ms}
                owner, target = observed.get("owner"), observed.get("target")
                if not draft and owner and target:
                    self._remember("ocr" if kind == "ocr" else "provider", owner, target, revision, summary)
                if kind != "ocr" and observed.get("status") is not None:
                    try:
                        outcome: dict[str, Any] = dict(result) if error_code is None else {}
                        self.service.repository.record_probe({
                            "log_id": uuid4().hex,
                            "project_id": None, "lot_id": None, "slot": "main",
                            "provider_id": owner, "model_id": body.get("model_id") or body.get("test_model_id"),
                            "status": "ok" if error_code is None else "error",
                            "error_code": error_code,
                            "input_tokens": outcome.get("input_tokens"),
                            "output_tokens": outcome.get("output_tokens"),
                            "latency_ms": outcome.get("latency_ms") or elapsed_ms,
                            "created_at": summary["occurred_at"],
                        })
                    except Exception:
                        _log.warning("settings_probe_audit_failed", extra={"probe_id": probe_id})
                _log.info("settings_probe_completed", extra={"probe_id": probe_id, "kind": kind,
                          "provider_id": owner if kind != "ocr" else None, "draft": draft,
                          "outcome": summary["outcome"], "error_code": error_code, "elapsed_ms": elapsed_ms,
                          "upstream_status": observed.get("status")})
        return {"probe_id": probe_id, "elapsed_ms": elapsed_ms, **result}
