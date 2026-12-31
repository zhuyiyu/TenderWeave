"""Unified numeric normalization, unit conversion, BOM arithmetic, and metric extraction."""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from core.models import Finding
from core.storage.text import strip_invisible_and_ws
from packs.bidding.primitives.finding import FindingCollector
from packs.bidding.primitives.policy import mask_draft_ir_tokens

_UNIT_GROUPS: tuple[tuple[str, Decimal, tuple[str, ...]], ...] = (
    ("gb", Decimal(1024), ("tb", "tib")),
    ("gb", Decimal(1), ("gb", "gib")),
    ("gb", Decimal(1) / Decimal(1024), ("mb", "mib")),
    ("month", Decimal(12), ("年", "周年", "year", "years")),
    ("month", Decimal(1), ("月", "个月", "month", "months")),
    ("day", Decimal(1), ("天", "日", "自然日", "个自然日", "日历日", "个日历日", "day", "days", "calendar_day", "calendar_days")),
    ("workday", Decimal(1), ("工作日", "个工作日", "workday", "workdays", "working_day", "working_days", "business_day", "business_days")),
    ("hour", Decimal(1), ("小时", "个小时", "h", "hr", "hrs", "hour", "hours")),
    ("count", Decimal(1), ("个", "台", "套", "块", "路", "口", "端口", "件", "项", "pcs", "unit", "units", "count")),
)
UNIT_ALIASES: dict[str, tuple[str, Decimal]] = {alias: (base, factor) for base, factor, aliases in _UNIT_GROUPS for alias in aliases}

PA_QUANT_METRIC_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(\d+(?:\.\d+)?)\s*"
    r"(%|‰|ms|Gbps|Mbps|Tbps|TB|GB|MB|KB|核|台|套|年|个月|个自然日|自然日|日历日|个工作日|工作日|天|小时|分钟|秒|人|名|项|万元|元|个)",
    re.IGNORECASE,
)
PA_SLA_PAIR_RE = re.compile(r"(?<![A-Za-z0-9_-])(\d+)\s*[×xX]\s*(\d+)(?![A-Za-z0-9_-])")
PA_STANDARD_CERT_RE = re.compile(
    r"(?<![A-Za-z0-9])(ISO\s*/?\s*IEC\s*\d+(?:-\d+)?|ISO\s*\d+(?:-\d+)?|GB/T\s*[\d.-]+|GB\s*\d+(?:-\d+)?|CMMI\s*[1-5]|ITSS\s*[一二三四1-4]级|等保[一二三四1-4]级)",
    re.IGNORECASE,
)
PA_ORDINAL_CLAUSE_RE = re.compile(r"第\s*\d+(?:\.\d+)*\s*[章节条款项]")
_PA_UNIT_ALIASES = {"个自然日": "自然日", "日历日": "自然日", "自然日": "自然日", "个工作日": "工作日", "工作日": "工作日", "名": "人", "人": "人"}
_PA_LOWER_UNITS = frozenset({"%", "‰", "ms", "gbps", "mbps", "tbps", "tb", "gb", "mb", "kb"})


def as_date(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def parse_decimal(value: Any) -> Decimal | None:
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def unit_lookup(unit: str) -> tuple[str, Decimal] | None:
    return UNIT_ALIASES.get(strip_invisible_and_ws(unit).lower()) or UNIT_ALIASES.get(unit.strip().lower())


def normalize_value(value: Any, unit: str) -> tuple[Decimal, str] | None:
    number = parse_decimal(value)
    hit = unit_lookup(unit) if number is not None else None
    return (number * hit[1], hit[0]) if (number is not None and hit is not None) else None


def compare_numeric(operator: str, threshold: Decimal, offered: Decimal, max_value: Decimal | None = None) -> bool:
    ops = {
        ">=": lambda: offered >= threshold, "<=": lambda: offered <= threshold,
        ">": lambda: offered > threshold, "<": lambda: offered < threshold,
        "==": lambda: offered == threshold,
        "range": lambda: max_value is not None and threshold <= offered <= max_value,
    }
    return bool(ops[operator]()) if operator in ops else False


def numeric_findings(
    constraints: list[dict[str, Any]], offered_metrics: list[dict[str, Any]], *, target_id: str, config_id: str | None = None
) -> list[Finding]:
    fc = FindingCollector("DET-005")
    for constraint in constraints:
        metric_name, unit, threshold_raw = str(constraint.get("metric_name", "")), str(constraint.get("unit", "")), constraint.get("threshold_value")
        threshold, max_value = parse_decimal(threshold_raw), parse_decimal(constraint.get("max_value"))
        if threshold is None:
            fc.block("PARAM_THRESHOLD_INVALID", f"数值门槛无法解析: {metric_name}", target_id=target_id)
            continue
        threshold_norm = normalize_value(threshold, unit)
        if threshold_norm is None:
            fc.block("UNIT_UNCONVERTIBLE", f"单位无法换算，需人工核验: {metric_name} {unit}", target_id=target_id)
            continue
        base_threshold, base_unit = threshold_norm
        offered = [m for m in offered_metrics if m.get("metric_name") == metric_name]
        if not offered:
            fc.block("PARAM_METRIC_MISSING", f"实配缺少指标: {metric_name}", target_id=target_id, details={"metric_name": metric_name, "config_id": config_id})
            continue
        satisfied, comparisons = False, []
        unit_hit = unit_lookup(unit)
        max_norm = max_value * unit_hit[1] if max_value is not None and unit_hit is not None else None
        for metric in offered:
            normalized = normalize_value(metric.get("offered_value"), str(metric.get("unit", "")))
            if normalized is None or normalized[1] != base_unit:
                continue
            comparisons.append({"offered_raw": str(metric.get("offered_value")), "offered_unit": str(metric.get("unit", "")), "offered_normalized": str(normalized[0])})
            if compare_numeric(str(constraint.get("operator", ">=")), base_threshold, normalized[0], max_norm):
                satisfied = True
        if not satisfied:
            fc.block("PARAM_OUT_OF_RANGE", f"{metric_name} 越界: 要求 {constraint.get('operator')} {threshold_raw} {unit}，实配 {comparisons or '无可用换算值'}", target_id=target_id, details={"metric_name": metric_name, "requirement": f"{constraint.get('operator')} {threshold_raw} {unit}", "offered": comparisons, "config_id": config_id})
    return fc.items


def bom_findings(configs: list[dict[str, Any]], grand_total: Any, *, target_id: str = "BOM") -> list[Finding]:
    fc = FindingCollector("DET-007")
    total = Decimal(0)
    for config in configs:
        if not config.get("included_in_bom", True):
            continue
        config_id = str(config.get("config_id", ""))
        qty, unit_price, line_total = parse_decimal(config.get("quantity")), parse_decimal(config.get("unit_price")), parse_decimal(config.get("line_total"))
        if qty is not None and qty <= 0:
            fc.block("BOM_INVALID_QUANTITY", f"配置行数量非法: {config_id}", target_id=config_id)
        if unit_price is not None and line_total is not None and qty is not None:
            if (expected := qty * unit_price) != line_total:
                fc.block("BOM_ARITHMETIC_MISMATCH", f"{config_id} 小计不平: 期望 {expected} vs 实际 {line_total}", target_id=config_id, details={"expected": str(expected), "actual": str(line_total)})
            total += line_total
    declared = parse_decimal(grand_total) if grand_total is not None else None
    if declared is not None and declared != total:
        fc.block("BOM_GRAND_TOTAL_MISMATCH", f"BOM 总价不平: 汇总 {total} vs 声明 {declared}", target_id=target_id, details={"expected": str(total), "actual": str(declared)})
    return fc.items


def pa_norm_number(raw: str) -> str:
    try:
        return f"{float(raw):.6f}".rstrip("0").rstrip(".") or "0"
    except ValueError:
        return raw.strip()


def pa_norm_unit(raw: str) -> str:
    key = raw.strip()
    return key.lower() if key.lower() in _PA_LOWER_UNITS else _PA_UNIT_ALIASES.get(key, key)


def pa_extract_metrics(text: str) -> set[tuple[str, str]]:
    if not text:
        return set()
    cleaned = PA_ORDINAL_CLAUSE_RE.sub(" ", mask_draft_ir_tokens(text))
    metrics = {(pa_norm_number(m.group(1)), pa_norm_unit(m.group(2))) for m in PA_QUANT_METRIC_RE.finditer(cleaned)}
    metrics.update((f"{pa_norm_number(m.group(1))}x{pa_norm_number(m.group(2))}", "sla_ratio") for m in PA_SLA_PAIR_RE.finditer(cleaned))
    return metrics


def pa_extract_standards(text: str) -> set[str]:
    return {re.sub(r"\s+", "", m.group(1)).upper() for m in PA_STANDARD_CERT_RE.finditer(mask_draft_ir_tokens(text))} if text else set()


def pa_build_config_pool_text(configs: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for cfg in configs:
        if not isinstance(cfg, dict) or cfg.get("included_in_bom") is False or cfg.get("applicable") is False:
            continue
        parts.append(str(cfg.get("model_spec") or ""))
        if (qty := cfg.get("quantity")) is not None:
            parts.append(f"{qty}台 {qty}套 {qty}个")
        if cfg.get("service_start_trigger"):
            parts.append(str(cfg["service_start_trigger"]))
        for metric in cfg.get("offered_metrics") or []:
            parts.append(f"{metric.get('name') or metric.get('metric') or ''} {metric.get('value')}{metric.get('unit') or ''} {metric.get('raw') or ''}" if isinstance(metric, dict) else str(metric))
    return "\n".join(parts)
