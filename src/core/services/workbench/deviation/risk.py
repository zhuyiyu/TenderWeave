from __future__ import annotations
import re
import unicodedata
from datetime import datetime
from typing import Any, cast
from core.models import Scope
from core.services.workbench.common import LEVELS

"""V1.2 deviation SQL projection, row lifecycle and review workflow."""


_RANK = {level: index for index, level in enumerate(LEVELS)}
_FLAG_VERDICT = {
    "none": "no_deviation",
    "positive": "positive",
    "negative": "negative",
    "pending_evidence": "needs_review",
}
_VERDICT_FLAG = {
    "no_deviation": "none",
    "positive": "positive",
    "negative": "negative",
    "needs_review": "pending_evidence",
    "unfilled": None,
}
_FILTER_KEYS = ("level", "readiness", "owner", "verdict", "search", "include_deleted")
_DRAFT_BATCH_SIZE = 8
_DRAFT_BATCH_CHARS = 12_000
_DRAFT_WORKERS = 3
_DRAFT_BUDGET_SECONDS = 600.0
_DRAFT_GRACE_SECONDS = 30.0
_DRAFT_BATCH_TIMEOUT_SECONDS = 90.0


def _attr(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def json_dumps(value: Any) -> str:
    import json

    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _has_col(row: Any, name: str) -> bool:
    try:
        row[name]
        return True
    except (KeyError, IndexError, TypeError):
        return False


def _norm(value: str) -> str:
    return unicodedata.normalize("NFKC", value or "").casefold().strip()


_BANNED_RESPONSE_RE = re.compile(r"我方将|本项目将|我们将|拟提供|可满足|我方承诺")
_COMPARE_RE = re.compile(r"大于等于|小于等于|不低于|不少于|不大于|不超过|≥|≤|>=|<=")
_QUANT_PREFIX = r"(?:(?:[≥≤<>]=?|不少于|不低于|不超过|至少)\s*)?"
_QUANT_NUM = r"\d+(?:\.\d+)?"
_QUANT_ASCII_UNITS = r"Tbps|Gbps|Mbps|TB|GB|MB|km|ms|Hz|dB|m|s|W|V|U"
_QUANT_CJK_SYM_UNITS = r"万元|小时|分钟|%|‰|℃|年|月|日|天|周|台|套|个|项|人|次|元"
_QUANT_TOKEN = re.compile(
    rf"(?<![A-Za-z0-9.]){_QUANT_PREFIX}{_QUANT_NUM}\s*(?:{_QUANT_ASCII_UNITS})(?![A-Za-z0-9])"
    rf"|(?<![A-Za-z0-9.]){_QUANT_PREFIX}{_QUANT_NUM}\s*(?:{_QUANT_CJK_SYM_UNITS})"
    rf"|(?:[≥≤<>]=?|不少于|不低于|不超过|至少)\s*{_QUANT_NUM}"
)


_NUM_SPAN_RE = re.compile(
    r"(?<![A-Za-z0-9_])\d+(?:\.\d+)?(?:\s*(?:%|Gbps|Mbps|Tbps|GB|TB|PB|IOPS|Mpps|ms|μs|U|W|"
    r"vCPU|核|口|端口|台|套|路|节点|年|个月|天|小时|分钟))?"
)


def _sanitize_pipe_artifacts(text: Any) -> str:
    value = str(text or "")
    if "|" not in value:
        return value
    value = value.strip().strip("|").strip()
    value = re.sub(r"\s*\|\s*", "；", value)
    value = re.sub(r"；{2,}", "；", value)
    return value.strip("； ")


_COMPARE_SYMBOL_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"大于等于"), "不少于"),
    (re.compile(r"小于等于"), "不超过"),
    (re.compile(r"≥\s*|>=\s*"), "不少于"),
    (re.compile(r"≤\s*|<=\s*"), "不超过"),
    (re.compile(r"(?<![A-Za-z0-9/=\-])>\s*(?=\d)"), "大于"),
    (re.compile(r"(?<![A-Za-z0-9/=\-])<\s*(?=\d)"), "小于"),
)


def _replace_comparators_zh(text: str) -> str:
    """Replace math comparators with semantically equivalent Chinese phrases."""
    value = str(text or "")
    for pattern, replacement in _COMPARE_SYMBOL_REPLACEMENTS:
        value = pattern.sub(replacement, value)
    # Collapse accidental duplicates such as "不少于不少于"
    value = re.sub(r"(不少于|不低于|不超过|不大于|大于|小于)\1+", r"\1", value)
    value = re.sub(r"(不少于|不低于)\s*(?:不少于|不低于)", r"\1", value)
    value = re.sub(r"(不超过|不大于)\s*(?:不超过|不大于)", r"\1", value)
    return value


def _strip_response_style(text: Any) -> str:
    value = str(text or "").strip()
    value = _BANNED_RESPONSE_RE.sub(lambda m: "满足" if m.group(0) == "可满足" else "", value)
    value = _replace_comparators_zh(value)
    value = re.sub(r"\s+", " ", value).strip("，,;； ")
    return value


def _clean_draft_response(value: str) -> str:
    text = _strip_response_style(_sanitize_pipe_artifacts(value))
    text = text.replace("待补充证据", "")
    text = re.sub(r"[（(]\s*[）)]|\(\s*\)", "", text)
    text = re.sub(r"\s+", " ", text).strip("，,;； ")
    text = re.sub(r"^(?:完全)?响应(?:招标)?技术要求\s*[：:，,]\s*", "", text)
    text = re.sub(r"^(?:提供)\s*[：:，,]\s*", "", text)
    text = re.sub(r"^(?:[,，]\s*\d+\s*[/／]?\s*)+", "", text)
    text = re.sub(r"(?:[,，]\s*\d+){1,2}\s*$", "", text).strip()
    text = re.sub(r"[,，]\s*$", "", text).strip()
    return text


def _fallback_declarative_response(quote: str) -> str:
    value = _strip_response_style(_sanitize_pipe_artifacts(quote))
    value = re.sub(r"^(?:★|▲|#|＃)\s*", "", value)
    value = re.sub(r"^(?:\d+(?:\.\d+)*|[一二三四五六七八九十]+[、.])\s*", "", value)
    value = re.sub(r"^(?:须|应|应当|需|要求)?\s*(?:提供|具备|支持|满足)?\s*", "", value).strip()
    if not value:
        value = "满足招标文件要求"
    return value[:500]


def _build_rich_spans(
    text: str,
    *,
    quote: str = "",
    verified_specs: dict[str, Any] | None = None,
    asset_id: str | None = None,
    vendor_id: str | None = None,
) -> list[dict[str, Any]]:
    raw = str(text or "")
    if not raw:
        return []
    verified_values: list[str] = []
    for value in (verified_specs or {}).values():
        if isinstance(value, (dict, list)):
            for item in value.values() if isinstance(value, dict) else value:
                if str(item).strip():
                    verified_values.append(_norm(str(item)))
        elif str(value).strip():
            verified_values.append(_norm(str(value)))
    quote_norm = _norm(quote)
    spans: list[dict[str, Any]] = []
    cursor = 0
    for match in _NUM_SPAN_RE.finditer(raw):
        start, end = match.span()
        if start > cursor:
            spans.append(
                {
                    "text": raw[cursor:start],
                    "color": "black",
                    "source": "declarative_text",
                    "asset_id": None,
                    "vendor_id": None,
                }
            )
        token = match.group(0)
        token_norm = _norm(token)
        num_match = re.match(r"\d+(?:\.\d+)?", token_norm)
        num_norm = _norm(num_match.group(0)) if num_match is not None else token_norm
        is_verified = bool(
            verified_values
            and any(token_norm and (token_norm in val or num_norm == val or num_norm in val) for val in verified_values)
        )
        if is_verified:
            spans.append(
                {
                    "text": token,
                    "color": "black",
                    "source": "vendor_verified",
                    "asset_id": asset_id,
                    "vendor_id": vendor_id,
                }
            )
        elif (quote_norm and num_norm in quote_norm and not verified_values) or verified_values:
            spans.append(
                {
                    "text": token,
                    "color": "red",
                    "source": "tender_unverified_numeric",
                    "asset_id": None,
                    "vendor_id": None,
                }
            )
        else:
            spans.append(
                {"text": token, "color": "black", "source": "declarative_text", "asset_id": None, "vendor_id": None}
            )
        cursor = end
    if cursor < len(raw):
        spans.append(
            {"text": raw[cursor:], "color": "black", "source": "declarative_text", "asset_id": None, "vendor_id": None}
        )
    merged: list[dict[str, Any]] = []
    for span in spans:
        if not span["text"]:
            continue
        if (
            merged
            and merged[-1]["color"] == span["color"]
            and merged[-1]["source"] == span["source"]
            and merged[-1]["asset_id"] == span["asset_id"]
            and merged[-1]["vendor_id"] == span["vendor_id"]
        ):
            merged[-1]["text"] += span["text"]
        else:
            merged.append(dict(span))
    if not merged:
        merged = [{"text": raw, "color": "black", "source": "declarative_text", "asset_id": None, "vendor_id": None}]
    if "".join(item["text"] for item in merged) != raw:
        return [{"text": raw, "color": "black", "source": "declarative_text", "asset_id": None, "vendor_id": None}]
    return merged


_COMMON_IMPORT_HEADERS = {
    "序号",
    "项次",
    "编号",
    "条款号",
    "章节",
    "路径",
    "名称",
    "项目",
    "项目名称",
    "参数名称",
    "偏离",
    "偏差",
    "偏离情况",
    "偏差说明",
    "偏离表",
    "说明",
    "备注",
    "单位",
    "数量",
    "型号",
    "品牌",
}


def _import_column_roles(
    cells: list[str], *, allow_partial_header: bool = False
) -> tuple[int | None, int | None, bool]:
    requirement_labels = {"招标要求", "招标条款", "招标技术要求", "采购要求", "采购需求", "技术要求", "招标参数"}
    response_labels = {"我方应答", "原厂应答", "厂商应答", "投标应答", "应答内容", "响应内容", "技术响应", "投标响应"}
    normalized = [re.sub(r"\s+", "", _norm(cell)) for cell in cells]
    requirements = [index for index, value in enumerate(normalized, 1) if value in requirement_labels]
    responses = [index for index, value in enumerate(normalized, 1) if value in response_labels]
    if len(requirements) == 1 and len(responses) == 1 and requirements[0] != responses[0]:
        return requirements[0], responses[0], True
    non_empty = [value for value in normalized if value]
    partial_header = (
        allow_partial_header
        and len(non_empty) >= 2
        and len(requirements) <= 1
        and len(responses) <= 1
        and (len(requirements) + len(responses) == 1)
        and all(
            value in requirement_labels or value in response_labels or value in _COMMON_IMPORT_HEADERS
            for value in non_empty
        )
    )
    return None, None, partial_header


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _match_status(value: Any) -> str:
    text = _norm(str(value or ""))
    if any(word in text for word in ("缩水", "shrinkage")):
        return "shrinkage"
    if any(word in text for word in ("负偏离", "不满足", "negative")):
        return "negative_deviation"
    if any(word in text for word in ("部分", "partial")):
        return "partial"
    if any(word in text for word in ("未匹配", "unmatched")):
        return "unmatched"
    if any(word in text for word in ("一致", "无偏离", "匹配", "exact")):
        return "exact_match"
    return "unmatched"


_CONDITION_RE = re.compile(
    r"(?<![\d.])(\d+(?:\.\d+)?)\s*(?:个)?\s*"
    r"(万兆光口|万兆电口|千兆光口|千兆电口|百兆光口|百兆电口|万兆端口|千兆端口|万兆口|千兆口|"
    r"光口|电口|网口|端口|Gbps|Mbps|Tbps|GB|TB|MB|KB|年|个月|天|小时|分钟|%|台|套|个|"
    r"路|核|颗|块|张|份|人|次|口|W|V|A|米|m)",
    re.I,
)


def _condition_unit(raw: str) -> str:
    value = str(raw or "").strip().casefold()
    return {
        "gb": "gb",
        "tb": "tb",
        "mb": "mb",
        "kb": "kb",
        "gbps": "gbps",
        "mbps": "mbps",
        "tbps": "tbps",
        "个": "个",
        "台": "台",
        "套": "套",
        "年": "年",
        "个月": "个月",
        "天": "天",
        "小时": "小时",
        "分钟": "分钟",
        "%": "%",
        "路": "路",
        "核": "核",
        "颗": "颗",
        "块": "块",
        "张": "张",
        "份": "份",
        "人": "人",
        "次": "次",
        "口": "口",
        "光口": "光口",
        "电口": "电口",
        "网口": "网口",
        "端口": "端口",
        "万兆口": "万兆口",
        "千兆口": "千兆口",
        "万兆端口": "万兆端口",
        "千兆端口": "千兆端口",
        "万兆光口": "万兆光口",
        "万兆电口": "万兆电口",
        "千兆光口": "千兆光口",
        "千兆电口": "千兆电口",
        "百兆光口": "百兆光口",
        "百兆电口": "百兆电口",
        "w": "w",
        "v": "v",
        "a": "a",
        "米": "米",
        "m": "m",
    }.get(value, value)


def _quantified_conditions(text: str) -> list[tuple[float, str]]:
    conditions: list[tuple[float, str]] = []
    for match in _CONDITION_RE.finditer(str(text or "")):
        try:
            conditions.append((float(match.group(1)), _condition_unit(match.group(2))))
        except (TypeError, ValueError):
            continue
    return conditions


def _missing_requirement_conditions(requirement_text: str, observed_values: list[str]) -> list[tuple[float, str]]:
    """Return requirement conditions not covered by an adequate observed fact.

    Every quantified condition must be present with the same normalized unit
    and an observed value at least as high as the requirement.  A single
    matching number (for example 80GB) never makes 4光口 pass.
    """
    required = _quantified_conditions(requirement_text)
    observed = [item for value in observed_values for item in _quantified_conditions(value)]
    if not required:
        return []
    observed_max: dict[str, float] = {}
    for value, unit in observed:
        observed_max[unit] = max(observed_max.get(unit, value), value)
    missing: list[tuple[float, str]] = []
    for value, unit in required:
        if unit not in observed_max or observed_max[unit] < value:
            missing.append((value, unit))
    return missing


_UPPER_BOUND_PREFIX_RE = re.compile(
    r"(?:不超过|不大于|不高于|小于等于|(?<!不)小于|(?<!不)低于|最多|至多|上限(?:为|是|[:：])?|最大(?:为|是|功耗为|值为|[:：])?|<=|≤)\s*$"
)
_LOWER_BOUND_PREFIX_RE = re.compile(
    r"(?:不少于|不低于|不小于|大于等于|(?<!不)大于|(?<!不)高于|至少|起(?:步|配)?|最低(?:为|是|功耗为|值为|[:：])?|下限(?:为|是|[:：])?|>=|≥)\s*$"
)
_UPPER_BOUND_SUFFIX_RE = re.compile(r"^\s*(?:以下|及以下|或以下|以内|之内)")
_LOWER_BOUND_SUFFIX_RE = re.compile(r"^\s*(?:以上|及以上|或以上)")
_SCOPE_ZHENGJI_RE = re.compile(r"(?:整机|集群|总计|合计)$")
_SCOPE_DANJI_RE = re.compile(r"(?:单机|单台|单节点|单控|单板|单卡)$")
_SCOPED_METRICS = frozenset({"可用容量", "原始容量", "总容量", "存储容量", "内存", "硬盘容量"})
_GBE_UNIT_RE = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*(?:个)?\s*(gbe)\b", re.I)
_BARE_GT_UNIT_RE = re.compile(r"(?<![\d.a-zA-Z])(\d+(?:\.\d+)?)\s*(g|t)(?![a-zA-Z0-9])", re.I)
_CLAUSE_SPLIT_RE = re.compile(r"[，,；;。！？!?\n\r、]+")
_METRIC_ALIASES: tuple[tuple[str, str], ...] = (
    ("实际可用容量", "可用容量"),
    ("有效存储容量", "可用容量"),
    ("可用存储容量", "可用容量"),
    ("可用容量", "可用容量"),
    ("有效容量", "可用容量"),
    ("净容量", "可用容量"),
    ("实际容量", "可用容量"),
    ("可用空间", "可用容量"),
    ("有效空间", "可用容量"),
    ("原始容量", "原始容量"),
    ("裸容量", "原始容量"),
    ("毛容量", "原始容量"),
    ("物理容量", "原始容量"),
    ("标称容量", "原始容量"),
    ("总容量", "总容量"),
    ("存储容量", "存储容量"),
    ("有效吞吐量", "有效吞吐"),
    ("有效吞吐", "有效吞吐"),
    ("实际吞吐量", "有效吞吐"),
    ("实际吞吐", "有效吞吐"),
    ("可用吞吐量", "有效吞吐"),
    ("可用吞吐", "有效吞吐"),
    ("应用层吞吐量", "有效吞吐"),
    ("应用层吞吐", "有效吞吐"),
    ("整机吞吐量", "整机吞吐"),
    ("整机吞吐", "整机吞吐"),
    ("背板吞吐量", "整机吞吐"),
    ("背板吞吐", "整机吞吐"),
    ("理论吞吐量", "整机吞吐"),
    ("理论吞吐", "整机吞吐"),
    ("总吞吐量", "整机吞吐"),
    ("总吞吐", "整机吞吐"),
    ("交换容量", "交换容量"),
    ("背板带宽", "背板带宽"),
    ("业务带宽", "业务带宽"),
    ("有效带宽", "有效带宽"),
    ("吞吐量", "吞吐量"),
    ("吞吐", "吞吐量"),
    ("带宽", "带宽"),
    ("最大并发连接数", "并发连接"),
    ("并发连接数", "并发连接"),
    ("并发连接", "并发连接"),
    ("最大并发数", "并发连接"),
    ("每秒新建连接数", "新建连接"),
    ("新建连接数", "新建连接"),
    ("新建连接", "新建连接"),
    ("显存容量", "显存"),
    ("显存", "显存"),
    ("系统内存", "内存"),
    ("运行内存", "内存"),
    ("内存容量", "内存"),
    ("内存", "内存"),
    ("缓存容量", "缓存"),
    ("高速缓存", "缓存"),
    ("缓存", "缓存"),
    ("硬盘容量", "硬盘容量"),
    ("磁盘容量", "硬盘容量"),
    ("免费质保期", "质保期"),
    ("原厂质保期", "质保期"),
    ("免费维保期", "质保期"),
    ("原厂维保期", "质保期"),
    ("质保期", "质保期"),
    ("保修期", "质保期"),
    ("维保期", "质保期"),
    ("免费质保", "质保期"),
    ("质保", "质保期"),
    ("维保", "质保期"),
    ("保修", "质保期"),
    ("备件期", "备件期"),
    ("备品备件期", "备件期"),
    ("供货期", "供货期"),
    ("交付期", "供货期"),
    ("续保期", "续保期"),
    ("响应时间", "响应时间"),
    ("最大功耗", "功耗"),
    ("满载功耗", "功耗"),
    ("整机功耗", "功耗"),
    ("额定功耗", "功耗"),
    ("典型功耗", "功耗"),
    ("功耗", "功耗"),
    ("功率", "功率"),
)
_METRIC_TAIL_STRIP_RE = re.compile(
    r"(?:不超过|不大于|不高于|小于等于|小于|低于|至少|不少于|不低于|不小于|"
    r"大于等于|大于|高于|最多|至多|上限|最低|最高|大约|约为?|达到|达|提供|具备|"
    r"支持|配置|配|具有|满足|包含|含有|含|采用|要求|应|须|需|要|为|是|"
    r"且|并|和|与|及|或|的|[:：=＝≥≤><~～\s])+$"
)
_METRIC_HEAD_STRIP_RE = re.compile(
    r"^(?:且|并|和|与|及|或|的|本次|本项目|项目|投标人|厂商|原厂|我方|乙方|"
    r"设备|系统|产品|节点|硬件|软件|服务|参数|指标|要求|应|须|需|要|实际|实配|"
    r"提供|具备|支持|配置|配|具有|达到|满足|包含|含有|含|采用|不小于|不低于|不少于|"
    r"至少|不超过|不大于|不高于|[:：=＝≥≤><~～\s])+"
)
_METRIC_AFTER_STOP_RE = re.compile(r"[和与及且并或，,；;。！？!?\n\r]|(?:支持|具备|满足|提供|不超过|不低于|至少)")


def _apply_metric_scope(canonical: str, scope: str) -> str:
    """Attach physical scope without double-prefixing canonical metric names."""
    if not scope or not canonical:
        return canonical
    if canonical.startswith(("整机", "单机")):
        return canonical
    return f"{scope}:{canonical}"


def _extract_clause_metric(before_raw: str, after_raw: str) -> str:
    """Extract canonical metric qualifier while preserving explicit colon scope."""
    raw_before_clean = _METRIC_TAIL_STRIP_RE.sub("", re.sub(r"\s+", "", str(before_raw or "")))
    colon_scope = ""
    if ":" in raw_before_clean or "：" in raw_before_clean:
        colon_parts = re.split(r"[:：]", raw_before_clean)
        for seg in reversed(colon_parts[:-1]):
            seg_clean = re.sub(r"(?:部分|参数|指标|配置|[()（）\s])+$", "", seg)
            if _SCOPE_DANJI_RE.search(seg_clean):
                colon_scope = "单机"
                break
            if _SCOPE_ZHENGJI_RE.search(seg_clean):
                colon_scope = "整机"
                break
    inner = _extract_clause_metric_core(before_raw, after_raw)
    if colon_scope:
        return _apply_metric_scope(inner, colon_scope) if inner else colon_scope
    return inner


def _extract_clause_metric_core(before_raw: str, after_raw: str) -> str:
    """Extract canonical metric qualifier adjacent to a quantified match within one clause."""
    before = _METRIC_TAIL_STRIP_RE.sub("", re.sub(r"\s+", "", str(before_raw or "")))
    if before:
        if ":" in before or "：" in before:
            before = re.split(r"[:：]", before)[-1]
        for alias, canonical in _METRIC_ALIASES:
            if before.endswith(alias):
                prefix_rest = before[: -len(alias)]
                if canonical in _SCOPED_METRICS:
                    if _SCOPE_ZHENGJI_RE.search(prefix_rest):
                        return _apply_metric_scope(canonical, "整机")
                    if _SCOPE_DANJI_RE.search(prefix_rest):
                        return _apply_metric_scope(canonical, "单机")
                return canonical
    after_clean = re.sub(r"^[\s的:：]+", "", re.sub(r"\s+", "", str(after_raw or "")))
    after_head = _METRIC_AFTER_STOP_RE.split(after_clean, maxsplit=1)[0]
    if after_head:
        for alias, canonical in _METRIC_ALIASES:
            if after_head.startswith(alias):
                if canonical in _SCOPED_METRICS and before:
                    if _SCOPE_ZHENGJI_RE.search(before):
                        return _apply_metric_scope(canonical, "整机")
                    if _SCOPE_DANJI_RE.search(before):
                        return _apply_metric_scope(canonical, "单机")
                return canonical
    fallback = _METRIC_HEAD_STRIP_RE.sub("", before)
    fallback = _METRIC_TAIL_STRIP_RE.sub("", fallback)
    if fallback and 1 <= len(fallback) <= 10:
        return fallback
    return ""


def _condition_bound_kind(prefix: str, suffix: str) -> str:
    """Classify quantified condition bound direction as 'upper', 'lower', or 'exact'."""
    if _UPPER_BOUND_PREFIX_RE.search(prefix) or _UPPER_BOUND_SUFFIX_RE.search(suffix):
        return "upper"
    if _LOWER_BOUND_PREFIX_RE.search(prefix) or _LOWER_BOUND_SUFFIX_RE.search(suffix):
        return "lower"
    return "exact"


def _risk_quantified_conditions_bound(text: str) -> list[tuple[float, str, str, str]]:
    """Extract (value, canonical_unit, bound_kind, canonical_metric) per clause."""
    # Keep distinct port/interface subtypes (e.g. 光口 vs 电口 vs 万兆光口) separate.
    unit_aliases = {"gbe": "gbps"}
    bounded: list[tuple[float, str, str, str]] = []
    seen: set[tuple[float, str, str, str]] = set()
    raw = str(text or "")
    clause_bounds: list[tuple[int, int]] = []
    last = 0
    for sep in _CLAUSE_SPLIT_RE.finditer(raw):
        if sep.start() > last:
            clause_bounds.append((last, sep.start()))
        last = sep.end()
    if last < len(raw):
        clause_bounds.append((last, len(raw)))
    for c_start, c_end in clause_bounds:
        clause = raw[c_start:c_end]
        raw_matches: list[tuple[int, int, float, str]] = []
        occupied: list[tuple[int, int]] = []
        for pattern, is_gbe, is_bare_gt in (
            (_CONDITION_RE, False, False),
            (_GBE_UNIT_RE, True, False),
            (_BARE_GT_UNIT_RE, False, True),
        ):
            for match in pattern.finditer(clause):
                s, e = match.start(), match.end()
                if is_bare_gt and any(not (e <= os or s >= oe) for os, oe in occupied):
                    continue
                try:
                    val = float(match.group(1))
                except (TypeError, ValueError):
                    continue
                unit_raw = match.group(2).casefold() if (is_gbe or is_bare_gt) else _condition_unit(match.group(2))
                canon = unit_aliases.get(unit_raw, unit_raw)
                raw_matches.append((s, e, val, canon))
                if not is_bare_gt:
                    occupied.append((s, e))
        raw_matches.sort(key=lambda item: (item[0], -item[1]))
        for idx, (s, e, val, canon) in enumerate(raw_matches):
            seg_start = raw_matches[idx - 1][1] if idx > 0 else 0
            seg_end = raw_matches[idx + 1][0] if idx + 1 < len(raw_matches) else len(clause)
            before_seg = clause[seg_start:s]
            after_seg = clause[e:seg_end]
            prefix = clause[max(0, s - 18) : s]
            suffix = clause[e : min(len(clause), e + 10)]
            metric = _extract_clause_metric(before_seg, after_seg)
            entry = (val, canon, _condition_bound_kind(prefix, suffix), metric)
            if entry not in seen:
                seen.add(entry)
                bounded.append(entry)
    return bounded


def _risk_quantified_conditions(text: str) -> list[tuple[float, str, bool]]:
    """Extract (value, canonical_unit, is_upper_bound) for shrinkage/threshold checks."""
    return [(val, unit, bound == "upper") for val, unit, bound, _ in _risk_quantified_conditions_bound(text)]


def is_safe_import_diff(
    *, diff: Any, proposal: dict[str, Any], risks: list[Any], target: dict[str, Any] | None, import_domain: str
) -> bool:
    """One shared, conservative predicate for preview and all_safe submit.

    A candidate may be auto-applied only when every side of the decision is
    proven: a unique live row in the same domain, an empty current answer, an
    exact/verified match, explicit zero risk and shrinkage, verified column
    roles, a non-empty response, and no stale row revision.  Anything else
    remains human review.
    """
    if diff is None:
        return False
    if str(diff["match_state"] or "") != "unique" or not diff["row_id"]:
        return False
    if risks:
        return False
    if proposal.get("match_status") != "exact_match":
        return False
    if "shrinkage_details" not in proposal:
        return False
    shrinkage = proposal.get("shrinkage_details")
    if not isinstance(shrinkage, list) or len(shrinkage) > 0:
        return False
    if "risk_summary" not in proposal:
        return False
    risk_summary = proposal.get("risk_summary")
    if not isinstance(risk_summary, str) or risk_summary.strip().rstrip("。 .") != "无风险":
        return False
    response = str(proposal.get("suggested_response") or proposal.get("text") or "").strip()
    if not response:
        return False
    if target is None or target.get("display_no") is None:
        return False
    if target.get("domain") != (import_domain or "technical"):
        return False
    if str(target.get("response_text") or "").strip():
        return False
    source_cells = proposal.get("cells")
    requirement = str(target.get("requirement_text") or "").strip()
    if not isinstance(source_cells, list) or not requirement:
        return False
    requirement_col = proposal.get("requirement_col")
    response_col = proposal.get("response_col")
    model_response_col = proposal.get("model_response_col")
    if (
        type(requirement_col) is not int
        or type(response_col) is not int
        or requirement_col == response_col
        or not (1 <= requirement_col <= len(source_cells))
        or not (1 <= response_col <= len(source_cells))
        or model_response_col != response_col
    ):
        return False
    if _norm(str(source_cells[requirement_col - 1])) != _norm(requirement) or _norm(
        str(source_cells[response_col - 1])
    ) != _norm(response):
        return False
    if _risk_status(response, requirement, "exact_match", [], risk_summary) != "exact_match":
        return False
    try:
        expected_revision = diff["base_row_revision"]
    except (KeyError, IndexError):
        expected_revision = None
    return expected_revision is not None and int(target.get("revision") or 0) == int(expected_revision)


_EFFECTIVE_BOUND_METRICS = frozenset({"可用容量", "有效吞吐", "并发连接"})


def _eval_bound_entries(
    entries: list[tuple[float, str, str]], min_req: float | None, max_req: float | None, *, check_effective: bool
) -> tuple[bool, bool]:
    """Return (is_negative_deviation, is_missing_quantified) honoring bound direction."""
    is_missing = False
    if min_req is not None:
        lower_or_exact = [sv for sv, sb, _ in entries if sb in ("exact", "lower")]
        upper_only = [sv for sv, sb, _ in entries if sb == "upper"]
        if lower_or_exact:
            if max(lower_or_exact) < min_req:
                return True, False
            if check_effective and any(
                sv < min_req and sm.split(":", 1)[-1] in _EFFECTIVE_BOUND_METRICS
                for sv, sb, sm in entries
                if sb in ("exact", "lower")
            ):
                return True, False
        elif any(sv < min_req for sv in upper_only):
            return True, False
        else:
            is_missing = True
    if max_req is not None:
        if any(sv > max_req for sv, _, _ in entries):
            return True, False
        if not any(sb in ("exact", "upper") for _, sb, _ in entries):
            is_missing = True
    return False, is_missing


def _risk_status(source_text: str, requirement_text: str, status: str, details: list[str], summary: str) -> str:
    text = _norm(source_text)
    requirement = _norm(requirement_text)
    if "7×24" in requirement and ("5×8" in text or "5*8" in text):
        return "shrinkage"
    if details or "缩水" in _norm(summary):
        return "shrinkage"
    req_conds = _risk_quantified_conditions_bound(requirement_text)
    src_conds = _risk_quantified_conditions_bound(source_text)
    req_bounds: dict[tuple[str, str], tuple[float | None, float | None]] = {}
    for val, unit, bound, metric in req_conds:
        key = (unit, metric)
        cur_min, cur_max = req_bounds.get(key, (None, None))
        if bound == "upper":
            cur_max = val if cur_max is None else min(cur_max, val)
        else:
            cur_min = val if cur_min is None else max(cur_min, val)
        req_bounds[key] = (cur_min, cur_max)
    src_by_unit: dict[str, list[tuple[float, str, str]]] = {}
    for val, unit, bound, metric in src_conds:
        src_by_unit.setdefault(unit, []).append((val, bound, metric))
    missing_quantified = False
    for (unit, req_metric), (min_req, max_req) in req_bounds.items():
        entries = src_by_unit.get(unit, [])
        if not entries:
            missing_quantified = True
            continue
        if req_metric:
            same_entries = [(sv, sb, sm) for sv, sb, sm in entries if sm == req_metric]
            if same_entries:
                neg, miss = _eval_bound_entries(same_entries, min_req, max_req, check_effective=False)
                if neg:
                    return "negative_deviation"
                if miss:
                    missing_quantified = True
            else:
                neg, _ = _eval_bound_entries(entries, min_req, max_req, check_effective=False)
                if neg:
                    return "negative_deviation"
                missing_quantified = True
        else:
            neg, miss = _eval_bound_entries(entries, min_req, max_req, check_effective=True)
            if neg:
                return "negative_deviation"
            if miss:
                missing_quantified = True
    if missing_quantified and status == "exact_match":
        return "partial"
    return status


def _like(value: str) -> str:
    return _norm(value).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _level(value: Any, conn, scope: Scope, requirement: Any | None, body: dict[str, Any]) -> str:
    level = body.get("importance_level")
    if level in LEVELS:
        return level
    if requirement is not None and requirement["requirement_level"] in LEVELS:
        return requirement["requirement_level"]
    return "normal"


def _export_row_marker(row: dict[str, Any]) -> str:
    marker = str(row.get("original_marker") or row.get("marker") or "").strip()
    if marker in {"★", "▲", "#", "＃"}:
        return "#" if marker == "＃" else marker
    level = str(row.get("importance_level") or row.get("level") or "")
    if level == "star_disqualify":
        return "★"
    if level == "triangle_key":
        if re.search(r"(?<![\w/])[#＃](?![0-9A-Fa-f]{3,8}\b)", str(row.get("requirement_text") or "")):
            return "#"
        return "▲"
    return ""


def _export_rich_answer(answer: str, spans: list[dict[str, Any]] | None, quote: str = "") -> Any:
    from openpyxl.cell.rich_text import CellRichText, TextBlock
    from openpyxl.cell.text import InlineFont

    clean_answer = _strip_response_style(_sanitize_pipe_artifacts(answer))
    spans = list(spans or [])
    if not spans or "".join(str(item.get("text") or "") for item in spans) != clean_answer:
        spans = _build_rich_spans(clean_answer, quote=quote)
    if len(spans) == 1 and spans[0].get("color") != "red":
        return clean_answer
    return CellRichText(
        *[
            TextBlock(
                InlineFont(
                    rFont="微软雅黑",
                    sz=10,
                    color=cast(Any, "FFFF0000" if str(span.get("color") or "").lower() == "red" else "FF000000"),
                ),
                str(span.get("text") or ""),
            )
            for span in spans
        ]
    )


class _DeviationBase:
    def __getattr__(self, name: str) -> Any:
        raise AttributeError(name)
