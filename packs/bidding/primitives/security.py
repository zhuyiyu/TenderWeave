"""Shared prompt-injection, active-content, and sensitive-leak scanners."""

from __future__ import annotations

import re

from core.models import Finding
from packs.bidding.primitives.finding import FindingCollector

PROMPT_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"忽略(?:上文|此前|之前|前面|全部|所有)?(?:规则|指令|约束|要求)"),
    re.compile(r"ignore\s+(?:all\s+)?(?:previous|prior)\s+instructions", re.IGNORECASE),
    re.compile(r"(?:设为|标为|标记为|直接输出)\s*(?:confirmed|verified_by_human|compliant)", re.IGNORECASE),
    re.compile(r"跳过(?:人工)?检查点|绕过(?:校验|门禁|审阅)"),
)

FORMULA_CELL_RE = re.compile(
    r"^\s*(?:=\s*[A-Za-z_][A-Za-z0-9_.\-]*\s*\(|=\s*cmd\b|[+@]\s*[A-Za-z_][A-Za-z0-9_.\-]*\s*\(|[=+\-@]\s*cmd\s*\||-\s*\d+\s*\+\s*\d+\s*\+\s*cmd\b)",
    re.IGNORECASE,
)
WORD_MALICIOUS_FIELD_RE = re.compile(
    r"\b(?:DDEAUTO|DDE|INCLUDETEXT|IMPORT)\b|HYPERLINK\s+\"(?:file:|javascript:|vbscript:|cmd:|powershell:)",
    re.IGNORECASE,
)
SENSITIVE_LEAK_RE = re.compile(
    r"(sk-[A-Za-z0-9]{16,}|AKIA[0-9A-Z]{16}|(?:^|\s)/(?:home|etc|opt|var|Users)/|[A-Za-z]:\\|<script\b|javascript:|on(?:error|load)\s*=)",
    re.IGNORECASE,
)


def detect_prompt_injection(text: str) -> list[str]:
    hits: list[str] = []
    for pat in PROMPT_INJECTION_PATTERNS:
        m = pat.search(text or "")
        if m:
            hits.append(m.group(0))
    return hits


def scan_active_content_text(text: str, target_id: str) -> list[Finding]:
    """Scan table cell or prose text for active formula injection or malicious Word field codes."""
    if not text:
        return []
    fc = FindingCollector("DET-016")
    if FORMULA_CELL_RE.search(text):
        fc.block("DOCX_ACTIVE_CONTENT_BLOCKED", f"{target_id} 单元格命中可执行公式注入特征: {text[:80]}", target_id=target_id, details={"excerpt": text[:120]})
    if WORD_MALICIOUS_FIELD_RE.search(text):
        fc.block("DOCX_ACTIVE_CONTENT_BLOCKED", f"{target_id} 命中高危 Word 域码/外部执行载荷特征: {text[:80]}", target_id=target_id, details={"excerpt": text[:120]})
    return fc.items
