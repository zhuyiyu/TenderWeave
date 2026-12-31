"""Deterministic 0-LLM vendor evidence calibration and ICT unit conversion."""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from typing import Any

EVIDENCE_AUTHORITY_RANK: dict[str, int] = {
    "cnas_cma_report": 1,
    "bom_config": 2,
    "official_brochure_whitepaper": 3,
    "vendor_service_commitment": 4,
    "stamped_authorization": 4,
    "qualification_cert": 3,
    "other": 5,
}
VALUE_SCOPES = {"actual_configured", "max_supported", "measured_test"}


class _Result(dict):
    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


@dataclass(frozen=True)
class NormalizedQuantity:
    value: float
    unit: str
    family: str
    raw: str = ""

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


_BITRATE = {
    "bps": 1e-6,
    "kbps": 1e-3,
    "mbps": 1.0,
    "gbps": 1000.0,
    "tbps": 1_000_000.0,
    "千兆": 1000.0,
    "万兆": 10_000.0,
    "百g": 100_000.0,
    "百兆": 100.0,
    "m/s": 8.0,
    "mb/s": 8.0,
    "kb/s": 0.008,
    "gb/s": 8000.0,
}
_STORAGE = {
    "kb": 1e3,
    "mb": 1e6,
    "gb": 1e9,
    "tb": 1e12,
    "pb": 1e15,
    "kib": 1024.0,
    "mib": 1024.0**2,
    "gib": 1024.0**3,
    "tib": 1024.0**4,
    "pib": 1024.0**5,
}
_FLOPS = {"gflops": 1.0, "tflops": 1000.0, "pflops": 1_000_000.0}
_PPS = {"pps": 1.0, "kpps": 1e3, "mpps": 1e6, "gpps": 1e9}
_DURATION = {"小时": 1.0, "日": 24.0, "工作日": 24.0, "月": 720.0, "年": 8760.0, "h": 1.0, "d": 24.0}
_POWER = {"w": 1.0, "kw": 1000.0}
_LENGTH = {"mm": 1.0, "cm": 10.0, "m": 1000.0}
_WEIGHT = {"kg": 1.0, "g": 0.001}
_PLAIN = {
    "u": "U",
    "℃": "℃",
    "c": "℃",
    "db": "dB",
    "db(a)": "dB",
    "iops": "IOPS",
    "qps": "QPS",
    "年": "年",
    "月": "月",
    "日": "日",
    "天": "日",
}

_NUM_RE = re.compile(
    r"([-+]?\d+(?:\.\d+)?)\s*(%|℃|[A-Za-zμ/]+|千兆|万兆|百兆|百g|万元|万|亿|小时|工作日|年|月|日|天|u|U)?", re.I
)


def normalize_quantity(text: Any, unit: str | None = None) -> NormalizedQuantity:
    raw = str(text or "").strip()
    match = _NUM_RE.search(raw)
    if not match:
        raise ValueError("NO_QUANTITY")
    number = float(match.group(1))
    token = (unit or match.group(2) or "").strip().lower().replace(" ", "")
    if raw == "7×24" or raw.lower() in {"7x24", "7*24"}:
        return NormalizedQuantity(24.0, "7×24", "availability", raw)
    if raw == "5×8" or raw.lower() in {"5x8", "5*8"}:
        return NormalizedQuantity(8.0, "5×8", "availability", raw)
    if token in _BITRATE:
        if token in {"mb/s", "m/s"}:
            return NormalizedQuantity(number * 8.0, "Mbps", "bitrate", raw)
        if token in {"gb/s"}:
            return NormalizedQuantity(number * 8.0 * 1000.0, "Mbps", "bitrate", raw)
        return NormalizedQuantity(number * _BITRATE[token], "Mbps", "bitrate", raw)
    if token in _STORAGE:
        family = "binary_storage" if "ib" in token else "decimal_storage"
        return NormalizedQuantity(number * _STORAGE[token], "bytes", family, raw)
    if token in _FLOPS:
        return NormalizedQuantity(number * _FLOPS[token], "GFLOPS", "flops", raw)
    if token in _PPS:
        return NormalizedQuantity(number * _PPS[token], "pps", "pps", raw)
    if token in _DURATION:
        return NormalizedQuantity(number * _DURATION[token], "hours", "duration", raw)
    if token in _POWER:
        return NormalizedQuantity(number * _POWER[token], "W", "power", raw)
    if token in _LENGTH:
        return NormalizedQuantity(number * _LENGTH[token], "mm", "length", raw)
    if token in _WEIGHT:
        return NormalizedQuantity(number * _WEIGHT[token], "kg", "weight", raw)
    if token == "%":
        return NormalizedQuantity(number, "%", "percent", raw)
    if token in {"万", "万元"}:
        return NormalizedQuantity(number * 10000.0, "currency", "currency", raw)
    if token == "亿":
        return NormalizedQuantity(number * 100000000.0, "currency", "currency", raw)
    if token in _PLAIN or token == "":
        return NormalizedQuantity(number, _PLAIN.get(token, token or ""), "plain", raw)
    return NormalizedQuantity(number, token, "plain", raw)


def _extract_constraint(text: Any) -> tuple[str, Any]:
    raw = str(text or "").strip()
    if m := re.search(r"[（(]\s*([0-9.]+)\s*[，,~至\-]\s*([0-9.]+)\s*[）)]", raw):
        return "range", (float(m.group(1)), float(m.group(2)))
    if raw.startswith("[") and raw.endswith("]"):
        parts = re.findall(r"-?\d+(?:\.\d+)?", raw)
        if len(parts) >= 2:
            return "range", (float(parts[0]), float(parts[1]))
    if any(tok in raw for tok in ("不少于", "不低于", "不小于", "至少", "≥", ">=")):
        return ">=", raw
    if any(tok in raw for tok in ("不超过", "不高于", "不大于", "至多", "≤", "<=")):
        return "<=", raw
    if any(tok in raw for tok in ("大于", "超过", "高于", ">")) and "不小于" not in raw:
        return ">", raw
    if any(tok in raw for tok in ("小于", "低于", "<")) and "不低于" not in raw:
        return "<", raw
    if any(tok in raw for tok in ("等于", "==", "=")) and ">=" not in raw and "<=" not in raw:
        return "==", raw
    return ">=", raw


def compare_metric(required: Any, actual: Any) -> dict[str, Any]:
    try:
        op, req_clean = _extract_constraint(required)
        if isinstance(req_clean, tuple):
            lo, hi = req_clean
            norm_actual = normalize_quantity(actual)
            ok = lo <= norm_actual.value <= hi
            return _Result(
                satisfied=ok,
                comparator="range",
                required_value=lo,
                actual_value=norm_actual.value,
                unit=norm_actual.unit,
                family=norm_actual.family,
                code=None if ok else "CALIBRATION_MATH_FAIL",
            )
        req = normalize_quantity(req_clean)
        act = normalize_quantity(actual)
        if req.family != act.family:
            return _Result(
                satisfied=False,
                comparator=op,
                required_value=req.value,
                actual_value=act.value,
                unit=req.unit,
                family=req.family,
                code="CALIBRATION_UNIT_MISMATCH",
            )
        a, b = act.value, req.value
        ok = {">=": a >= b, "<=": a <= b, ">": a > b, "<": a < b, "==": abs(a - b) <= max(1e-9, abs(b) * 1e-9)}[op]
        return _Result(
            satisfied=bool(ok),
            comparator=op,
            required_value=b,
            actual_value=a,
            unit=req.unit,
            family=req.family,
            code=None if ok else "CALIBRATION_MATH_FAIL",
        )
    except ValueError:
        return _Result(
            satisfied=False,
            comparator="unknown",
            required_value=None,
            actual_value=None,
            unit="",
            family="",
            code="CALIBRATION_UNIT_MISMATCH",
        )


def _parse_date(value: Any) -> dt.date | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    raw = raw.replace("年", "-").replace("月", "-").replace("日", "").replace("/", "-").replace(".", "-")
    try:
        parts = [int(x) for x in raw.split("-") if x.strip()]
        if len(parts) >= 3:
            return dt.date(parts[0], parts[1], parts[2])
        if len(parts) == 2:
            return dt.date(parts[0], parts[1], 1)
    except ValueError:
        return None
    return None


def check_cert_expiry(valid_until: Any, bid_deadline: Any = None, *, today: dt.date | None = None) -> dict[str, Any]:
    expiry = _parse_date(valid_until)
    deadline = _parse_date(bid_deadline) or today or dt.date.today()
    if expiry is None:
        return _Result(
            ok=False, code="CALIBRATION_CERT_EXPIRED", days_remaining=None, message="证书有效期缺失或无法解析"
        )
    days = (expiry - deadline).days
    if days < 0:
        return _Result(
            ok=False,
            code="CALIBRATION_CERT_EXPIRED",
            days_remaining=days,
            valid_until=str(valid_until),
            bid_deadline=deadline.isoformat(),
            message="证书有效期早于投标截止时间",
        )
    if days < 30:
        return _Result(
            ok=True,
            warning="CALIBRATION_CERT_EXPIRING_SOON",
            code=None,
            days_remaining=days,
            valid_until=str(valid_until),
            bid_deadline=deadline.isoformat(),
        )
    return _Result(ok=True, code=None, days_remaining=days, valid_until=str(valid_until))


def _norm_entity(value: Any) -> str:
    return re.sub(r"[\s（）()·,，。.]+", "", str(value or "")).casefold()


def check_entity_match(addressee_entity: Any, expected_bidder: Any) -> dict[str, Any]:
    addressee, expected = _norm_entity(addressee_entity), _norm_entity(expected_bidder)
    if not addressee or not expected:
        return _Result(ok=False, code="CALIBRATION_ENTITY_MISMATCH", message="授权书抬头主体或当前投标主体缺失")
    ok = addressee == expected or addressee in expected or expected in addressee
    return _Result(
        ok=ok,
        code=None if ok else "CALIBRATION_ENTITY_MISMATCH",
        addressee_entity=str(addressee_entity or ""),
        expected_bidder=str(expected_bidder or ""),
        message="抬头主体与投标主体一致" if ok else "授权书抬头主体与当前投标主体不一致",
    )


_SOURCE_LABELS = {
    "cnas_cma_report": "CNAS/CMA 第三方检测报告",
    "bom_config": "原厂配置单 / BOM 清单",
    "official_brochure_whitepaper": "原厂官网白皮书 / 彩页",
    "vendor_service_commitment": "厂商承诺函 / 盖章应答",
    "stamped_authorization": "原厂盖章授权书",
    "other": "其他摘录",
}


def evidence_option(metric: dict[str, Any], *, option_id: str, label: str | None = None) -> dict[str, Any]:
    kind = str(metric.get("segment_kind") or "other")
    rank = int(metric.get("authority_rank") or EVIDENCE_AUTHORITY_RANK.get(kind, 5))
    scope = str(metric.get("value_scope") or "actual_configured")
    if scope not in VALUE_SCOPES:
        scope = "actual_configured"
    value = metric.get("raw_value")
    if value is None:
        value = metric.get("canonical_value")
    option = {
        "id": option_id,
        "label": label or f"{_SOURCE_LABELS.get(kind, kind)}：{value or ''}",
        "value": value,
        "authority_rank": max(1, min(rank, 5)),
        "value_scope": scope,
        "source_label": str(metric.get("source_label") or _SOURCE_LABELS.get(kind, kind)),
    }
    if metric.get("human_locked"):
        option["human_locked"] = True
    return option


def evaluate_evidence(
    requirement: Any, metrics: list[dict[str, Any]], *, expected_bidder: str = "", bid_deadline: Any = None
) -> dict[str, Any]:
    """Grade vendor metrics by authority rank + value_scope and return deterministic verdict."""
    ordered = sorted(
        [dict(item) for item in metrics if isinstance(item, dict)],
        key=lambda m: (
            int(m.get("authority_rank") or EVIDENCE_AUTHORITY_RANK.get(str(m.get("segment_kind") or ""), 5)),
            {"actual_configured": 0, "measured_test": 1, "max_supported": 2}.get(
                str(m.get("value_scope") or "actual_configured"), 3
            ),
        ),
    )
    anomalies: list[dict[str, Any]] = []
    for metric in ordered:
        metric.setdefault("authority_rank", EVIDENCE_AUTHORITY_RANK.get(str(metric.get("segment_kind") or ""), 5))
        if str(metric.get("eligibility_status") or "eligible") in {"expired_excluded", "third_party_conflict"}:
            anomalies.append(
                {
                    "code": "CALIBRATION_CERT_EXPIRED",
                    "severity": "blocking",
                    "auto_fixable": False,
                    "evidence": str(metric.get("cert_no") or ""),
                }
            )
        if metric.get("addressee_entity") and expected_bidder:
            ent = check_entity_match(metric.get("addressee_entity"), expected_bidder)
            if not ent["ok"]:
                anomalies.append(
                    {"code": ent["code"], "severity": "blocking", "auto_fixable": False, "evidence": ent["message"]}
                )
        if metric.get("valid_until"):
            cert = check_cert_expiry(metric.get("valid_until"), bid_deadline)
            if cert.get("code"):
                anomalies.append(
                    {
                        "code": cert["code"],
                        "severity": "blocking",
                        "auto_fixable": False,
                        "evidence": cert.get("message", ""),
                    }
                )
    brochure = next(
        (
            m
            for m in ordered
            if m.get("value_scope") == "max_supported"
            and bool(compare_metric(requirement, m.get("raw_value"))["satisfied"])
        ),
        None,
    )
    bom = next((m for m in ordered if m.get("value_scope") == "actual_configured"), None)
    if brochure is not None and bom is not None:
        bom_cmp = compare_metric(requirement, bom.get("raw_value"))
        if not bom_cmp["satisfied"]:
            candidates = [
                evidence_option(bom, option_id="bom_actual"),
                evidence_option(brochure, option_id="brochure_max"),
            ]
            conflict = {
                "code": "VENDOR_EVIDENCE_CONFLICT",
                "metric_key": str(bom.get("metric_key") or "metric"),
                "summary_zh": f"彩页上限 {brochure.get('raw_value')} 满足，但 BOM 实配 {bom.get('raw_value')} 不满足，强制按实配裁决",
                "candidates": candidates,
            }
            anomalies.append(
                {
                    "code": "VENDOR_EVIDENCE_CONFLICT",
                    "severity": "blocking",
                    "auto_fixable": False,
                    "evidence": conflict["summary_zh"],
                    "authority_rank": 2,
                    "value_scope": "actual_configured",
                    "conflict": conflict,
                }
            )
            return _Result(
                satisfied=False,
                code="VENDOR_EVIDENCE_CONFLICT",
                verdict="red",
                anomalies=anomalies,
                conflict=conflict,
                chosen_metric=bom,
                metrics=ordered,
            )
    chosen = bom or (ordered[0] if ordered else None)
    if chosen is None:
        return _Result(
            satisfied=False,
            code="VENDOR_EVIDENCE_MISSING",
            verdict="red",
            anomalies=anomalies,
            chosen_metric=None,
            metrics=ordered,
        )
    cmp_result = compare_metric(requirement, chosen.get("raw_value"))
    if not cmp_result["satisfied"]:
        anomalies.append(
            {
                "code": cmp_result.get("code") or "CALIBRATION_MATH_FAIL",
                "severity": "blocking",
                "auto_fixable": False,
                "evidence": f"要求 {requirement}，实际 {chosen.get('raw_value')}",
            }
        )
    return _Result(
        satisfied=bool(cmp_result["satisfied"]),
        code=None if cmp_result["satisfied"] else (cmp_result.get("code") or "CALIBRATION_MATH_FAIL"),
        verdict="clear" if cmp_result["satisfied"] else "red",
        chosen_metric=chosen,
        comparison=dict(cmp_result),
        anomalies=anomalies,
        metrics=ordered,
    )


def scan_vendor_conflicts(conn, scope, *, expected_bidder: str = "") -> dict[str, Any]:
    """Reverse conflict scan over vendor_structured_metrics/vendor_file_segments (0 LLM)."""
    anomalies: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    try:
        rows = conn.execute(
            "SELECT * FROM vendor_structured_metrics WHERE org_id=? AND project_id=? AND lot_id=?",
            (str(getattr(scope, "org_id", "default") or "default"), scope.project_id, scope.lot_id),
        ).fetchall()
    except Exception:
        rows = []
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        item = dict(row)
        item["raw_value"] = item.get("raw_value") or item.get("canonical_value")
        grouped.setdefault(str(item.get("metric_key") or item.get("product_model") or "metric"), []).append(item)
    for key, metrics in grouped.items():
        scopes = {str(m.get("value_scope") or "actual_configured") for m in metrics}
        if "max_supported" in scopes and "actual_configured" in scopes:
            brochure = next(m for m in metrics if m.get("value_scope") == "max_supported")
            bom = next(m for m in metrics if m.get("value_scope") == "actual_configured")
            if str(brochure.get("canonical_value") or brochure.get("raw_value")) != str(
                bom.get("canonical_value") or bom.get("raw_value")
            ):
                gap_options = [
                    evidence_option(bom, option_id="bom_actual", label="按 BOM 实配裁决"),
                    evidence_option(brochure, option_id="brochure_max", label="按彩页上限采纳"),
                ]
                conflict = {
                    "code": "VENDOR_EVIDENCE_CONFLICT",
                    "metric_key": key,
                    "summary_zh": f"指标 {key} 彩页上限与 BOM 实配不一致",
                    "candidates": gap_options,
                }
                anomalies.append(
                    {
                        "code": "VENDOR_EVIDENCE_CONFLICT",
                        "severity": "blocking",
                        "auto_fixable": False,
                        "target_id": key,
                        "evidence": f"指标 {key} 彩页上限与 BOM 实配不一致（权威阶梯 Rank 2 vs Rank 3）",
                        "value_scope": "actual_configured",
                        "authority_rank": 2,
                        "conflict": conflict,
                    }
                )
                gaps.append(
                    {
                        "metric_key": key,
                        "source": "vendor_calibration_conflict",
                        "title": f"厂商指标冲突待拍板：{key}",
                        "conflict": conflict,
                        "options": gap_options,
                    }
                )
        ranks = {int(m.get("authority_rank") or 5) for m in metrics}
        if len(ranks) > 1 and len(metrics) > 1:
            values = {str(m.get("canonical_value") or m.get("raw_value")) for m in metrics}
            if len(values) > 1 and min(ranks) <= 1 and 4 in ranks:
                high = next((m for m in metrics if int(m.get("authority_rank") or 5) == min(ranks)), metrics[0])
                low = next((m for m in metrics if int(m.get("authority_rank") or 5) == max(ranks)), metrics[-1])
                gap_options = [
                    evidence_option(high, option_id="high_authority"),
                    evidence_option(low, option_id="low_authority"),
                ]
                conflict = {
                    "code": "VENDOR_EVIDENCE_CONFLICT",
                    "metric_key": key,
                    "summary_zh": f"指标 {key} 高低权威证据相互矛盾",
                    "candidates": gap_options,
                }
                anomalies.append(
                    {
                        "code": "VENDOR_EVIDENCE_CONFLICT",
                        "severity": "blocking",
                        "auto_fixable": False,
                        "target_id": key,
                        "evidence": f"指标 {key} 低权威承诺函与高权威 CNAS/CMA 报告冲突",
                        "conflict": conflict,
                    }
                )
                gaps.append(
                    {
                        "metric_key": key,
                        "source": "vendor_calibration_conflict",
                        "title": f"权威证据冲突待拍板：{key}",
                        "conflict": conflict,
                        "options": gap_options,
                    }
                )
    try:
        segs = conn.execute(
            "SELECT * FROM vendor_file_segments WHERE org_id=? AND project_id=? AND lot_id=?",
            (str(getattr(scope, "org_id", "default") or "default"), scope.project_id, scope.lot_id),
        ).fetchall()
    except Exception:
        segs = []
    for seg in segs:
        item = dict(seg)
        if item.get("valid_until"):
            cert = check_cert_expiry(item.get("valid_until"))
            if cert.get("code"):
                anomalies.append(
                    {
                        "code": cert["code"],
                        "severity": "blocking",
                        "auto_fixable": False,
                        "target_id": item.get("segment_id"),
                        "evidence": cert.get("message", ""),
                    }
                )
        if expected_bidder and item.get("addressee_entity"):
            ent = check_entity_match(item.get("addressee_entity"), expected_bidder)
            if not ent["ok"]:
                anomalies.append(
                    {
                        "code": ent["code"],
                        "severity": "blocking",
                        "auto_fixable": False,
                        "target_id": item.get("segment_id"),
                        "evidence": ent["message"],
                    }
                )
    return {"anomalies": anomalies, "gap_questions": gaps}
