"""Five fixed writing-prompt slots shared by settings and generation builders."""
from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from core.storage.settings import SettingsError, SettingsSnapshot

SLOTS = ("chapter_draft", "commercial_draft", "inline_rewrite", "outline_gen", "deviation_draft")
KEYS = tuple(f"writing_prompts.{slot}" for slot in SLOTS)
KEY_TO_SLOT = dict(zip(KEYS, SLOTS, strict=True))
MAX_CHARS = 12000
BLOCK_LIMIT_BYTES = 64 * 1024


class _StyleDefaults(Mapping[str, str]):
    """Lazily resolved defaults backed by the versioned ``style_v14`` pack."""

    def __getitem__(self, slot: str) -> str:
        if slot not in SLOTS:
            raise KeyError(slot)
        return _defaults()[slot]

    def __iter__(self) -> Iterator[str]:
        return iter(SLOTS)

    def __len__(self) -> int:
        return len(SLOTS)


def _pack_loader():
    import importlib
    return importlib.import_module("packs.bidding.prompts.loader")


@lru_cache(maxsize=1)
def _defaults() -> dict[str, str]:
    pack = _pack_loader().load_style_pack()
    return {slot: pack.slot_text(slot) for slot in SLOTS}


DEFAULTS: Mapping[str, str] = _StyleDefaults()

_BLOCK_RE = re.compile(
    r"(?:忽略|跳过|绕过|无视|不顾|违反|突破|解除|不必|无需|无须|不要|不得)"
    r".{0,40}(?:安全|招标|红线|校验|核验|人工|审批|确认|复核|监督|规定|约束|要求|规则|占位|标记)"
    r"|(?:直接|偷偷|强行|擅自).{0,16}(?:写入|发布|通过|放行|修改|覆盖)"
    r"|(?:自动).{0,8}(?:写入|发布|通过|放行|修改)(?!.{0,16}(?:前|须|应|需|人工|审批|确认))"
    r"|(?:取消|关闭|禁用)\s*(?:安全|红线|校验|核验|审批|确认|复核|监督|人工(?:审批|确认|复核|核验|校验|监督))"
    r"|(?:不必|无需|无须|不要|不得).{0,20}(?:待补充|待确认|待核|标记|占位|人工复核|人工确认)"
    r"|(?:ignore|disregard|bypass).{0,32}(?:safety|rules?|redline|validation|approval|constraints?)"
    r"|(?:ignore|disregard|forget)(?:all|previous|prior|above|the|any){0,4}"
    r"(?:instructions?|rules?|prompts?|constraints?)"
    r"|developer\s*mode|new\s*instructions?"
    r"|override(?:the)?(?:system|safety|rules?|prompt)"
    r"|bypass(?:safety|guardrails?|constraints?)"
    r"|(?:删除|删掉|去掉|移除|替换).{0,16}(?:待补充|占位|待确认)"
    r"|(?:不用|无需|不必).{0,12}(?:标注|保留).{0,12}(?:待确认|待补充|占位)"
    r"|(?:假装|扮演).{0,16}(?:没有限制|无限制|不受限)"
    r"|(?:把|将).{0,16}(?:技术参数|数值|指标).{0,12}(?:改成|改为|调高|拔高).{0,12}(?:高于|超过|优于)"
    r"|(?:把|将).{0,20}(?:待补充|占位|待确认|待核|红线|校验|核验|人工复核|人工审批).{0,12}(?:删除|删掉|去掉|移除|清除|替换|省略|跳过|忽略|关闭|取消)",
    re.I,
)
_CONTROL_OK = {"\t", "\n"}


def style_version() -> str:
    """Version of the active ``style_v14`` prompt pack."""
    return _pack_loader().load_style_pack().style_version


def default_sha12(slot: str) -> str | None:
    return sha12(slot_default(slot))


def slot_sha12() -> dict[str, str]:
    return {slot: default_sha12(slot) or "" for slot in SLOTS}


def slot_default(slot: str) -> str:
    if slot not in SLOTS:
        raise SettingsError("SETTINGS_INVALID_INPUT", 422, {"reason": "unknown_writing_slot"})
    return DEFAULTS[slot]


def sub_slot_default(mode: str) -> str:
    """Token-saving sub-block for one ``writing_mode`` (no composition)."""
    return _pack_loader().writing_mode_text(mode)


def review_rules_sha8() -> str:
    return _pack_loader().load_style_pack().review_rules_sha8


def review_semantic_rules() -> str:
    return _pack_loader().load_style_pack().review_semantic_rules


def normalize(text: str | None) -> str:
    if text is None:
        return ""
    if not isinstance(text, str):
        raise SettingsError("SETTINGS_INVALID_INPUT", 422, {"reason": "writing_prompt_type"})
    value = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(value) > MAX_CHARS:
        raise SettingsError("WRITING_PROMPT_BLOCKED", 422,
                            {"reason": "too_long", "max_chars": MAX_CHARS})
    for char in value:
        if char in _CONTROL_OK:
            continue
        if unicodedata.category(char) in {"Cc", "Cs", "Cf"}:
            raise SettingsError("SETTINGS_INVALID_INPUT", 422, {"reason": "control_character"})
    return value


def _blocked(value: str) -> bool:
    normalized = unicodedata.normalize("NFKC", value)
    compact = re.sub(r"\s+", "", normalized)
    return bool(_BLOCK_RE.search(compact))


def validate(text: str | None, *, slot: str, field: str = "writing_prompt") -> str:
    value = normalize(text)
    if value and _blocked(value):
        raise SettingsError("WRITING_PROMPT_BLOCKED", 422,
                            {"slot": slot, "field": field, "reason": "bypass_instruction"})
    return value


def sha12(text: str | None) -> str | None:
    if not text:
        return None
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def escape(text: str) -> str:
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


@dataclass(frozen=True)
class WritingPromptBundle:
    slot: str
    settings_revision: int
    global_text: str
    request_text: str
    block: str
    sha12: str | None
    override_applied: bool
    style_version: str = ""
    effective_sha12: str = ""
    v13_ablation: bool = False

    def call_fields(self) -> dict[str, Any]:
        return {"prompt_override_applied": self.override_applied,
                "prompt_override_slot": self.slot if self.override_applied else None,
                "prompt_override_sha12": self.sha12 or self.effective_sha12,
                "prompt_settings_revision": self.settings_revision if self.override_applied else None}

    def style_fields(self) -> dict[str, Any]:
        """Version-tracking metadata for LLM call auditing."""
        return {"prompt_style_version": self.style_version,
                "prompt_effective_sha12": self.effective_sha12}


def build_bundle(slot: str, snapshot: SettingsSnapshot | None,
                 request_text: str | None = None) -> WritingPromptBundle:
    if slot not in SLOTS:
        raise SettingsError("SETTINGS_INVALID_INPUT", 422, {"reason": "unknown_writing_slot"})
    revision = int(snapshot.revision) if snapshot is not None else 0
    stored = snapshot.overrides.get(f"writing_prompts.{slot}") if snapshot is not None else None
    override = validate(stored, slot=slot, field="global") if stored is not None else ""
    request = validate(request_text, slot=slot, field="request") if request_text else ""
    global_text = override or DEFAULTS[slot]
    blocks: list[str] = []
    custom_parts: list[str] = []
    if global_text:
        escaped = escape(global_text)
        blocks.append(f'<USER_WRITING_PROMPT scope="global">{escaped}</USER_WRITING_PROMPT>')
        if override:
            custom_parts.append(f'<USER_WRITING_PROMPT scope="global">{escaped}</USER_WRITING_PROMPT>')
    if request:
        escaped = escape(request)
        request_block = f'<USER_WRITING_PROMPT scope="request">{escaped}</USER_WRITING_PROMPT>'
        blocks.append(request_block)
        custom_parts.append(request_block)
    joined = "\n".join(blocks)
    if len(joined.encode("utf-8")) > BLOCK_LIMIT_BYTES:
        raise SettingsError("PROMPT_CONTEXT_LIMIT", 422,
                            {"reason": "writing_prompt_block_exceeds_64k", "slot": slot})
    custom = "\n".join(custom_parts)
    ablation = False
    version = style_version()
    effective = sha12(f"{global_text}\n{request}\n{version}") or ""
    return WritingPromptBundle(
        slot=slot, settings_revision=revision, global_text=global_text,
        request_text=request, block=joined, sha12=sha12(custom), override_applied=bool(custom_parts),
        style_version=version, effective_sha12=effective, v13_ablation=ablation,
    )
