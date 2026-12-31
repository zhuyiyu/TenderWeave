"""Resolve an optional Pack runtime/model for §11.1 synchronous entry points."""

from __future__ import annotations

from contextlib import nullcontext
from typing import Any

from core.errors import InvalidModelConfigError
from core.model_router import (
    ModelRouterConfig,
    ModelSettingsSource,
    model_for_stage,
    model_session_context,
    read_model_config,
)


def resolve_runtime_model(
    *,
    model: Any | None,
    model_router: ModelRouterConfig | ModelSettingsSource | None,
    stage_num: int,
    tier: str,
    session_id: str | None = None,
) -> Any | None:
    if model is not None:
        return model
    settings = None
    legacy = None
    if isinstance(model_router, ModelRouterConfig):
        legacy = model_router
    elif model_router is not None:
        if not callable(getattr(model_router, "model_config", None)):
            raise InvalidModelConfigError("模型配置解析器无效")
        settings = model_router
    try:
        cfg = read_model_config(settings, legacy, mode="workflow", stage_num=stage_num, tier=tier)
        with model_session_context(session_id) if session_id else nullcontext():
            return model_for_stage(cfg, mode="workflow", stage_num=stage_num, tier=tier)
    except InvalidModelConfigError as exc:
        if exc.code == "MODEL_NOT_CONFIGURED" and exc.details.get("reason") in {None, "unconfigured", "missing"}:
            return None
        raise
