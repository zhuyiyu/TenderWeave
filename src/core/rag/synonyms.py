"""Configurable zero-LLM ICT synonym loader with bounded custom overrides."""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

MAX_GROUP_SIZE = 12
MAX_CUSTOM_ADDITIONS = 8


def _resolve_default_path() -> Path:
    file_path = Path(__file__).resolve()
    for depth in (2, 3):
        try:
            candidate = file_path.parents[depth] / "packs" / "bidding" / "ict_synonyms.json"
        except IndexError:
            continue
        if candidate.is_file():
            return candidate
    return file_path.parents[3] / "packs" / "bidding" / "ict_synonyms.json"


_DEFAULT_PATH = _resolve_default_path()
_FALLBACK: tuple[tuple[str, ...], ...] = (
    ("100g", "100gbps", "100ge", "百g"),
    ("100m", "100mbps", "百兆"),
    ("10g", "10gbps", "10ge", "万兆"),
    ("1g", "1000m", "1gbps", "千兆"),
    ("端口", "光口", "电口", "接口"),
    ("运维", "保修", "维保", "质保", "售后服务"),
    ("工期", "交货期", "交付周期"),
)


def _norm_alias(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or "")).casefold()


@lru_cache(maxsize=1)
def _default_groups() -> tuple[tuple[str, ...], ...]:
    try:
        raw = json.loads(_DEFAULT_PATH.read_text(encoding="utf-8"))
        groups = []
        for group in raw.get("groups") or ():
            cleaned = tuple(dict.fromkeys(_norm_alias(a) for a in group if _norm_alias(a)))
            if len(cleaned) >= 2:
                groups.append(cleaned[:MAX_GROUP_SIZE])
        return tuple(groups) or _FALLBACK
    except Exception:
        return _FALLBACK


def load_synonym_groups(custom_json: str | dict[str, Any] | None = None) -> tuple[tuple[str, ...], ...]:
    groups = list(_default_groups())
    if not custom_json:
        return tuple(groups)
    try:
        raw = custom_json if isinstance(custom_json, dict) else json.loads(str(custom_json))
    except (ValueError, TypeError):
        return tuple(groups)
    raw_groups = raw.get("groups") if isinstance(raw, dict) else raw
    if not isinstance(raw_groups, list):
        return tuple(groups)
    additions = 0
    for group in raw_groups:
        if not isinstance(group, (list, tuple)):
            continue
        items = list(dict.fromkeys(_norm_alias(a) for a in group if _norm_alias(a)))
        if len(items) < 2 or len(items) > MAX_GROUP_SIZE:
            continue
        additions += len(items)
        if additions > MAX_CUSTOM_ADDITIONS + sum(len(g) for g in _default_groups()):
            continue
        groups.append(tuple(items))
    return tuple(groups)


def query_synonym_expansions(
    query: str, raw_terms: list[str], *, custom_json: str | dict[str, Any] | None = None, max_additions: int = 8
) -> list[str]:
    text = _norm_alias(query)
    additions: list[str] = []
    existing = set(raw_terms)
    for group in load_synonym_groups(custom_json):
        if not any(alias and alias in text for alias in group):
            continue
        for alias in group:
            if alias and alias not in existing and alias not in additions:
                additions.append(alias)
            if len(additions) >= max_additions:
                return additions
    return additions
