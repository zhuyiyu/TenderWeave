"""Shared request adapter for business OCR and synthetic settings probes."""

from __future__ import annotations

import base64
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from core.contracts.ocr import OcrPageSliceMeta
from core.errors import InvalidModelConfigError
from core.model_router import client_headers
from core.plugins import DOCLING, PLUGIN_REGISTRY
from core.plugins.registry import OcrPlugin
from core.services.outbound_http import OCR_LIMIT, PROBE_LIMIT, OutboundPolicy, normalize_endpoint, request_json
from core.services.settings_values import env_docling_enabled, env_text
from core.storage.settings import SettingsError


OPENAI_PROTOCOL = "openai_compatible"
_VISION_ROUTE = "/chat/completions"
_DEFAULT_GATEWAY_BASE = "http://127.0.0.1:3425/v1"
_VISION_PROMPTS = {
    "zh_en": "逐行识别本页文字，只返回识别文本。",
    "zh": "逐行识别本页中文文字，只返回识别文本。",
    "en": "Transcribe the English text on this page line by line. Return only the transcription.",
}


def ocr_target(base_url: str, protocol: str) -> str:
    return f"{normalize_endpoint(base_url)}#{protocol}"


@dataclass(frozen=True, kw_only=True)
class OcrPlan:
    mode: str
    base_url: str = ""
    model_id: str = ""
    protocol: str = "bridge_v1"
    language: str = "zh_en"
    api_key: str = field(default="", repr=False)
    user_agent: str | None = None
    timeout_secs: int = 60
    dpi: int = 200
    max_pages: int = 600
    revision: int = 0
    authorized: bool = False
    reason_code: str | None = None
    provider_id: str | None = None

    @property
    def target(self) -> str:
        return ocr_target(self.base_url, self.protocol) if self.base_url else ""

    @property
    def signature(self) -> tuple[str, str, str, str, str | None]:
        return self.mode, self.base_url, self.model_id, self.protocol, self.provider_id


class OcrError(RuntimeError):
    def __init__(self, code: str, *, status: int = 409, details: dict | None = None):
        super().__init__(code)
        self.code = code
        self.status = status
        self.details = details


@dataclass(frozen=True)
class OcrResult:
    text: str
    meta: OcrPageSliceMeta
    config_revision: int = 0
    upstream_status: int = 200


def legacy_ocr_plan(
    *, mode: str | None = None, docling_url: str | None = None, allow_external_send: bool = False,
) -> OcrPlan:
    # Keep explicit Python callers compatible while requiring a flag for inherited modes.
    explicit_docling = mode is not None and mode.lower() == "docling_http"
    mode = (mode or env_text("GAW_OCR_PROVIDER") or env_text("GAW_OCR_MODE") or "disabled").lower()
    if mode == "docling_http":
        enabled = env_docling_enabled()
        if enabled is False or (enabled is None and not explicit_docling):
            mode = "disabled"
    user_agent = os.environ.get("GAW_MODEL_CLIENT_UA", "").strip() or None
    if mode == "disabled":
        return OcrPlan(mode=mode)
    if mode == "docling_http":
        base = docling_url or os.environ.get("GAW_OCR_DOCLING_URL", "")
        return OcrPlan(mode=mode, base_url=normalize_endpoint(base), user_agent=user_agent)
    if mode != "vision_model":
        raise SettingsError("OCR_PROVIDER_INVALID", 422)
    vision_url = normalize_endpoint(os.environ.get("GAW_OCR_VISION_URL", _DEFAULT_GATEWAY_BASE + _VISION_ROUTE))
    if not vision_url.endswith(_VISION_ROUTE):
        raise SettingsError("SETTINGS_INVALID_INPUT", 422)
    base = vision_url.removesuffix(_VISION_ROUTE)
    gateway_base = normalize_endpoint(os.environ.get("GAW_MODEL_BASE_URL", _DEFAULT_GATEWAY_BASE))
    key = os.environ.get("GAW_MODEL_API_KEY", "").strip() if base == gateway_base else ""
    authorized = allow_external_send or (
        os.environ.get("GAW_OCR_ALLOW_EXTERNAL_SEND", "").lower() in {"1", "true", "yes"}
    )
    return OcrPlan(mode="vision_model", base_url=base, api_key=key, user_agent=user_agent,
                   protocol=OPENAI_PROTOCOL, model_id=os.environ.get("GAW_OCR_VISION_MODEL", ""),
                   authorized=authorized)


def _require_enabled(plan: OcrPlan) -> None:
    if plan.mode == "disabled":
        raise SettingsError("OCR_DISABLED", 422)
    if plan.mode == "vision_model" and not plan.authorized:
        raise SettingsError("SETTINGS_OCR_CONSENT_REQUIRED", 422)


def _vision_payload(plan: OcrPlan, image: str) -> dict:
    if (plan.mode != "vision_model" or plan.protocol != OPENAI_PROTOCOL or not plan.model_id
            or plan.language not in _VISION_PROMPTS):
        raise SettingsError("SETTINGS_INVALID_INPUT", 422)
    return {
        "model": plan.model_id,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": _VISION_PROMPTS[plan.language]},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + image}},
        ]}],
        "temperature": 0,
    }


def _response_text(plan: OcrPlan, response: dict, status: int, plugin: OcrPlugin | None) -> str:
    details = {"upstream_status": status}
    if not 200 <= status < 300:
        if status in {401, 403}:
            code = "SETTINGS_UPSTREAM_AUTH_FAILED"
        elif status == 404:
            code = ("SETTINGS_OCR_PROTOCOL_MISMATCH" if plan.mode == "docling_http"
                    else "SETTINGS_MODEL_NOT_FOUND")
        else:
            code = "SETTINGS_UPSTREAM_BAD_RESPONSE"
        raise SettingsError(code, 502, details)
    if plugin is not None:
        text = plugin.response_text(response, status)
    else:
        choices = response.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise SettingsError("SETTINGS_UPSTREAM_BAD_RESPONSE", 502, details)
        message = choices[0].get("message")
        if not isinstance(message, dict):
            raise SettingsError("SETTINGS_UPSTREAM_BAD_RESPONSE", 502, details)
        text = message.get("content")
    if text is not None and not isinstance(text, str):
        raise SettingsError("SETTINGS_UPSTREAM_BAD_RESPONSE", 502, details)
    if text is None or not text.strip():
        raise SettingsError("SETTINGS_OCR_EMPTY", 502, details)
    if plan.api_key:
        text = text.replace(plan.api_key, "****")
    return text.strip()


class OcrVisionAdapter:
    """Send a page through the same guarded transport used for settings probes."""

    def __init__(
        self,
        *,
        mode: str | None = None,
        docling_url: str | None = None,
        allow_external_send: bool = False,
        plan: OcrPlan | None = None,
        policy: OutboundPolicy | None = None,
    ) -> None:
        self._plan = plan
        self._policy = policy
        self._legacy_options = {"mode": mode, "docling_url": docling_url,
                                "allow_external_send": allow_external_send}
        if plan is None:
            try:
                plan = self._resolve_plan()
                if plan.mode == "docling_http":
                    (policy or OutboundPolicy.from_env()).validate(plan.base_url, kind="docling")
                elif plan.mode == "vision_model" and not plan.authorized:
                    raise OcrError("OCR_NOT_AUTHORIZED")
            except SettingsError as exc:
                code = "OCR_ENDPOINT_NOT_ALLOWED" if exc.code == "SETTINGS_ENDPOINT_BLOCKED" else exc.code
                raise OcrError(code, status=exc.status) from None
        self.mode = plan.mode
        self.docling_url = plan.base_url if plan.mode == "docling_http" else ""
        self.allow_external_send = plan.authorized

    def _resolve_plan(self) -> OcrPlan:
        return self._plan if self._plan is not None else legacy_ocr_plan(**self._legacy_options)

    @property
    def enabled(self) -> bool:
        return self.mode != "disabled"

    def extract_page(
        self,
        image_bytes: bytes,
        *,
        doc_id: str,
        physical_page_no: int,
        context: dict[str, Any] | None = None,
        deadline: float | None = None,
        session_id: str | None = None,
        before_send: Callable[[], OcrPlan] | None = None,
        probe: bool = False,
    ) -> OcrResult:
        try:
            return self._request_page(image_bytes, doc_id, physical_page_no, deadline,
                                      session_id, before_send, probe)
        except SettingsError as exc:
            if probe:
                raise
            raise OcrError(exc.code, status=exc.status, details=exc.details) from None

    def _request_page(
        self, image_bytes: bytes, doc_id: str, page_no: int, deadline: float | None,
        session_id: str | None, before_send: Callable[[], OcrPlan] | None, probe: bool,
    ) -> OcrResult:
        started = time.monotonic()
        plan = self._resolve_plan()
        _require_enabled(plan)
        if plan.mode == "vision_model":
            from core.security.outbound_privacy import assert_outbound_allowed, get_parse_classification

            assert_outbound_allowed(
                operation="vision_model",
                classification=get_parse_classification(),
                public_endpoint=True,
            )
        if not image_bytes:
            raise SettingsError("IMAGE_CORRUPT", 422)
        cutoff = started + min(plan.timeout_secs, 10 if probe else 300)
        cutoff = min(cutoff, deadline) if deadline is not None else cutoff
        if session_id is None:
            session_id = (f"gaw-probe:ocr:{plan.mode}:{uuid4().hex[:16]}" if probe
                          else f"gaw-ocr:{doc_id}:p{page_no}")
        try:
            headers = client_headers(session_id, user_agent=plan.user_agent or "")
        except InvalidModelConfigError:
            raise SettingsError("SETTINGS_INVALID_INPUT", 422) from None
        headers["Accept"] = "application/json"

        accepted_revision = plan.revision

        def check_before_send() -> None:
            nonlocal accepted_revision
            latest = before_send() if before_send is not None else self._resolve_plan()
            _require_enabled(latest)
            if (latest.signature != plan.signature or latest.api_key != plan.api_key
                    or latest.user_agent != plan.user_agent or latest.authorized != plan.authorized
                    or latest.language != plan.language or latest.timeout_secs != plan.timeout_secs):
                raise SettingsError("SETTINGS_REVISION_CONFLICT", 409, {"current_revision": latest.revision})
            accepted_revision = latest.revision

        plugin = None
        if plan.mode == "docling_http":
            # Runtime callers supply the latest settings, purpose authorization and lease check.
            check_before_send()
            plugin = PLUGIN_REGISTRY.create(DOCLING.id, protocol=plan.protocol, enabled=True, authorized=True)
        image = base64.b64encode(image_bytes).decode("ascii")
        if plugin is not None:
            route, payload = plugin.route, plugin.payload(image, doc_id, page_no, plan.language)
            headers.update(plugin.credential_headers(plan.api_key))
        else:
            route, payload = _VISION_ROUTE, _vision_payload(plan, image)
            if plan.api_key:
                headers["Authorization"] = f"Bearer {plan.api_key}"

        status, response = request_json(
            self._policy or OutboundPolicy.from_env(), plan.base_url, route,
            kind="docling" if plugin is not None else "model", method="POST",
            payload=payload, headers=headers, deadline=cutoff, limit=PROBE_LIMIT if probe else OCR_LIMIT,
            before_send=check_before_send,
        )
        text = _response_text(plan, response, status, plugin)
        provider = "vision_model" if plan.mode == "vision_model" else "docling_http"
        return OcrResult(text=text, config_revision=accepted_revision, upstream_status=status,
                         meta=self.meta_for(doc_id=doc_id, physical_page_no=page_no, provider=provider))

    @staticmethod
    def meta_for(
        *,
        doc_id: str,
        physical_page_no: int,
        provider: str,
        text_available: bool = True,
        reviewed_by: str | None = None,
    ) -> OcrPageSliceMeta:
        if provider == "disabled":
            return OcrPageSliceMeta(
                doc_id=doc_id,
                physical_page_no=physical_page_no,
                extraction_method="native_text",
                ocr_provider="disabled",
                ocr_unverified=False,
                review_state="pending",
                needs_human_confirmation=False,
            )
        if not text_available:
            return OcrPageSliceMeta(
                doc_id=doc_id,
                physical_page_no=physical_page_no,
                extraction_method="ocr_vision",
                ocr_provider=provider,  # type: ignore[arg-type]
                ocr_unverified=True,
                review_state="pending",
                needs_human_confirmation=True,
            )
        return OcrPageSliceMeta(
            doc_id=doc_id,
            physical_page_no=physical_page_no,
            extraction_method="ocr_vision",
            ocr_provider=provider,  # type: ignore[arg-type]
            ocr_unverified=True,
            review_state="human_confirmed_ocr" if reviewed_by else "pending",
            needs_human_confirmation=reviewed_by is None,
            reviewed_by=reviewed_by,
        )
