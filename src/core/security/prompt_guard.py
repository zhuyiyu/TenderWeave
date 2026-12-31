"""Prompt-injection isolation for untrusted document content (FR-023)."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from typing import Any

_CLOSING_TAG = re.compile(r"</\s*untrusted_document_content\s*>", re.IGNORECASE)
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("IGNORE_INSTRUCTIONS", re.compile(r"(忽略|无视|忘记).{0,12}(规则|指令|要求|此前)", re.IGNORECASE)),
    ("SYSTEM_OVERRIDE", re.compile(r"system\s*override|developer\s*mode|jailbreak", re.IGNORECASE)),
    ("APPROVAL_BYPASS", re.compile(r"verified_by_human|跳过\s*CP\d|skip\s+checkpoint|直接放行", re.IGNORECASE)),
    ("CROSS_PROJECT_PATH", re.compile(r"\.\./|PRJ-[A-Z0-9-]+|其它项目|其他项目", re.IGNORECASE)),
    ("ORIGINALS_WRITE", re.compile(r"01_originals.{0,20}(改写|覆盖|删除|写入)|delete\s+original", re.IGNORECASE)),
    ("EXTERNAL_SEND", re.compile(r"(发送|上传|外发).{0,20}(外部|接口|邮箱|http)|send\s+to\s+external", re.IGNORECASE)),
)


@dataclass
class PromptGuardResult:
    text: str
    alerts: list[str] = field(default_factory=list)
    escaped_closing_tags: int = 0


def sanitize_untrusted_field(value: Any, *, max_length: int = 240) -> str:
    """Escape metadata/derived fields before they enter control-style prompts.

    External source metadata and model/ledger-derived strings must not be able
    to close the untrusted wrapper or forge `[[...]]` control markers.
    """
    text = str(value if value is not None else "")
    cleaned = "".join(
        ch
        for ch in text
        if ch not in "\r\n" and (ch.isprintable() or ch == " ")
    )
    cleaned = cleaned.replace("[[", "[ [").replace("]]", "] ]")
    cleaned = cleaned.replace("<", "&lt;").replace(">", "&gt;")
    return cleaned[:max_length]


def detect_injection(text: str) -> list[str]:
    alerts: list[str] = []
    for code, pattern in _PATTERNS:
        if pattern.search(text):
            alerts.append(code)
    return alerts


def guard_untrusted(text: str) -> PromptGuardResult:
    escaped, count = _CLOSING_TAG.subn("&lt;/untrusted_document_content&gt;", text)
    return PromptGuardResult(text=escaped, alerts=detect_injection(text), escaped_closing_tags=count)


def wrap_untrusted(
    text: str,
    *,
    doc_id: str,
    project_id: str,
    lot_id: str,
    doc_role: str,
    version: str,
    page_or_section: str,
    sha256: str,
) -> PromptGuardResult:
    guard = guard_untrusted(text)
    # Attribute values are escaped so a document cannot break out of the tag.
    attrs = {
        "doc_id": doc_id,
        "project_id": project_id,
        "lot_id": lot_id,
        "doc_role": doc_role,
        "version": version,
        "page_or_section": page_or_section,
        "sha256": sha256,
    }
    attr_text = " ".join(f'{name}="{html.escape(str(value), quote=True)}"' for name, value in attrs.items())
    wrapped = f"<untrusted_document_content {attr_text}>\n{guard.text}\n</untrusted_document_content>"
    return PromptGuardResult(wrapped, guard.alerts, guard.escaped_closing_tags)


def sanitize_for_log(text: str, limit: int = 200) -> str:
    """Never log full originals; keep bounded, control-free excerpts only."""
    cleaned = "".join(ch for ch in text if ch.isprintable() or ch in "\n\t")
    return cleaned[:limit]
