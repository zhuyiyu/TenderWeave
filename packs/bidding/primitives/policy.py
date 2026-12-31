"""Cached YAML policy loaders, text masking helpers, and service-trigger equivalence."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

import yaml

from core.models import Finding
from core.storage.text import strip_invisible_and_ws
from packs.bidding.primitives.finding import FindingCollector
from packs.bidding.primitives.tokens import INLINE_EVID_RE, PLACEHOLDER_TOKEN_RE, SECTION_CROSS_REF_RE

PACK_ROOT = Path(__file__).resolve().parent.parent

SERVICE_TRIGGER_EQUIVALENCE_TABLE: dict[str, tuple[str, tuple[str, ...]]] = {
    "delivery_acceptance_date": ("到货验收合格日", (
        "到货验收合格之日", "到货验收合格日", "自到货验收合格之日", "自到货验收合格之日起",
        "到货验收合格之日起", "货物到货验收合格之日", "自货物到货验收合格之日起", "到货验收通过之日", "自到货验收通过之日起",
    )),
    "final_acceptance_date": ("系统终验合格日", (
        "系统终验合格之日", "系统终验合格日", "自系统终验合格之日", "自系统终验合格之日起",
        "系统终验合格之日起", "项目终验合格之日", "自项目终验合格之日起", "终验合格之日",
        "自终验合格之日起", "系统最终验收合格之日", "自系统最终验收合格之日起",
    )),
    "preliminary_acceptance_date": ("初验合格日", (
        "初验合格之日", "初验合格日", "自初验合格之日", "自初验合格之日起",
        "初验合格之日起", "系统初验合格之日", "自系统初验合格之日起",
    )),
    "contract_signing_date": ("合同签订日", (
        "合同签订之日", "合同签订日", "自合同签订之日", "自合同签订之日起", "合同签订之日起",
    )),
    "contract_effective_date": ("合同生效日", (
        "合同生效之日", "合同生效日", "自合同生效之日", "自合同生效之日起", "合同生效之日起",
    )),
}

_TRIGGER_PHRASE_LOOKUP: dict[str, tuple[str, str]] = {
    strip_invisible_and_ws(phrase): (key, label)
    for key, (label, phrases) in SERVICE_TRIGGER_EQUIVALENCE_TABLE.items()
    for phrase in phrases
}
_TRIGGER_TRAILING_PUNCT = "。，；、.!?;:：()（）"


@dataclass(frozen=True)
class ServiceTriggerNormalized:
    raw: str
    cleaned: str
    canonical_key: str | None
    canonical_label: str | None

    @property
    def is_mapped(self) -> bool:
        return self.canonical_key is not None


def normalize_service_trigger(raw: str) -> ServiceTriggerNormalized:
    cleaned = strip_invisible_and_ws(raw).strip(_TRIGGER_TRAILING_PUNCT)
    hit = _TRIGGER_PHRASE_LOOKUP.get(cleaned)
    return ServiceTriggerNormalized(raw=raw, cleaned=cleaned, canonical_key=hit[0] if hit else None, canonical_label=hit[1] if hit else None)


def service_trigger_findings(
    expected_trigger: str, actual_trigger: str, *, config_id: str, req_id: str | None = None
) -> tuple[list[Finding], dict[str, Any]]:
    exp, act = normalize_service_trigger(expected_trigger), normalize_service_trigger(actual_trigger)
    comparison = {
        "config_id": config_id, "req_id": req_id, "expected": exp.raw, "actual": act.raw,
        "expected_canonical": exp.canonical_key, "expected_canonical_label": exp.canonical_label,
        "actual_canonical": act.canonical_key, "actual_canonical_label": act.canonical_label,
        "equivalent": False, "needs_human_review": False,
    }
    if exp.cleaned == act.cleaned or (exp.canonical_key is not None and exp.canonical_key == act.canonical_key):
        comparison["equivalent"] = True
        return [], comparison
    needs_human = not exp.is_mapped or not act.is_mapped
    comparison["needs_human_review"] = needs_human
    suffix = "（含未列入等价表的措辞/日期/偏移，须人工核验）" if needs_human else ""
    fc = FindingCollector("DET-006")
    fc.block("SERVICE_TRIGGER_MISMATCH", f"{config_id} 服务起算点 {actual_trigger} 与条款 {req_id or '?'} 的 {expected_trigger} 不一致{suffix}", target_id=config_id, details=comparison)
    return fc.items, comparison


def extract_addendum_trigger_candidates(texts: Iterable[str]) -> list[tuple[str, str]]:
    found: dict[str, str] = {}
    for raw_text in texts:
        cleaned = strip_invisible_and_ws(str(raw_text or ""))
        if not cleaned:
            continue
        for key, (label, phrases) in SERVICE_TRIGGER_EQUIVALENCE_TABLE.items():
            if any(strip_invisible_and_ws(p) in cleaned for p in phrases if p):
                found.setdefault(key, label)
    return sorted(found.items())


@lru_cache(maxsize=8)
def _load_yaml_cached(path_str: str) -> dict[str, Any]:
    return yaml.safe_load(Path(path_str).read_text(encoding="utf-8")) or {}


def load_skill_routing(path: Path | None = None) -> dict[str, Any]:
    return dict(_load_yaml_cached(str((path or (PACK_ROOT / "skill_routing.yaml")).resolve())))


@lru_cache(maxsize=8)
def _compile_phrase_policy(path_str: str) -> dict[str, Any]:
    raw = _load_yaml_cached(path_str)
    compiled_keys = (
        "phrases", "extreme_claims", "technical_prose_forbidden", "tense_pollution",
        "bidder_response_forbidden", "phase2b_forbidden_terms", "checklist_forbidden_meta_labels",
    )
    list_keys = ("contract_term_whitelist", "chinese_numeral_whitelist", "schedule_expression_whitelist")
    out: dict[str, Any] = {
        k: [(re.compile(str(e["pattern"]), re.IGNORECASE), str(e.get("label", e["pattern"]))) for e in (raw.get(k) or [])]
        for k in compiled_keys
    }
    out.update({k: [str(t) for t in (raw.get(k) or [])] for k in list_keys})
    out["rules_version"] = str(raw.get("rules_version") or "phase2b-det-v1")
    return out


def load_phrase_policy(path: Path | None = None) -> dict[str, Any]:
    return _compile_phrase_policy(str((path or (PACK_ROOT / "forbidden_phrases.yaml")).resolve()))


def load_forbidden_phrases(path: Path | None = None) -> list[tuple[re.Pattern[str], str]]:
    return list(load_phrase_policy(path)["phrases"])


def mask_patterns(text: str, patterns: Iterable[re.Pattern[str]]) -> str:
    masked = text
    for pat in patterns:
        masked = pat.sub(lambda m: " " * len(m.group(0)), masked)
    return masked


def mask_literals(text: str, literals: Iterable[str]) -> str:
    masked = text
    for lit in sorted((str(x) for x in literals if x), key=len, reverse=True):
        if lit in masked:
            masked = masked.replace(lit, " " * len(lit))
    return masked


def mask_draft_ir_tokens(text: str) -> str:
    """Protect legitimate Draft IR structured tokens before phrase/bracket audits."""
    return mask_patterns(text, (INLINE_EVID_RE, SECTION_CROSS_REF_RE, PLACEHOLDER_TOKEN_RE))
