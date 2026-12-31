"""Effective workspace values and server-owned provider defaults."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any

from core.plugins import DOCLING_ENABLED
from core.rag.types import (
    DEFAULT_CHUNK_OVERLAP_PERCENT,
    DEFAULT_CHUNK_TARGET_CHARS,
    DEFAULT_TOP_K,
    MAX_CHUNK_OVERLAP_PERCENT,
    MAX_CHUNK_TARGET_CHARS,
    MAX_TOP_K,
    MIN_CHUNK_OVERLAP_PERCENT,
    MIN_CHUNK_TARGET_CHARS,
    MIN_TOP_K,
)
from core.services.outbound_http import normalize_endpoint
from core.storage.settings import SettingsError, SettingsSnapshot


MIB = 1024 * 1024
BUILTIN = "builtin_gateway"
TIERS = ("general", "fast", "extract", "draft", "review")
RETRIEVAL_SLOTS = {"embedding": "models.embedding", "rerank": "models.rerank"}
SLOTS = (
    {slot: f"models.{slot}" for slot in TIERS}
    | {f"stage_{index}": f"models.stage.{index}" for index in range(1, 6)}
    | RETRIEVAL_SLOTS
)
# V1.1 fixed order: main, fast and six domain modules (R-13).
V11_SLOTS = (
    ("main", "models.main", "GAW_MODEL_MAIN"),
    ("fast", "models.fast", "GAW_MODEL_FAST"),
    ("tender_parse", "models.tender_parse", "GAW_MODEL_TENDER_PARSE"),
    ("vendor_verify", "models.vendor_verify", "GAW_MODEL_VENDOR_VERIFY"),
    ("deviation", "models.deviation", "GAW_MODEL_DEVIATION"),
    ("draft_rewrite", "models.draft_rewrite", "GAW_MODEL_DRAFT_REWRITE"),
    ("bid_review", "models.bid_review", "GAW_MODEL_BID_REVIEW"),
    ("copilot", "models.copilot", "GAW_MODEL_COPILOT"),
)
RETRIEVAL_BOUNDS: dict[str, tuple[int, int, int, str]] = {
    "retrieval.chunk_target_chars": (
        DEFAULT_CHUNK_TARGET_CHARS, MIN_CHUNK_TARGET_CHARS, MAX_CHUNK_TARGET_CHARS,
        "GAW_RETRIEVAL_CHUNK_TARGET_CHARS",
    ),
    "retrieval.chunk_overlap_percent": (
        DEFAULT_CHUNK_OVERLAP_PERCENT, MIN_CHUNK_OVERLAP_PERCENT, MAX_CHUNK_OVERLAP_PERCENT,
        "GAW_RETRIEVAL_CHUNK_OVERLAP_PERCENT",
    ),
    "retrieval.top_k": (
        DEFAULT_TOP_K, MIN_TOP_K, MAX_TOP_K,
        "GAW_RETRIEVAL_TOP_K",
    ),
}
DEFAULT_GATEWAY_BASE = "http://127.0.0.1:3425/v1"
# name, default base URL, allow an unauthenticated endpoint
PRESETS = {
    BUILTIN: ("本机默认网关", DEFAULT_GATEWAY_BASE, False),
    "openai": ("OpenAI 官方", "https://api.openai.com/v1", False),
    "deepseek_preset": ("DeepSeek", "https://api.deepseek.com/v1", False),
    "dashscope": ("通义千问（百炼）", "https://dashscope.aliyuncs.com/compatible-mode/v1", False),
    "zhipu": ("智谱（GLM）", "https://open.bigmodel.cn/api/paas/v4", False),
    "ollama": ("Ollama（本机推理）", "http://127.0.0.1:11434/v1", True),
    "vllm": ("vLLM（本地推理）", "http://127.0.0.1:8000/v1", True),
    "openai_compatible": ("自定义兼容服务", None, False),
}
PROVIDER_FIELDS = ("name", "base_url", "enabled", "allow_no_key", "catalog_policy")
EMPTY_CATALOG_POLICY = {"allow_prefixes": [], "prefix_rules": []}
# Deployment hard block.  It is checked before any user prefix policy so a
# permissive rule can never re-enable a forbidden model.
FORBIDDEN_MODEL_PREFIXES = ("deepseek-v4-pro", "glm-5.3")


def normalize_catalog_policy(value: Any) -> dict[str, Any]:
    if value is None:
        return {"allow_prefixes": [], "prefix_rules": []}
    if not isinstance(value, dict) or set(value) - {"allow_prefixes", "prefix_rules"}:
        raise invalid("catalog_policy")
    allow = value.get("allow_prefixes", [])
    rules = value.get("prefix_rules", [])
    if not isinstance(allow, list) or not isinstance(rules, list) or len(allow) > 32 or len(rules) > 32:
        raise invalid("catalog_policy.allow_prefixes")
    prefixes: list[str] = []
    for prefix in allow:
        if (not isinstance(prefix, str) or not 1 <= len(prefix) <= 128
                or any(not c.isprintable() or c.isspace() for c in prefix)):
            raise invalid("catalog_policy.allow_prefixes")
        if prefix in prefixes:
            raise invalid("catalog_policy.allow_prefixes")
        prefixes.append(prefix)
    normalized_rules = []
    seen: set[str] = set()
    for rule in rules:
        if not isinstance(rule, dict) or set(rule) != {"prefix", "action"}:
            raise invalid("catalog_policy.prefix_rules")
        prefix, action = rule.get("prefix"), rule.get("action")
        if (not isinstance(prefix, str) or not 1 <= len(prefix) <= 128
                or any(not c.isprintable() or c.isspace() for c in prefix)
                or action not in {"enable", "disable", "block"} or prefix in seen):
            raise invalid("catalog_policy.prefix_rules")
        seen.add(prefix)
        normalized_rules.append({"prefix": prefix, "action": action})
    return {"allow_prefixes": prefixes, "prefix_rules": normalized_rules}


def catalog_rule(model_id: str, policy: dict[str, Any] | None) -> str | None:
    rules = (policy or {}).get("prefix_rules", [])
    matches = [rule for rule in rules if model_id.startswith(rule["prefix"])]
    if not matches:
        return None
    longest = max(len(rule["prefix"]) for rule in matches)
    return next(rule["action"] for rule in matches if len(rule["prefix"]) == longest)


def catalog_state(model_id: str, policy: dict[str, Any] | None) -> str:
    if any(prefix.casefold() in model_id.casefold() for prefix in FORBIDDEN_MODEL_PREFIXES):
        return "blocked"
    allowed = (policy or {}).get("allow_prefixes", [])
    if allowed and not any(model_id.startswith(prefix) for prefix in allowed):
        return "blocked"
    action = catalog_rule(model_id, policy)
    if action == "block":
        return "blocked"
    if action == "disable":
        return "disabled"
    return "enabled"
DOCUMENT_KEYS = {"documents.upload_mb": "upload_bytes", "documents.large_upload_mb": "large_upload_bytes",
                 "documents.expanded_mb": "expanded_bytes"}


def invalid(field: str | None = None) -> SettingsError:
    return SettingsError("SETTINGS_INVALID_INPUT", details={"field": field} if field else None)


def env_text(key: str) -> str | None:
    return os.environ.get(key, "").strip() or None


def env_docling_enabled() -> bool | None:
    value = env_text("GAW_PLUGINS_DOCLING_ENABLED")
    return value.lower() in {"1", "true", "yes"} if value is not None else None


def env_int(key: str, default: int, minimum: int, maximum: int | None = None) -> int:
    try:
        value = max(minimum, int(os.environ.get(key, default)))
    except ValueError:
        return default
    return min(value, maximum) if maximum is not None else value


def safe_ua(value: str) -> bool:
    return len(value) <= 128 and "  " not in value and re.fullmatch(r"[A-Za-z0-9._/+:() -]*", value) is not None


def environment_model(key: str) -> dict | None:
    model_id = env_text(key)
    if model_id and len(model_id) <= 128 and all(c.isprintable() and not c.isspace() for c in model_id):
        return {"mode": "selected", "provider_id": BUILTIN, "model_id": model_id}
    return None


def env_gateway_base() -> str:
    return normalize_endpoint(env_text("GAW_MODEL_BASE_URL") or DEFAULT_GATEWAY_BASE)


def env_vision_base() -> str:
    endpoint = normalize_endpoint(env_text("GAW_OCR_VISION_URL") or f"{DEFAULT_GATEWAY_BASE}/chat/completions")
    if not endpoint.endswith("/chat/completions"):
        raise invalid("ocr.vision")
    return endpoint.removesuffix("/chat/completions")


def chosen(value: Any, source: str = "default") -> dict:
    return {"value": value, "source": source}


@dataclass(frozen=True)
class ResolvedValues:
    snapshot: SettingsSnapshot
    hard: dict[str, int]
    values: dict[str, dict]

    @classmethod
    def load(cls, snapshot: SettingsSnapshot, hard: dict[str, int]) -> ResolvedValues:
        mode = env_text("GAW_OCR_PROVIDER") or env_text("GAW_OCR_MODE")
        mode = (mode or "").lower()
        docling_url = env_text("GAW_OCR_DOCLING_URL")
        if docling_url:
            try:
                docling_url = normalize_endpoint(docling_url)
            except SettingsError:
                docling_url = None
        ua = env_text("GAW_MODEL_CLIENT_UA")
        defaults: dict[str, tuple[Any, Any, str | None]] = {
            **{f"models.{tier}": (None, environment_model(f"GAW_MODEL_{tier.upper()}"), None) for tier in TIERS},
            **{f"models.stage.{stage}": (None, environment_model(f"GAW_MODEL_STAGE_{stage}"), None)
               for stage in range(1, 6)},
            "models.main": (None, environment_model("GAW_MODEL_MAIN"), None),
            "models.tender_parse": (None, environment_model("GAW_MODEL_TENDER_PARSE"), None),
            "models.vendor_verify": (None, environment_model("GAW_MODEL_VENDOR_VERIFY"), None),
            "models.deviation": (None, environment_model("GAW_MODEL_DEVIATION"), None),
            "models.draft_rewrite": (None, environment_model("GAW_MODEL_DRAFT_REWRITE"), None),
            "models.bid_review": (None, environment_model("GAW_MODEL_BID_REVIEW"), None),
            "models.fresh_review_full": (
                {"mode": "selected", "provider_id": BUILTIN,
                 "model_id": "deepseek-v4.1-flash"},
                environment_model("GAW_MODEL_FRESH_REVIEW_FULL"), "GAW_MODEL_FRESH_REVIEW_FULL",
            ),
            "models.copilot": (None, environment_model("GAW_MODEL_COPILOT"), None),
            "models.vision": (None, environment_model("GAW_MODEL_VISION"), None),
            "models.embedding": (None, environment_model("GAW_MODEL_EMBEDDING"), None),
            "models.rerank": (None, environment_model("GAW_MODEL_RERANK"), None),
            "models.timeout_secs": (120, env_int("GAW_MODEL_TIMEOUT_SECS", 120, 1), "GAW_MODEL_TIMEOUT_SECS"),
            "models.max_retries": (2, env_int("GAW_MODEL_MAX_RETRIES", 2, 0, 3), "GAW_MODEL_MAX_RETRIES"),
            "models.client_ua": (None, ua if ua and safe_ua(ua) else None, None),
            "ocr.mode": ("vision_model", mode if mode in {"disabled", "docling_http", "vision_model"} else None, None),
            "ocr.docling.base_url": (None, docling_url, None),
            "ocr.docling.protocol": ("bridge_v1", None, None),
            DOCLING_ENABLED: (False, env_docling_enabled(), None),
            "ocr.vision": (
                {"mode": "selected", "provider_id": BUILTIN,
                 "model_id": "deepseek-v4.1-flash"},
                environment_model("GAW_OCR_VISION_MODEL"), None,
            ),
            "review.visual_strategy": ("sensitive_first", None, None),
            "ocr.allow_external_send": (False, (env_text("GAW_OCR_ALLOW_EXTERNAL_SEND") or "").lower()
                                        in {"1", "true", "yes"}, "GAW_OCR_ALLOW_EXTERNAL_SEND"),
            "ocr.dpi": (200, None, None),
            "ocr.max_pages": (min(600, hard["pdf_pages"]), None, None),
            "ocr.language": ("zh_en", None, None),
            "ocr.page_timeout_secs": (60, None, None),
            "workbench.theme": ("system", None, None),
            "workbench.show_onboarding": (True, None, None),
            "workbench.collapse_error_details": (True, None, None),
            "workbench.deviation_export_default": ("strict", None, None),
            "workbench.word_export_default": ("auto", None, None),
            "workbench.repeat_table_header": (True, None, None),
            "workbench.editor_default_view": ("editor", None, None),
            "retrieval.enabled": (True, None, None),
            "parsing.engine_policy": ("auto_hybrid", None, None),
            "parsing.vision.concurrency": (4, None, None),
            "plugins.mineru.enabled": (False, (env_text("GAW_PLUGINS_MINERU_ENABLED") or "").lower()
                                        in {"1", "true", "yes"} if env_text("GAW_PLUGINS_MINERU_ENABLED") is not None else None, None),
            "parsing.mineru.protocol": ("mineru_cloud_v4", None, None),
            "parsing.mineru.base_url": ("", None, None),
            "rag.rerank.enabled": (False, None, None),
            "rag.synonyms.custom_json": ("", None, None),
            "privacy.outbound_parse_tier": ("cloud_default", None, None),
        }
        values = {}
        for key, (default, env, env_key) in defaults.items():
            if key in snapshot.overrides:
                values[key] = chosen(snapshot.overrides[key], "web")
            elif env is not None and (env_key is None or env_text(env_key) is not None):
                values[key] = chosen(env, "env")
            else:
                values[key] = chosen(default)
        for key, limit_key in DOCUMENT_KEYS.items():
            limit = hard[limit_key] / MIB
            effective = min(snapshot.overrides.get(key, limit), limit)
            env_name = {"upload_bytes": "GAW_MAX_UPLOAD_BYTES",
                        "large_upload_bytes": "GAW_MAX_LARGE_UPLOAD_BYTES",
                        "expanded_bytes": "GAW_MAX_EXPANDED_BYTES"}.get(limit_key)
            source = "web" if key in snapshot.overrides else (
                "env" if env_name and env_text(env_name) is not None else "default"
            )
            values[key] = chosen(int(effective) if effective.is_integer() else effective, source) if isinstance(effective, float) else chosen(effective, source)
            if key in snapshot.overrides and effective != snapshot.overrides[key]:
                values[key]["clamped"] = True
        if values["ocr.max_pages"]["value"] > hard["pdf_pages"]:
            values["ocr.max_pages"].update(value=hard["pdf_pages"], clamped=True)
        try:
            from core.security.outbound_privacy import set_outbound_parse_tier as _set_privacy_tier
            _set_privacy_tier(values["privacy.outbound_parse_tier"]["value"])
        except Exception:
            pass
        for key, (default, low, high, env_key) in RETRIEVAL_BOUNDS.items():
            if key in snapshot.overrides:
                raw_val = snapshot.overrides[key]
                source = "web"
            elif (raw_env := env_text(env_key)) is not None:
                try:
                    raw_val = int(raw_env)
                    source = "env"
                except ValueError:
                    raw_val = default
                    source = "default"
            else:
                raw_val = default
                source = "default"
            clamped_val = max(low, min(int(raw_val), high))
            entry = chosen(clamped_val, source)
            if clamped_val != raw_val:
                entry["clamped"] = True
            values[key] = entry
        return cls(snapshot, hard, values)

    def value(self, key: str) -> Any:
        return self.values[key]["value"]

    def selection(self, *keys: str) -> tuple[dict | None, str]:
        for key in keys:
            if key in self.values:
                item = self.values[key]
            else:
                stage = key.rsplit(".", 1)[-1]
                value = environment_model(f"GAW_MODEL_STAGE_{stage}") if stage.isdigit() and 6 <= int(stage) <= 20 else None
                item = chosen(value, "env" if value else "default")
            value = item["value"]
            if value and value["mode"] != "follow":
                return value, item["source"]
        return None, "default"

    def document_limits(self) -> dict[str, int]:
        return {limit: int(self.value(key) * MIB) for key, limit in DOCUMENT_KEYS.items()}


def provider_key(provider_id: str, field: str) -> str:
    return f"provider.{provider_id}.{field}"


def provider_fields(snapshot: SettingsSnapshot, provider_id: str, *, preset: str | None = None) -> tuple[dict, dict]:
    if provider_id == BUILTIN:
        preset = BUILTIN
    elif preset is None:
        row = snapshot.providers.get(provider_id)
        if row is None:
            raise SettingsError("SETTINGS_PROVIDER_NOT_FOUND", 404)
        preset = row["preset"]
    if preset not in PRESETS:
        raise invalid("preset")
    name, base_url, allow_no_key = PRESETS[preset]
    defaults = {"name": name, "base_url": base_url, "enabled": True, "allow_no_key": allow_no_key,
                "catalog_policy": {"allow_prefixes": [], "prefix_rules": []}}
    sources = dict.fromkeys(PROVIDER_FIELDS, "default")
    fields = {"provider_id": provider_id, "preset": preset, "builtin": provider_id == BUILTIN, **defaults}
    if provider_id == BUILTIN and env_text("GAW_MODEL_BASE_URL"):
        sources["base_url"] = "env"
        try:
            fields["base_url"] = env_gateway_base()
        except SettingsError:
            fields["base_url"] = None
    for field in PROVIDER_FIELDS:
        key = provider_key(provider_id, field)
        if key in snapshot.overrides:
            fields[field] = snapshot.overrides[key]
            sources[field] = "web"
    return fields, sources
