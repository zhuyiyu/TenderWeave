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


# --- P2 shared quantity/metric/model comparison protocol -------------------
# SI decimal prefixes (bitrate/frequency/power use k=1000, M=1e6, G=1e9, T=1e12).
# ICT storage keeps the document convention KB/MB/GB/TB/PB = 1024^n (and KiB/TiB = 1024^n).
# Duration is normalized to milliseconds; calendar day is 24h while working day is 8h.
# SI case matters: mW is milliwatt (1e-3 W) while MW is megawatt (1e6 W).
_UNIT_TABLE: dict[str, tuple[str, float, str]] = {
    "ms": ("duration", 1.0, "ms"),
    "μs": ("duration", 0.001, "ms"),
    "us": ("duration", 0.001, "ms"),
    "s": ("duration", 1000.0, "ms"),
    "分钟": ("duration", 60_000.0, "ms"),
    "min": ("duration", 60_000.0, "ms"),
    "小时": ("duration", 3_600_000.0, "ms"),
    "h": ("duration", 3_600_000.0, "ms"),
    "天": ("duration", 86_400_000.0, "ms"),
    "日": ("duration", 86_400_000.0, "ms"),
    "d": ("duration", 86_400_000.0, "ms"),
    "工作日": ("duration", 28_800_000.0, "ms"),
    "个月": ("duration", 2_592_000_000.0, "ms"),
    "月": ("duration", 2_592_000_000.0, "ms"),
    "年": ("duration", 31_536_000_000.0, "ms"),
    "bps": ("bitrate", 1e-6, "Mbps"),
    "kbps": ("bitrate", 1e-3, "Mbps"),
    "Mbps": ("bitrate", 1.0, "Mbps"),
    "Gbps": ("bitrate", 1000.0, "Mbps"),
    "Tbps": ("bitrate", 1_000_000.0, "Mbps"),
    "kb/s": ("bitrate", 0.008, "Mbps"),
    "mb/s": ("bitrate", 8.0, "Mbps"),
    "MB/s": ("bitrate", 8.0, "Mbps"),
    "gb/s": ("bitrate", 8000.0, "Mbps"),
    "GB/s": ("bitrate", 8000.0, "Mbps"),
    "B": ("binary_storage", 1.0, "bytes"),
    "KB": ("binary_storage", 1024.0, "bytes"),
    "MB": ("binary_storage", 1024.0 ** 2, "bytes"),
    "GB": ("binary_storage", 1024.0 ** 3, "bytes"),
    "TB": ("binary_storage", 1024.0 ** 4, "bytes"),
    "PB": ("binary_storage", 1024.0 ** 5, "bytes"),
    "KiB": ("binary_storage", 1024.0, "bytes"),
    "MiB": ("binary_storage", 1024.0 ** 2, "bytes"),
    "GiB": ("binary_storage", 1024.0 ** 3, "bytes"),
    "TiB": ("binary_storage", 1024.0 ** 4, "bytes"),
    "PiB": ("binary_storage", 1024.0 ** 5, "bytes"),
    "mHz": ("frequency", 1e-3, "Hz"),
    "Hz": ("frequency", 1.0, "Hz"),
    "kHz": ("frequency", 1e3, "Hz"),
    "MHz": ("frequency", 1e6, "Hz"),
    "GHz": ("frequency", 1e9, "Hz"),
    "μW": ("power", 1e-6, "W"),
    "uW": ("power", 1e-6, "W"),
    "mW": ("power", 1e-3, "W"),
    "W": ("power", 1.0, "W"),
    "kW": ("power", 1e3, "W"),
    "MW": ("power", 1e6, "W"),
    "GW": ("power", 1e9, "W"),
    "GFLOPS": ("flops", 1.0, "GFLOPS"),
    "TFLOPS": ("flops", 1000.0, "GFLOPS"),
    "PFLOPS": ("flops", 1_000_000.0, "GFLOPS"),
    "pps": ("pps", 1.0, "pps"),
    "kpps": ("pps", 1e3, "pps"),
    "Mpps": ("pps", 1e6, "pps"),
    "Gpps": ("pps", 1e9, "pps"),
    "mm": ("length", 1.0, "mm"),
    "cm": ("length", 10.0, "mm"),
    "m": ("length", 1000.0, "mm"),
    "kg": ("weight", 1.0, "kg"),
    "g": ("weight", 0.001, "kg"),
    "V": ("voltage", 1.0, "V"),
    "kV": ("voltage", 1000.0, "V"),
    "A": ("current", 1.0, "A"),
    "IOPS": ("iops", 1.0, "IOPS"),
    "QPS": ("qps", 1.0, "QPS"),
    "dB": ("level", 1.0, "dB"),
    "dB(A)": ("level", 1.0, "dB(A)"),
    "U": ("rack_u", 1.0, "U"),
    "GE": ("ge", 1.0, "GE"),
    "%": ("percent", 1.0, "%"),
    "℃": ("temperature", 1.0, "℃"),
    "万元": ("currency", 10000.0, "currency"),
    "万": ("currency", 10000.0, "currency"),
    "亿": ("currency", 100000000.0, "currency"),
    "个": ("count:个", 1.0, "个"),
    "台": ("count:台", 1.0, "台"),
    "口": ("count:口", 1.0, "口"),
    "端口": ("count:端口", 1.0, "端口"),
    "路": ("count:路", 1.0, "路"),
    "条": ("count:条", 1.0, "条"),
    "对": ("count:对", 1.0, "对"),
    "芯": ("count:芯", 1.0, "芯"),
    "核": ("count:核", 1.0, "核"),
    "根": ("count:根", 1.0, "根"),
    "块": ("count:块", 1.0, "块"),
    "项": ("count:项", 1.0, "项"),
    "倍": ("count:倍", 1.0, "倍"),
    "只": ("count:只", 1.0, "只"),
    "套": ("count:套", 1.0, "套"),
    "组": ("count:组", 1.0, "组"),
    "位": ("count:位", 1.0, "位"),
    "层": ("count:层", 1.0, "层"),
    "张": ("count:张", 1.0, "张"),
    "份": ("count:份", 1.0, "份"),
    "人": ("count:人", 1.0, "人"),
    "次": ("count:次", 1.0, "次"),
    "颗": ("count:颗", 1.0, "颗"),
}
_CF_COUNTS: dict[str, int] = {}
for _unit_key in _UNIT_TABLE:
    _CF_COUNTS[_unit_key.casefold()] = _CF_COUNTS.get(_unit_key.casefold(), 0) + 1
_SAFE_CASEFOLD_UNITS: dict[str, str] = {
    k.casefold(): k for k in _UNIT_TABLE if _CF_COUNTS.get(k.casefold()) == 1
}
for _lower, _canon in {
    "kb": "KB", "mb": "MB", "gb": "GB", "tb": "TB", "pb": "PB",
    "kib": "KiB", "mib": "MiB", "gib": "GiB", "tib": "TiB", "pib": "PiB",
    "gbps": "Gbps", "mbps": "Mbps", "tbps": "Tbps", "kbps": "kbps",
    "hz": "Hz", "khz": "kHz", "ghz": "GHz",
    "kw": "kW", "w": "W", "v": "V", "kv": "kV",
    "db": "dB", "iops": "IOPS", "qps": "QPS",
}.items():
    _SAFE_CASEFOLD_UNITS.setdefault(_lower, _canon)
_UNIT_ALTS = "|".join(
    re.escape(u) for u in sorted(set(_UNIT_TABLE) | set(_SAFE_CASEFOLD_UNITS), key=len, reverse=True)
)
_QUANTITY_RE = re.compile(
    rf"(?<![A-Za-z0-9_.])(?P<num>[-+]?\d+(?:\.\d+)?)\s*(?P<unit>{_UNIT_ALTS})(?![A-Za-z0-9_])"
)
_CLAUSE_BOUNDARY_CHARS = "，,；;。！？!?\n\r/／|｜"
_UNIT_SLASH_RE = re.compile(r"(?:[A-Za-z]|次|个|条|项|路|台|套|人|份|张|只|颗|块|层|对|芯|核|根|位|倍|组)[/／][sS秒]")
_METRIC_ALIASES: tuple[tuple[str, str], ...] = tuple(sorted({
    "内存容量": "memory", "系统内存": "memory", "运行内存": "memory", "内存": "memory", "memory": "memory",
    "硬盘容量": "disk", "磁盘容量": "disk", "硬盘": "disk", "磁盘": "disk", "disk": "disk",
    "存储容量": "storage", "存储空间": "storage", "存储": "storage", "容量": "storage", "storage": "storage", "capacity": "storage",
    "交换容量": "throughput", "背板带宽": "throughput", "吞吐量": "throughput", "吞吐": "throughput", "带宽": "throughput", "throughput": "throughput",
    "时延": "latency", "延迟": "latency", "延时": "latency", "latency": "latency",
    "功耗": "power", "功率": "power", "power": "power",
    "端口数量": "ports", "端口数": "ports", "端口": "ports", "网口": "ports", "电口": "ports", "光口": "ports", "接口": "ports", "ports": "ports", "port": "ports",
    "质保期": "warranty", "质保": "warranty", "保修": "warranty", "维保": "warranty", "warranty": "warranty",
    "频率": "frequency", "主频": "frequency", "frequency": "frequency",
    "温度": "temperature", "temperature": "temperature",
    "并发连接数": "concurrency", "并发连接": "concurrency", "并发": "concurrency", "concurrency": "concurrency",
    "新建连接数": "cps", "新建连接": "cps", "MTBF": "mtbf", "mtbf": "mtbf",
    "尺寸": "dimension", "重量": "weight", "寿命": "lifetime", "电池": "battery", "续航": "battery",
}.items(), key=lambda item: (-len(item[0]), item[0])))
_PLAIN = {
    "u": "U", "℃": "℃", "c": "℃", "db": "dB", "db(a)": "dB", "iops": "IOPS", "qps": "QPS",
    "年": "年", "月": "月", "日": "日", "天": "日",
}
_NUM_RE = _QUANTITY_RE


def _resolve_unit(raw_unit: str) -> tuple[str, float, str] | None:
    key = str(raw_unit or "").strip()
    if key in _UNIT_TABLE:
        return _UNIT_TABLE[key]
    canonical_key = _SAFE_CASEFOLD_UNITS.get(key.casefold())
    if canonical_key is not None:
        return _UNIT_TABLE[canonical_key]
    return None


def _clause_bounds(raw: str, start: int, end: int) -> tuple[int, int]:
    left = -1
    for ch in _CLAUSE_BOUNDARY_CHARS:
        pos = start
        while True:
            idx = raw.rfind(ch, 0, pos)
            if idx < 0:
                break
            if ch in "/／" and idx > 0 and _UNIT_SLASH_RE.match(raw, idx - 1):
                pos = idx
                continue
            left = max(left, idx)
            break
    right = len(raw)
    for ch in _CLAUSE_BOUNDARY_CHARS:
        pos = end
        while True:
            idx = raw.find(ch, pos)
            if idx < 0:
                break
            if ch in "/／" and idx > 0 and _UNIT_SLASH_RE.match(raw, idx - 1):
                pos = idx + 1
                continue
            right = min(right, idx)
            break
    return left + 1, right


def _metric_for_span(raw: str, cstart: int, cend: int, start: int, end: int) -> tuple[str, str]:
    wstart, wend = max(cstart, start - 28), min(cend, end + 28)
    window = raw[wstart:wend]
    rel_start, rel_end = start - wstart, end - wstart
    best: tuple[int, int, int, int, str, str] | None = None
    for alias, canonical in _METRIC_ALIASES:
        if alias.isascii():
            pattern = re.compile(rf"(?<![A-Za-z]){re.escape(alias)}(?![A-Za-z])", re.I)
        else:
            pattern = re.compile(re.escape(alias))
        for match in pattern.finditer(window):
            a, b = match.start(), match.end()
            if a < rel_end and b > rel_start:
                continue
            if b <= rel_start:
                dist, side = rel_start - b, 0
            else:
                dist, side = a - rel_end, 1
            if dist > 24:
                continue
            cand = (dist, side, -len(alias), a)
            if best is None or cand < best[:4]:
                best = (*cand, alias, canonical)
    if best is not None:
        return str(best[5]), str(best[4])
    return "", ""


def _claim_operator(prefix: str, suffix: str) -> str:
    pre = str(prefix or "")[-24:]
    if re.search(r"不超过|不高于|不大于|至多|最多|小于等于|≤|<=|以内|以下|上限|最高", pre):
        return "<="
    if re.search(r"不低于|不少于|不小于|至少|大于等于|≥|>=|以上|下限|最低", pre):
        return ">="
    if re.search(r"小于|低于|<", pre):
        return "<"
    if re.search(r"大于|超过|高于|>", pre):
        return ">"
    tail = str(suffix or "")[:12]
    if re.match(r"\s*(?:以上|及以上|或以上)", tail):
        return ">="
    if re.match(r"\s*(?:以下|及以下|或以下|以内)", tail):
        return "<="
    return "="


def extract_quantity_claims(text: Any) -> list[dict[str, Any]]:
    """Extract metric-bound quantity claims with explicit unit/operator/direction semantics."""
    raw = str(text or "")
    if not raw:
        return []
    claims: list[dict[str, Any]] = []
    for match in _QUANTITY_RE.finditer(raw):
        unit_key = str(match.group("unit") or "")
        resolved = _resolve_unit(unit_key)
        if resolved is None:
            continue
        family, factor, canonical_unit = resolved
        try:
            raw_value = float(str(match.group("num")).replace("+", ""))
        except ValueError:
            continue
        start, end = match.span()
        cstart, cend = _clause_bounds(raw, start, end)
        metric, metric_label = _metric_for_span(raw, cstart, cend, start, end)
        op = _claim_operator(raw[cstart:start], raw[end:cend])
        claims.append({
            "value": raw_value * factor,
            "raw_value": raw_value,
            "unit": canonical_unit,
            "raw_unit": unit_key,
            "family": family,
            "op": op,
            "raw": match.group(0).strip(),
            "display": match.group(0).strip(),
            "metric": metric,
            "metric_label": metric_label,
            "start": start,
            "end": end,
        })
    return claims


def _same_unit_compatible(left: dict[str, Any], right: dict[str, Any]) -> bool:
    if left["family"] != right["family"]:
        return False
    if left["family"].startswith(("count:", "plain")):
        return left["unit"] == right["unit"]
    return True


def _value_close(left: float, right: float) -> bool:
    return abs(left - right) <= max(1e-9, max(abs(left), abs(right)) * 1e-9)


def claim_supported_by_evidence(claim: dict[str, Any], evidence: dict[str, Any]) -> bool:
    """Return True only when the evidence fact provably supports the claimed exact/bounded value."""
    if not _same_unit_compatible(claim, evidence):
        return False
    cval, c_op = float(claim["value"]), str(claim["op"] or "=")
    eval_, e_op = float(evidence["value"]), str(evidence["op"] or "=")
    if c_op == "=":
        return e_op == "=" and _value_close(cval, eval_)
    if c_op == ">=":
        return e_op in {"=", ">=", ">"} and eval_ >= cval - max(1e-9, abs(cval) * 1e-9)
    if c_op == ">":
        if e_op == "=":
            return eval_ > cval + max(1e-9, abs(cval) * 1e-9)
        if e_op == ">":
            return eval_ >= cval - max(1e-9, abs(cval) * 1e-9)
        if e_op == ">=":
            return eval_ > cval + max(1e-9, abs(cval) * 1e-9)
        return False
    if c_op == "<=":
        return e_op in {"=", "<=", "<"} and eval_ <= cval + max(1e-9, abs(cval) * 1e-9)
    if c_op == "<":
        if e_op == "=":
            return eval_ < cval - max(1e-9, abs(cval) * 1e-9)
        if e_op == "<":
            return eval_ <= cval + max(1e-9, abs(cval) * 1e-9)
        if e_op == "<=":
            return eval_ < cval - max(1e-9, abs(cval) * 1e-9)
        return False
    return False


def match_claim_to_evidence(claim: dict[str, Any], evidence_claims: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """Match by metric first; missing metric evidence is unknown (never silently skipped as supported)."""
    metric = str(claim.get("metric") or "")
    if metric:
        pool = [ev for ev in evidence_claims if str(ev.get("metric") or "") == metric]
    else:
        pool = list(evidence_claims)
    if not pool:
        return "missing_metric", []
    same_family = [ev for ev in pool if _same_unit_compatible(claim, ev)]
    if not same_family:
        return "unit_mismatch", pool
    if any(claim_supported_by_evidence(claim, ev) for ev in same_family):
        return "supported", same_family
    return "unsupported", same_family


def _format_claim(claim: dict[str, Any]) -> str:
    label = str(claim.get("metric_label") or "")
    raw = str(claim.get("display") or claim.get("raw") or "")
    return f"{label} {raw}".strip() if label else raw


def assess_text_claims(response_text: Any, evidence_texts: list[Any]) -> dict[str, Any]:
    """Compare all numeric claims in response against provided evidence texts; returns plain Chinese feedback."""
    claims = extract_quantity_claims(response_text)
    if not claims:
        return {"ok": True, "code": "none", "reason": "", "user_message": "", "claim": None, "evidence": []}
    evidence_claims = [ev for text in evidence_texts for ev in extract_quantity_claims(text)]
    for claim in claims:
        status, matched = match_claim_to_evidence(claim, evidence_claims)
        if status == "supported":
            continue
        claim_disp = _format_claim(claim)
        metric_label = str(claim.get("metric_label") or claim.get("metric") or "")
        ev_disp = "、".join(list(dict.fromkeys(_format_claim(ev) for ev in matched))[:4])
        if status == "missing_metric":
            if metric_label:
                user_message = (
                    f"你填写的应答数值（{claim_disp}）在命中的原厂资料页证据中没有找到同一指标“{metric_label}”的数值依据，"
                    "不能标为已举证；请补充该指标对应的原厂证明页后重新生成。"
                )
                reason = f"应答数值 {claim_disp} 缺少同一指标（{metric_label}）的原厂证据支持"
            else:
                user_message = (
                    f"你填写的应答数值（{claim_disp}）在所引原厂资料页证据中没有找到可对应的指标数值依据，"
                    "不能标为已举证；请补充包含该指标数值的原厂证明页后重新生成。"
                )
                reason = f"应答数值 {claim_disp} 在命中证据中缺少对应指标数值"
        elif status == "unit_mismatch":
            user_message = (
                f"你填写的应答数值（{claim_disp}）与所引原厂资料页证据（{ev_disp or '无同量纲数值'}）的计量单位或指标量纲不一致，"
                "不能作为满足依据，本次暂不作已举证；请按原厂资料原文核对数值与单位换算后重新生成。"
            )
            reason = f"应答数值 {claim_disp} 与证据数值 {ev_disp} 单位或量纲不一致"
        else:
            user_message = (
                f"你填写的应答数值（{claim_disp}）与所引原厂资料页证据中的数值（{ev_disp}）不一致，"
                "或证据只给出了区间、上限或下限而不足以证明你填写的精确值，不能作为满足依据，本次暂不作已举证；"
                "请按原厂资料原文修正应答，或补充能直接证明该数值的原厂证明后重新生成。"
            )
            reason = f"应答数值 {claim_disp} 与证据数值 {ev_disp} 冲突或证据不足以证明该数值"
        return {
            "ok": False, "code": status, "reason": reason, "user_message": user_message,
            "claim": claim, "evidence": matched,
        }
    return {"ok": True, "code": "supported", "reason": "", "user_message": "", "claim": None, "evidence": []}


# Unified model candidate extraction (was duplicated in proof_book and import_edited)
_BARE_MODEL_RE = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z]{2,6}[-_]?\d{3,}[A-Za-z0-9]*)(?![A-Za-z0-9_])")
_LABEL_MODEL_RE = re.compile(r"(?:产品型号|设备型号|规格型号|型号|model)\s*[:：为]?\s*([A-Za-z0-9][A-Za-z0-9._\-]{1,30})", re.I)
_STD_PREFIXES = frozenset({"gb", "gbt", "iso", "iec", "ieee", "itu", "rfc", "ansi"})


def normalize_model_code(text: Any) -> str:
    return re.sub(r"[\s\-_()（）]+", "", str(text or "")).casefold()


def extract_model_pairs(text: Any) -> list[tuple[str, str]]:
    raw = str(text or "")
    raw_tokens = [m.group(1) for m in _LABEL_MODEL_RE.finditer(raw)]
    raw_tokens += [m.group(1) for m in _BARE_MODEL_RE.finditer(raw)]
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for tok in raw_tokens:
        letters = re.match(r"[A-Za-z]+", tok)
        if letters and letters.group(0).casefold() in _STD_PREFIXES:
            continue
        code = normalize_model_code(tok)
        if code and code not in seen:
            seen.add(code)
            out.append((tok, code))
    return out


def extract_model_codes(text: Any) -> set[str]:
    return {code for _disp, code in extract_model_pairs(text)}


def normalize_quantity(text: Any, unit: str | None = None) -> NormalizedQuantity:
    raw = str(text or "").strip()
    if raw == "7×24" or raw.lower() in {"7x24", "7*24"}:
        return NormalizedQuantity(24.0, "7×24", "availability", raw)
    if raw == "5×8" or raw.lower() in {"5x8", "5*8"}:
        return NormalizedQuantity(8.0, "5×8", "availability", raw)
    if unit is not None and str(unit).strip():
        match = re.search(r"[-+]?\d+(?:\.\d+)?", raw)
        if not match:
            raise ValueError("NO_QUANTITY")
        number = float(match.group(0).replace("+", ""))
        resolved = _resolve_unit(str(unit).strip())
        if resolved is None:
            token = str(unit).strip()
            return NormalizedQuantity(number, _PLAIN.get(token.casefold(), token), "plain", raw)
        family, factor, canonical_unit = resolved
        return NormalizedQuantity(number * factor, canonical_unit, family, raw)
    claims = extract_quantity_claims(raw)
    if claims:
        first = claims[0]
        return NormalizedQuantity(float(first["value"]), str(first["unit"]), str(first["family"]), raw)
    match = re.search(r"[-+]?\d+(?:\.\d+)?", raw)
    if not match:
        raise ValueError("NO_QUANTITY")
    return NormalizedQuantity(float(match.group(0).replace("+", "")), "", "plain", raw)


def _extract_constraint(text: Any) -> tuple[str, Any]:
    raw = str(text or "").strip()
    if m := re.search(r"[（(]\s*([0-9.]+)\s*[，,~至\-]\s*([0-9.]+)\s*[）)]", raw):
        return "range", (float(m.group(1)), float(m.group(2)))
    if raw.startswith("[") and raw.endswith("]"):
        parts = re.findall(r"-?\d+(?:\.\d+)?", raw)
        if len(parts) >= 2:
            return "range", (float(parts[0]), float(parts[1]))
    if any(tok in raw for tok in ("不少于", "不低于", "不小于", "至少", "≥", ">=", "大于等于")):
        return ">=", raw
    if any(tok in raw for tok in ("不超过", "不高于", "不大于", "至多", "≤", "<=", "小于等于")):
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
                satisfied=ok, comparator="range", required_value=lo, actual_value=norm_actual.value,
                unit=norm_actual.unit, family=norm_actual.family, code=None if ok else "CALIBRATION_MATH_FAIL",
            )
        req_claims = extract_quantity_claims(str(req_clean))
        act_claims = extract_quantity_claims(str(actual))
        if req_claims and act_claims:
            req_claim = dict(req_claims[0])
            req_claim["op"] = {"==": "=", ">=": ">=", ">": ">", "<=": "<=", "<": "<"}.get(op, op)
            act_claim = act_claims[0]
            same_family = _same_unit_compatible(req_claim, act_claim)
            ok = same_family and claim_supported_by_evidence(req_claim, act_claim)
            return _Result(
                satisfied=bool(ok), comparator=str(req_claim["op"]),
                required_value=float(req_claim["value"]), actual_value=float(act_claim["value"]),
                unit=str(req_claim["unit"]), family=str(req_claim["family"]),
                code=None if ok else ("CALIBRATION_UNIT_MISMATCH" if not same_family else "CALIBRATION_MATH_FAIL"),
            )
        req = normalize_quantity(str(req_clean))
        act = normalize_quantity(str(actual))
        if req.family != act.family or (req.family == "plain" and req.unit != act.unit):
            return _Result(
                satisfied=False, comparator=op, required_value=req.value, actual_value=act.value,
                unit=req.unit, family=req.family, code="CALIBRATION_UNIT_MISMATCH",
            )
        a, b = act.value, req.value
        ok = {">=": a >= b, "<=": a <= b, ">": a > b, "<": a < b, "==": abs(a - b) <= max(1e-9, abs(b) * 1e-9)}.get(op, False)
        return _Result(
            satisfied=bool(ok), comparator=op, required_value=b, actual_value=a,
            unit=req.unit, family=req.family, code=None if ok else "CALIBRATION_MATH_FAIL",
        )
    except ValueError:
        return _Result(
            satisfied=False, comparator="unknown", required_value=None, actual_value=None,
            unit="", family="", code="CALIBRATION_UNIT_MISMATCH",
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
