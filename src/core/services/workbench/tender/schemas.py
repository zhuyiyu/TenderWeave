from __future__ import annotations

import logging
import math
import os
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, cast
from uuid import uuid4
from core.errors import InvalidInputError, TenderDeadlineExceededError
from core.grounding.anchor_verifier import compact
from core.security.error_projection import sanitize_tender_error_details
from core.services.workbench.repository import json_load
from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic.json_schema import SkipJsonSchema

"""Tender baseline ingestion and addendum application (R-03/R-04)."""

OWNER_ALLOWED = ("vendor", "bidder", "shared", "commercial_team")
_OWNER_ALIASES = {
    "vendor": "vendor", "supplier": "vendor", "manufacturer": "vendor", "原厂": "vendor", "厂商": "vendor", "供应商": "vendor",
    "bidder": "bidder", "tenderer": "bidder", "投标人": "bidder", "投标方": "bidder", "投标单位": "bidder",
    "business": "commercial_team", "commercial": "commercial_team", "commercialteam": "commercial_team",
    "商务": "commercial_team", "商务部": "commercial_team", "商务部门": "commercial_team",
    "商务组": "commercial_team", "商务团队": "commercial_team", "商务侧": "commercial_team",
    "shared": "shared", "joint": "shared", "common": "shared", "共同": "shared", "共享": "shared", "联合": "shared",
}


def _canonical_owner(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    key = re.sub(r"[\s_\-]+", "", value.strip().casefold())
    return _OWNER_ALIASES.get(key)

class _AITimeline(BaseModel):
    clarification_deadline: str | None = None
    bid_deadline: str | None = None
    submission_mode: str | None = None
    presentation_required: bool | None = None
    bid_validity_days: int | None = None
    source_quotes: list[Any] = Field(default_factory=list)
    conflicts: list[Any] = Field(default_factory=list)

    @field_validator("bid_validity_days", mode="before")
    @classmethod
    def _normalize_validity_days(cls, value: Any) -> int | None:
        if value is None or value == "":
            return None
        if isinstance(value, bool):
            return None
        match = re.search(r"\d+", str(value))
        if not match:
            return None
        days = int(match.group(0))
        return days if 1 <= days <= 3650 else None

    @field_validator("presentation_required", mode="before")
    @classmethod
    def _normalize_presentation(cls, value: Any) -> bool | None:
        if isinstance(value, bool):
            return value
        text = str(value or "").strip().lower()
        if text in {"是", "需要", "须", "yes", "true", "1"}:
            return True
        if text in {"否", "无", "不需要", "不须", "no", "false", "0"}:
            return False
        return None

    @field_validator("clarification_deadline", "bid_deadline", "submission_mode", mode="before")
    @classmethod
    def _blank_to_none(cls, value: Any) -> Any:
        return None if value is None or str(value).strip() in {"", "无", "null", "None"} else value

    @field_validator("source_quotes", "conflicts", mode="before")
    @classmethod
    def _string_list(cls, value: Any) -> list[Any]:
        if value is None:
            return []
        if isinstance(value, str):
            return [value] if value.strip() else []
        return list(value) if isinstance(value, (list, tuple)) else []

class _AIRequirement(BaseModel):
    section_path: SkipJsonSchema[str | None] = None
    title: SkipJsonSchema[str] = ""
    source_quote: SkipJsonSchema[str] = ""
    importance_level: str = "normal"
    original_marker: SkipJsonSchema[str | None] = None
    score_weight: float | None = None
    owner: str = "bidder"
    delivery_stage: SkipJsonSchema[str | None] = None
    requires_vendor_seal: SkipJsonSchema[bool | None] = None
    hidden_commercial_item: bool | None = None
    anchor_snippet: SkipJsonSchema[str | None] = None
    evidence_spans: SkipJsonSchema[list[dict[str, Any]]] = Field(default_factory=list)
    unit_ids: list[str] = Field(default_factory=list)
    quote_excerpt: SkipJsonSchema[str | None] = None
    requirement_domain: SkipJsonSchema[str | None] = None
    product_group: str | None = None
    vendor_scope: str | None = None
    material_kind: str | None = None
    verified_source_page: SkipJsonSchema[int | None] = None
    source_chapter_id: SkipJsonSchema[str | None] = None
    source_chapter_path: SkipJsonSchema[str | None] = None
    source_unit_text: SkipJsonSchema[str | None] = None
    source_unit_id: SkipJsonSchema[str | None] = None
    source_unit_ordinal: SkipJsonSchema[int | None] = None
    source_cell_coords: SkipJsonSchema[dict[str, Any] | None] = None
    is_word_structured: SkipJsonSchema[bool] = False
    source_physical_index: SkipJsonSchema[int | None] = None
    source_slice_start: SkipJsonSchema[int | None] = None
    source_slice_end: SkipJsonSchema[int | None] = None
    source_slice_index: SkipJsonSchema[int | None] = None
    source_slice_total: SkipJsonSchema[int | None] = None
    source_segments: SkipJsonSchema[list[dict[str, Any]]] = Field(default_factory=list)
    word_req_cell_mode: SkipJsonSchema[bool] = False
    is_companion_only: SkipJsonSchema[bool] = False

class _AIEnvelope(BaseModel):
    timeline: _AITimeline = Field(default_factory=_AITimeline)
    requirements: list[_AIRequirement] = Field(default_factory=list)
    addendum_diffs: list[dict[str, Any]] = Field(default_factory=list)
    skipped_units: list[Any] = Field(default_factory=list)

class _BodyRequirement(BaseModel):
    unit_ids: list[str]
    importance_level: str = "normal"
    owner: str = "bidder"
    hidden_commercial_item: bool | None = None
    product_group: str | None = Field(default=None, max_length=120)
    vendor_scope: Literal["product", "common_vendor"] | None = None
    material_kind: str | None = None

class _TenderOcrPageOut(BaseModel):
    page_no: int = Field(ge=1)
    text: str = ""
    has_stamp_or_signature: bool = False

class _BodyEnvelope(BaseModel):
    requirements: list[_BodyRequirement] = Field(default_factory=list)

SkipReason = Literal[
    "header_or_toc",
    "template_or_form",
    "explanatory_or_boilerplate",
    "duplicate_covered",
    "non_requirement",
]

class _BodySkippedUnit(BaseModel):
    unit_id: str = Field(min_length=2, max_length=16)
    skip_reason: SkipReason
    note: str = Field(default="", max_length=200)

class _SupplementalBodyEnvelope(_BodyEnvelope):
    skipped_units: list[_BodySkippedUnit] = Field(default_factory=list)

class _ChapterAssignment(BaseModel):
    chapter_id: str
    kind: str

class _ChapterMapOut(BaseModel):
    assignments: list[_ChapterAssignment] = Field(default_factory=list)

class _TimelineOut(_AITimeline):
    model_config = ConfigDict(extra="ignore")
    evidence: list[dict[str, Any]] = Field(default_factory=list)

    @field_validator("evidence", mode="before")
    @classmethod
    def _evidence_list(cls, value: Any) -> list[dict[str, Any]]:
        if value is None:
            return []
        if isinstance(value, str):
            return [{"quote": value}] if value.strip() else []
        if isinstance(value, (list, tuple)):
            result = []
            for item in value:
                if isinstance(item, str):
                    result.append({"quote": item})
                elif isinstance(item, dict):
                    result.append(item)
            return result
        return []

_PAGE_FOOTER_RE = re.compile(
    r"^(?:第\s*(?:\d+|[XxＸ])\s*页(?:\s*共\s*(?:\d+|[XxＸ])\s*页)?|"
    r"\d+\s*/\s*\d+|page\s*\d+(?:\s*of\s*\d+)?|\[\[PAGE_BREAK\]\])$", re.I)

_PAGE_PREFIX_RE = re.compile(
    r"^\s*(?:第\s*(?:\d+|[XxＸ])\s*页(?:\s*共\s*(?:\d+|[XxＸ])\s*页)?|\[\[PAGE_BREAK\]\])\s*",
    re.I)

_HIDDEN_COMMERCIAL = ("维保比例", "续订", "续费", "续保", "续保费率", "质保期后", "规则库",
                      "备件扩容", "备件单价", "备件", "原厂授权", "驻场", "检测报告",
                      "原厂服务", "原厂配合", "隐藏原厂")

_LOGGER = logging.getLogger(__name__)

_ASCII_LIMIT_RE = re.compile(r"[0-9]{1,4}")

MAX_BATCH_CHARS = 6000

MAX_BATCH_UNITS = 120

MAX_BATCH_PDF_PAGES = 12

MAX_UNIT_CHARS = 10_000_000

MAX_UNIT_SLICES = 10_000

MAX_VERIFY_CONTEXT_CHARS = 512

BODY_ATTEMPT_SECONDS = 75.0

HALF_ATTEMPT_SECONDS = 50.0

_TENDER_SUPPLEMENTAL_INSTRUCTION = (
    "本批为漏项核对补抽批次。你必须对输入中的每一个 [Uxxx] 单元显式表态，严禁静默跳过任何单元："
    "1) 若该单元包含实质性技术参数、明确商务/履约义务、资格条件、否决/废标条款或评分细则，"
    "必须提取进 requirements 并回填对应 unit_ids；"
    "2) 若该单元确非要求，必须写入 skipped_units，明确填写 unit_id 与五选一 skip_reason"
    "（header_or_toc / template_or_form / explanatory_or_boilerplate / duplicate_covered / non_requirement）；"
    "3) 凡含 ★ 或明确“废标/否决/无效投标”字样的单元，严禁轻易跳过，确属目录/范本重复者须在 note 说明依据。"
)

_TENDER_ADDENDUM_INSTRUCTION = (
    "只输出补遗自身的 addendum_diffs（新增/修改/撤销/冲突及 target_req_id），"
    "requirements 必须为空；不要重吐当前未变更条款。"
    "target_req_id 仅填基线中真实存在的条款 ID（如 REQ-001），无对应条款或仅涉时间线顺延时留 null，"
    "禁止编造 __TIMELINE__ 等占位符。"
)

_WORKBENCH_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

_REQ_ID_RE = re.compile(r"^REQ-\d+$")

_ADDENDUM_NON_REQ_PLACEHOLDERS = frozenset({
    "__TIMELINE__", "TIMELINE", "__SCHEDULE__", "SCHEDULE", "__NONE__", "NONE",
    "NULL", "N/A", "NA", "NEW", "__NEW__",
})

def _valid_workbench_id(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate or _WORKBENCH_ID_RE.fullmatch(candidate) is None:
        return None
    return candidate

_TENDER_BODY_INSTRUCTION = (
    "请逐条提取本批全部有效要求，包括全部有效技术参数与表格数据行、明确商务义务"
    "（含原厂授权、维保服务、分项报价等）及全部评分细则项；"
    "每一条有效条款或表格数据行必须独立输出一个条目，只回填对应 [Uxxx] 单元编号到 unit_ids，"
    "如单元附带 [验证方法上下文] 或前缀含 slice=k/n 仅作理解、判断 owner 与标注续片边界之用，"
    "禁止回显原文或写入引文；服务器按编号回填逐字引文、表格坐标与锚点。"
)

def _tender_instruction(kind: str) -> str:
    return _TENDER_ADDENDUM_INSTRUCTION if kind == "addendum" else _TENDER_BODY_INSTRUCTION

@dataclass(frozen=True)
class TenderLimits:
    max_batches: int = 60
    max_llm_calls: int = 360
    max_deadline_seconds: int = 600

def _read_bounded_int_env(name: str, default: int, low: int, high: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    stripped = raw.strip()
    if not stripped:
        return default
    if _ASCII_LIMIT_RE.fullmatch(stripped) is None:
        _LOGGER.warning("tender_limit_config %s invalid_limit", name)
        return default
    value = int(stripped)
    if not (low <= value <= high):
        _LOGGER.warning("tender_limit_config %s invalid_limit", name)
        return default
    return value

def _tender_limits() -> TenderLimits:
    return TenderLimits(
        max_batches=_read_bounded_int_env("GAW_TENDER_MAX_BATCHES", 60, 1, 100),
        max_llm_calls=_read_bounded_int_env("GAW_TENDER_MAX_LLM_CALLS", 360, 12, 600),
        max_deadline_seconds=_read_bounded_int_env("GAW_TENDER_MAX_DEADLINE_SECONDS", 600, 90, 900),
    )

def _tender_deadline(
    start: float,
    hard: float,
    *,
    roots: int,
    workers: int,
    timeline: int,
    recoveries: int,
    supplements: int,
    large_word: bool = False,
) -> float:
    w = max(1, int(workers))
    supp_w = min(2, w)
    # V1.3 Wave 1: every procurement Word/PDF body batch is 45s and each
    # recovery half is 36s, so the deadline uses the same constants for all R.
    body_sec = int(BODY_ATTEMPT_SECONDS)
    recovery_sec = int(HALF_ATTEMPT_SECONDS)
    elapsed = max(0, math.ceil(max(0.0, time.monotonic() - start)))
    budget = max(
        90,
        elapsed
        + body_sec * math.ceil((roots + timeline) / w)
        + recovery_sec * math.ceil(recoveries / w)
        + (recovery_sec if recoveries >= 2 else 0)
        + body_sec * math.ceil(supplements / supp_w)
        + 30,
    )
    return min(hard, start + budget)

def _tender_error(
    code: str,
    message: str,
    *,
    field: str | None = "file",
    details: dict[str, Any] | None = None,
    logs: Sequence[str] | None = None,
) -> InvalidInputError | TenderDeadlineExceededError:
    safe_details = sanitize_tender_error_details(code, details or {})
    cleaned_logs = [str(item) for item in (logs or ()) if item]
    if cleaned_logs:
        safe_details["invocation_log_ids"] = list(dict.fromkeys(cleaned_logs))
    req_id = f"ERR-{uuid4().hex}"
    if code == "TENDER_DEADLINE_EXCEEDED":
        err = TenderDeadlineExceededError(message, field=field, request_id=req_id, details=safe_details)
    else:
        err = InvalidInputError(message, code=code, field=field, request_id=req_id, details=safe_details)
    if cleaned_logs:
        cast(Any, err)._invocation_log_ids = list(dict.fromkeys(cleaned_logs))
    return err

def _batch_keys(done: int) -> list[str]:
    """Deterministic checkpoint marker for every completed tender batch."""
    return [f"batch-{index:03d}" for index in range(1, max(0, int(done)) + 1)]

def _checkpoint_resume_ref(raw: Any) -> dict[str, Any]:
    """Read the resumable source reference from ``chapter_map_json``.

    V1.4 stores a wrapper object ``{"chapters": [...], "resume": {...}}`` so a
    checkpoint carries both the chapter map and everything needed to reload the
    exact source bytes after a paused ingest.  Plain lists (older rows) are
    still accepted.
    """
    data = json_load(raw, None) if isinstance(raw, str) else raw
    if isinstance(data, dict):
        resume = data.get("resume")
        return dict(resume) if isinstance(resume, dict) else {}
    return {}

def _strip_page_noise(text: str) -> str:
    result = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        line = re.sub(r"\[\[PAGE_BREAK\]?\]?", "", line).strip()
        if not line:
            continue
        while True:
            cleaned = _PAGE_PREFIX_RE.sub("", line, count=1)
            if cleaned == line:
                break
            line = cleaned.strip()
        if not line or _PAGE_FOOTER_RE.match(line):
            continue
        result.append(line)
    return "\n".join(result).strip()

MATERIAL_KIND_ENUM = (
    "brochure", "test_report", "qualification_cert", "manufacturer_auth",
    "service_commitment", "bom_config", "case_study", "staff_cert",
    "solution_doc", "commercial_quote", "other", "none",
)

_HASH_MARK_RE = re.compile(r"(?<![\w/])[#＃](?![0-9A-Fa-f]{3,8}\b)")

def _row_get(row: Any, key: str, default: Any = None) -> Any:
    try:
        if hasattr(row, "keys") and key in list(row.keys()):
            return row[key]
        if isinstance(row, dict):
            return row.get(key, default)
        return row[key]
    except Exception:
        return default

def _marker_level(text: str) -> str | None:
    value = str(text or "")
    if "★" in value:
        return "star_disqualify"
    if "▲" in value:
        return "triangle_key"
    if _HASH_MARK_RE.search(value):
        return "triangle_key"
    return None

def _original_marker(text: str) -> str | None:
    value = str(text or "")
    if "★" in value:
        return "★"
    if "▲" in value:
        return "▲"
    if _HASH_MARK_RE.search(value):
        return "#"
    return None

def _infer_material_kind_fallback(title: str, quote: str, domain: str) -> str:
    text = f"{title or ''} {quote or ''}"
    if re.search(r"授权|代理授权|厂家授权|制造商授权", text):
        return "manufacturer_auth"
    if re.search(r"承诺函|质保|售后|服务承诺|驻场|维保|培训", text):
        return "service_commitment"
    if re.search(r"检测报告|检测|CNAS|CMA|测试报告|型式试验", text):
        return "test_report"
    if re.search(r"证书|认证|资质|3C|CCC|信创|节能|软著|入网许可|营业执照", text):
        return "qualification_cert"
    if re.search(r"彩页|白皮书|规格书|产品手册|技术资料|说明书", text):
        return "brochure"
    if re.search(r"业绩|案例|合同复印件|用户证明", text):
        return "case_study"
    if re.search(r"人员|项目经理|工程师|社保|职称", text):
        return "staff_cert"
    if re.search(r"配置|清单|BOM|备件|配件|易损件|物料", text):
        return "bom_config"
    if re.search(r"方案|架构|设计|实施|集成|适配报告", text):
        return "solution_doc"
    if re.search(r"报价|价格|单价|合价|费用", text):
        return "commercial_quote"
    return "other" if str(domain or "technical") == "technical" else "commercial_quote"

_TECH_HINTS = ("技术", "需求", "规格", "规范", "标准", "参数", "功能", "性能", "服务要求",
               "服务需求", "采购需求", "项目需求", "用户需求", "设备清单", "货物需求", "建设内容")

_COMMERCIAL_HINTS = ("公告", "须知", "资格", "评审", "评标", "评分", "打分", "合同", "商务", "报价", "投标邀请",
                     "磋商", "谈判", "前附表", "保证金", "付款", "履约")

_TEMPLATE_HINTS = ("投标文件格式", "响应文件格式", "报价文件格式", "谈判文件格式", "磋商文件格式",
                   "标准格式范本", "附件格式", "封面格式", "投标文件组成格式", "合同范本", "合同草案", "合同格式")

_CHAPTER_HEAD_RE = re.compile(
    r"^\s*(?:(第[一二三四五六七八九十百\d]+(?:章|部分|篇|节)|[一二三四五六七八九十]+、)\s*(.{0,100})"
    r"|(招标公告|采购公告|竞争性磋商公告|竞争性谈判公告|投标人须知(?:前附表)?|供应商须知(?:前附表)?|"
    r"采购需求|技术规范书|技术需求|技术要求|技术规格及要求|技术附件|评标办法|评审标准|评审办法|"
    r"合同主要条款|合同范本|政府采购合同|投标文件格式|响应文件格式|报价文件格式)"
    r"(?:\s*[:：\-—]?\s*(.{0,60}))?)$"
)

_CHAPTER_PREFIX_RE = re.compile(
    r"^\s*(?:第[一二三四五六七八九十百\d]+(?:章|部分|篇|节)|[一二三四五六七八九十]+、)\s*")

_CORE_CHAPTER_WORDS = ("公告", "须知", "需求", "技术", "评标", "合同", "格式", "评审", "规范")

_COMPOUND_SPLIT_RE = re.compile(r"[及与和、/:]+")

_PROC_WORD_COMM_PREFIXES = (
    "商务条款", "商务条件", "商务要求", "商务部分", "商务前附表", "商务评审", "商务评分",
    "投标人须知", "资格审查", "评标办法", "评分办法", "合同条款", "报价要求", "履约要求",
)

_TABLE_SUMMARY_NOISE_RE = re.compile(
    r"^(?:合计|总计|小计|备注|说明|序号|项目名称|评分项|评审因素)\b")

_HARD_DISQUALIFY_RE = re.compile(
    r"否决|废标|无效投标|按无效标处理|实质性要求|实质性条款|不得负偏离|资格审查不通过|取消投标资格")


_STAR_DISQUALIFY_TEXT_RE = re.compile(
    r"其投标将被否决|将被否决|投标将被否决|否决(?:其)?投标|否决项|否决条款|予以否决|投标被否决|一票否决|"
    r"投标将被拒绝|拒绝其投标|拒绝该投标|"
    r"作无效投标处理|按无效投标处理|无效投标|投标无效|无效响应|响应无效|按无效标处理|作无效标处理|"
    r"废标处理|按废标处理|作废标处理|废标|"
    r"实质性不响应|未实质性响应|不满足实质性要求|资格审查不通过|不通过资格审查|取消投标资格|取消中标资格|不得负偏离"
)


def _deterministic_requirement_level(
    importance_level: str, source_quote: str, original_marker: str | None = None
) -> str:
    """Keep model star tags only when marker/wording backs them; never lose true stars."""
    level = str(importance_level or "")
    quote = str(source_quote or "")
    marker = str(original_marker or "")
    explicit = _STAR_DISQUALIFY_TEXT_RE.search(quote) is not None
    star_marker = "★" in marker or "*" in marker or "＊" in marker
    star_quote = "★" in quote or "*" in quote or "＊" in quote
    if level == "star_disqualify":
        if star_marker or star_quote or explicit:
            return "star_disqualify"
        return "triangle_key" if ("▲" in quote or "▲" in marker) else "normal"
    if star_marker or "★" in quote or explicit:
        return "star_disqualify"
    return level

_SCORE_POINT_RE = re.compile(r"(?:\d+(?:\.\d+)?\s*分|满分\s*\d+|每项扣|每满足.+得)")

_PROC_WORD_TECH_EXCLUSIONS = (
    "技术", "规格", "参数", "功能", "性能", "设备清单", "货物需求", "建设内容",
    "规范", "标准", "运维服务", "实施服务",
)

def _is_strict_must_extract(text: str, *, is_scoring_table: bool = False) -> bool:
    value = str(text or "").strip()
    if not value or _TABLE_SUMMARY_NOISE_RE.match(value):
        return False
    if _marker_level(value) == "star_disqualify":
        return True
    if _HARD_DISQUALIFY_RE.search(value):
        return True
    return bool(is_scoring_table and _SCORE_POINT_RE.search(value))

def _extract_banner_table_heading(unit: Any) -> str | None:
    block_type = getattr(unit, "block_type", None) or (getattr(unit, "meta", None) or {}).get("block_type")
    if block_type != "table":
        return None
    rows = getattr(unit, "table_rows", None)
    if not isinstance(rows, list):
        rows = (getattr(unit, "meta", None) or {}).get("rows")
    if not isinstance(rows, list) or len(rows) != 1:
        raw_single = str(getattr(unit, "raw_text", "") or "").strip()
        lines = [line.strip() for line in raw_single.splitlines() if line.strip()]
        if len(lines) == 1 and 1 <= len(lines[0]) <= 40 and _CHAPTER_HEAD_RE.match(lines[0]) and not any(
                mark in lines[0] for mark in ("★", "▲", "#", "＃")):
            return lines[0]
        return None
    row = rows[0] if isinstance(rows[0], dict) else {}
    cells_meta = row.get("cells") if isinstance(row, dict) else None
    if isinstance(cells_meta, list):
        cells = [str(cell.get("text") or "").strip() for cell in cells_meta if isinstance(cell, dict)]
        col_count = sum(int(cell.get("span", 1) or 1) for cell in cells_meta if isinstance(cell, dict))
    else:
        raw = str(getattr(unit, "raw_text", "") or "") or str(row.get("text") or "")
        cells = [item.strip() for item in re.split(r"\s*\|\s*|\t+", raw) if item.strip()]
        col_count = len(cells)
    if col_count < 1 or col_count > 3 or col_count > 3:
        return None
    unique = list(dict.fromkeys(cell for cell in cells if cell))
    joined = " ".join(unique).strip()
    if not 1 <= len(joined) <= 40:
        return None
    if any(mark in joined for mark in ("★", "▲", "#", "＃")):
        return None
    if re.search(r"(?:[¥￥]\s*\d|\d+(?:\.\d+)?\s*(?:元|万元|单价|合价|最高限价))", joined):
        return None
    if _CHAPTER_HEAD_RE.match(joined) is None:
        return None
    return joined

_TOC_LINE_RE = re.compile(r"^(?:第?[一二三四五六七八九十\d]+[章节]|[\d.]+)\s*.{0,80}(?:\.{3,}|…{2,}|\s{3,})\s*\d+$")

_TOC_STYLE_ID_RE = re.compile(r"^(?:toc(?:\s*\d+|heading)?|目录(?:\s*\d*|标题)?)$", re.I)

_SIGNATURE_RE = re.compile(r"^(?:投标人|供应商|法定代表人|授权代表|日期|盖章|签字|联系人|电话)[：:]?\s*$")

_CLEAN_BOILERPLATE = {
    "招标公告", "投标邀请书", "投标邀请函", "招标文件", "竞争性磋商公告",
    "本项目采用电子招投标方式", "请各投标人仔细阅读招标文件",
}

def _clean_word_cell_text(raw: str) -> str:
    kept: list[str] = []
    for line in (raw or "").splitlines():
        item = re.sub(r"\[\[PAGE_BREAK\]?\]?", "", line).strip()
        if item:
            kept.append(item)
    return "\n".join(kept).strip()

def _word_cell_source_text(cell: dict[str, Any]) -> str:
    """Return verbatim Word cell text preserving inline line breaks and spaces."""
    raw = cell.get("source_text")
    return str(raw if raw is not None else (cell.get("text") or ""))

def _is_toc_entry_line(line: str, *, in_toc: bool = False) -> bool:
    if _TOC_LINE_RE.search(line):
        return True
    if (
        in_toc
        and re.search(r"\t\s*\d+$", line)
        and "★" not in line
        and "▲" not in line
        and not _CLAUSE_CODE_RE.search(line)
    ):
        return True
    return bool(("…" in line or "..." in line) and not re.sub(r"[\s。；;，,]+", "", _MULTI_TOC_SEG_RE.sub("", line)))

_CLAUSE_CODE_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{2,12}[-_]\d{2,5})(?!\d)")

_NUMBERING_RE = re.compile(
    r"(?<![A-Za-z0-9])([A-Za-z]{2,12}[-_]\d{2,5}(?!\d)|\d{1,3}(?:\.\d{1,3}){1,4}|"
    r"第[一二三四五六七八九十百0-9]+[条款项])"
)

_CLAUSE_START_RE = re.compile(
    r"^\s*(?:\d{1,4}\s*)?(?:修改|撤销|新增|调整|修订\s*)?(?:[★▲]\s*)?(?:"
    r"[A-Za-z]{2,12}[-_]\d{2,5}|"
    r"\d{1,3}(?:\.\d{1,3}){1,4}(?=[\s、.．:：]|$)|"
    r"第[一二三四五六七八九十百0-9]+[条款章节项]|"
    r"[（(][一二三四五六七八九十0-9]+[）)]|"
    r"[一二三四五六七八九十0-9]+[、.．]"
    r")"
)

_NOISE_HINT_RE = re.compile(
    r"^(?:注\s*[:：]|说明|目录|附件|附录|表格?|本册|本项目|上述|以下|备注|"
    r"序号|项次|类别|品名|单位|数量|金额|日期|签字|盖章|签章|合同附件)", re.I)

_ACTION_HINT_RE = re.compile(
    r"须|应|不得|应当|提供|支持|要求|负责|满足|实现|采用|包括|具有|确保|承诺|"
    r"完成|通过|配置|检测|交付|验收|投标人|供应商|原厂"
)

_BLANK_SIGNATURE_FRAGMENT_RE = re.compile(
    r"(?:(?:投标人|供应商|采购人|招标人|法定代表人|授权代表|委托代理人|联系人|电话|买方|卖方)\s*"
    r"(?:[（(][^）)\n]{1,16}[）)])?\s*)?"
    r"(?:签字|签名|盖章|签章|公章|日期)\s*[：:]?\s*(?:[（(][^）)\n]{0,16}[）)])?\s*"
    r"[_—\-~～·.\s年月日]*[_—\-]{2,}[_—\-~～·.\s年月日（）()]*|"
    r"(?:供应商|投标人|法定代表人|授权代表|委托代理人|采购人|招标人|买方|卖方|联系人|电话)\s*[：:]\s*[_—\-]{2,}"
)

_BLANK_SIGNATURE_RE = re.compile(
    r"^[\s_—\-（）()：:年月日\d|]+$|"
    r"^(?:签字|盖章|签章|日期)(?:\s*[（(][^）)\n]{0,16}[）)])?\s*[：:]?\s*[_—\-]{2,}\s*$|"
    r"^(?:供应商|投标人|法定代表人|授权代表|联系人|电话)\s*[:：]\s*[_—\-]{2,}\s*$"
)

_BLANK_PAGE_RE = re.compile(r"^(?:第\s*\d+\s*页(?:\s*共\s*\d+\s*页)?|\d+\s*/\s*\d+|page\s*\d+.*)$", re.I)

_SUBSTANTIVE_NUM_UNIT_RE = re.compile(
    r"\d+(?:\.\d+)?\s*(?:%|％|个|台|套|项|条|路|核|颗|块|张|份|人|次|口|"
    r"小时|分钟|秒|天|日|周|个月|年|工作日|Gbps|Mbps|Tbps|GB|TB|MB|KB|MHz|GHz|"
    r"mm|cm|m|km|W|kW|V|A|元|万元|倍|ports?)"
)

_CHAPTER_HEADER_TOKENS = {
    "序号", "项次", "编号", "条款号", "项目编号", "章节", "路径", "模块", "类别", "分类",
    "品目", "产品", "产品名称", "设备名称", "设备品目", "采购品目", "子系统", "分项名称",
    "项目", "项目名称", "名称", "内容", "服务内容", "参数名称", "指标名称", "规格名称",
    "技术参数", "技术参数及实质要求", "技术参数与实质要求", "技术实质条款", "参数要求", "规格参数", "规格要求", "技术要求", "技术指标", "功能要求", "性能指标",
    "招标规格", "投标规格", "招标技术规格", "投标技术规格", "招标技术需求", "投标响应", "投标文件章节及条款号",
    "页码", "条目号", "招标文件条目号", "对应条款", "偏离结论", "招标文件要求", "投标文件响应", "响应/偏离",
    "招标要求", "采购要求", "采购需求", "商务要求", "实质性要求", "条款内容", "条款正文", "原文要求", "指标内容", "要求", "指标", "参数", "标准",
    "响应", "应答", "响应情况", "我方应答", "原厂应答", "厂商应答", "投标应答", "应答内容", "响应内容",
    "偏离", "偏差", "偏离情况", "偏差说明", "偏离说明", "是否偏离",
    "单位", "计量单位", "数量", "单价", "合价", "总价", "金额", "小计", "报价", "税率",
    "说明", "备注", "填写说明", "验证方法", "验证方式", "检测方式", "核验方式", "检验方法", "验收方法", "证明材料", "佐证材料", "验收证明", "验收标准", "质保期", "交货期", "交付期",
    "评审维度", "分值", "评分标准",
    "投标人", "投标人名称", "供应商", "供应商名称", "采购人", "采购人名称", "招标人",
    "法定代表人", "授权代表", "委托代理人", "联系人", "联系电话", "电话", "传真", "地址", "邮编",
    "日期", "签字", "签名", "盖章", "签章", "公章", "开户银行", "开户行", "银行账号", "账号", "小写", "大写",
}

_PLACEHOLDER_TAG_RE = re.compile(
    r"[（(\[【]\s*(?:填写|填报|此处填写|请填写|待填写?|待填|签名|签字|盖章|签章|公章|日期|空白|略|选择|单位)\s*[）)\]】]"
)

_PLACEHOLDER_CHARS_RE = re.compile(r"[\s_—\-~～·•□☐☑/\\:：()（）\[\]【】、]+")

_SIGN_LINE_COLON_RE = re.compile(
    r"^(?:投标人|供应商|采购人|招标人|法定代表人|授权代表|委托代理人|联系人|联系地址|联系电话|"
    r"传真|邮编|日期|签署日期|签字|签名|盖章|签章|公章|开户银行|开户行|银行账号|账号|地址|"
    r"电话|名称|项目名称|公司名称|单位名称|买方|卖方)(?:[（(][^）)]{1,16}[）)])?\s*[：:]\s*"
    r"(?:[_—\-~～·.\s年月日（）()\[\]【】/\\]|填写|填报|待填|签字|签名|盖章|签章)*$"
)

_SIGN_TOKEN_ONLY_RE = re.compile(
    r"^(?:年|月|日|填写|填报|待填|此处填写|请填写|签字|签名|盖章|签章|公章|日期|"
    r"法定代表人|授权代表|委托代理人|投标人|供应商|采购人|招标人|联系人|电话|传真|地址|邮编|"
    r"无|略|空白|见上|同上|N/?A|TBD)+$",
    re.I,
)

_MULTI_TOC_SEG_RE = re.compile(
    r"(?:第?[一二三四五六七八九十百\d]+[章节]|[\d.]+)?[^；;\n]{0,60}(?:\.{3,}|…{2,})\s*\d+[；;。]?"
)

_FORMAT_TITLE_RE = re.compile(
    r"^(?:第?[一二三四五六七八九十百\d]*[章节部分]?\s*)?(?:技术规格偏离表|技术偏离表|商务偏离表|偏离表|点对点应答表|"
    r"投标函|响应函|授权书|制造厂家授权书|承诺函|报价表|开标一览表|资格审查表|格式|封面|目录)$")

def _normalize_quote(lines: list[str]) -> str:
    joined = re.sub(r"\s+", "", "".join(str(line).strip() for line in lines))
    joined = re.sub(r"^\d{1,4}(?=[★▲]?(?:[A-Za-z]{2,12}[-_]\d|[一二三四五六七八九十\d]+[、.．]))", "", joined)
    match = re.match(r"([★▲]?)([A-Za-z]{2,12}[-_]\d{2,5})(.*)$", joined)
    if match:
        marker, code, rest = match.groups()
        return f"{marker + ' ' if marker else ''}{code}{' ' if rest else ''}{rest}"
    if joined[:1] in {"★", "▲"}:
        return f"{joined[0]} {joined[1:].lstrip()}"
    return joined

def _clean_segment(lines: list[str], noise: set[str]) -> str:
    kept: list[str] = []
    for line in lines:
        line = _strip_page_noise(line)
        if not line or _pkg_attr("_looks_like_noise")(line, noise):
            continue
        kept.append(line)
    return _normalize_quote(kept)

def _clean_quote_text(text: str, noise: set[str]) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return _clean_segment(lines, noise)

def _split_quote(quote: str, noise: set[str]) -> list[str]:
    from types import SimpleNamespace
    parts = _pkg_attr("_generic_units")([SimpleNamespace(raw_text=quote, page_or_section="正文", ordinal=1)], sentence=False)
    if len(parts) <= 1:
        return [quote]
    return [part.raw_text for part in parts if part.raw_text]

def _requirement_key(quote: str) -> str:
    numbered = _NUMBERING_RE.match(re.sub(r"^[\s★▲]+", "", quote or ""))
    if numbered:
        token = numbered.group(1)
        return ("code:" if re.match(r"[A-Za-z]", token) else "number:") + token.upper()
    return ""

def _quote_covered(line: str, items: list[_AIRequirement]) -> bool:
    target = compact(line)
    if not target:
        return False
    for item in items:
        text = compact(item.source_quote or "")
        if target in text or (len(text) >= 12 and text in target):
            return True
    return False

def _unit_coord_signature(coords: dict[str, Any] | None) -> tuple[Any, ...] | None:
    if not coords:
        return None
    return (
        coords.get("page_or_section"),
        coords.get("block_index"),
        coords.get("row_index"),
        coords.get("col"),
        coords.get("span"),
        coords.get("line_index"),
    )

def _slice_key_for(item: Any) -> tuple[int, int, int] | None:
    phys = getattr(item, "physical_index", None)
    if phys is None:
        phys = getattr(item, "source_physical_index", None)
    if phys is None:
        return None
    start = getattr(item, "slice_start", None)
    if start is None:
        start = getattr(item, "source_slice_start", None)
    end = getattr(item, "slice_end", None)
    if end is None:
        end = getattr(item, "source_slice_end", None)
    if start is None or end is None:
        raw = str(getattr(item, "raw_text", None) or getattr(item, "source_unit_text", None) or getattr(item, "source_quote", "") or "")
        return (int(phys), 0, len(raw))
    return (int(phys), int(start), int(end))

_TIMELINE_FIELDS = ("clarification_deadline", "bid_deadline", "submission_mode",
                    "presentation_required", "bid_validity_days")

_SHA_RE = re.compile(r"^[a-f0-9]{64}$")

_PRODUCT_HEADER_NAMES = {"产品名称", "设备名称", "设备品目", "采购品目", "子系统", "品目名称", "品目"}

_SEQ_HEADER_NAMES = {"序号", "项次", "编号", "条款号", "条目号", "no", "no."}

_REQ_HEADER_NAMES = {
    "技术参数及实质要求", "技术参数与实质要求", "技术实质条款", "技术要求", "技术参数",
    "参数要求", "实质性要求", "条款内容", "条款正文", "要求内容", "原文要求",
    "指标要求", "指标内容", "技术指标", "采购需求", "规格要求",
}

_VERIFY_HEADER_NAMES = {
    "验证方法", "验证方式", "验收方法", "验收证明", "证明材料", "佐证材料", "检测方式", "核验方式", "检验方法",
}

_AUX_HEADER_NAMES = {"参数组", "分类", "类别", "模块", "备注", "说明", "单位", "计量单位"}

_WORD_BANNER_RE = re.compile(
    r"^(?P<prod>.+?)\s*(?:技术参数与验收证明|技术参数及验收证明|技术规格与验收证明|技术要求与验收证明|技术参数及实质要求)$"
)

_PSEUDO_PRODUCT_RE = re.compile(
    r"^(?:第[一二三四五六七八九十百\d]+[章节]|参数组(?:\s*\d+)?|技术参数|技术要求|"
    r"商务要求|评审|评标|评分|合同|产品清单|设备清单|技术规格|采购需求|项目需求|需求说明|规格表|"
    r"附表|附件|目录|概述|总则|正文)"
)

_VENDOR_ENTITY_RE = r"(?:原厂|厂商|制造商|生产厂家)"

_CROSS_PRODUCT_SCOPE_RE = r"(?:全部|所有|各类?|跨产品|公共|通用|整体)\s*(?:产品|设备|品目|子系统)"

_VENDOR_DUTY_RE = r"(?:须|应|应当|必须|负责|承诺|提供|出具|承担|保障|配合|授权|质保|维保|售后|检测|备件|服务)"

_VENDOR_EXCLUSION_RE = re.compile(
    r"(?:均|都|一律)?不属于\s*(?:本(?:次|项目)?\s*)?(?:采购范围|招标范围|供货范围|合同范围|要求|义务)|"
    r"不纳入\s*(?:本次|本项目|采购|招标|考核|评价|范围)?|"
    r"不含\s*(?:原厂|售后|质保|维保|服务|授权)?|"
    r"(?:无需|不需要|不要求|免于|免除|不承担|不负责|取消)\s*(?:原厂|厂商|提供|出具|履行)?|"
    r"除外"
)

_TIMELINE_METADATA_RE = re.compile(
    r"^(?:澄清截止时间|投标截止时间|递交截止时间|提交截止时间|开标时间|开标方式|"
    r"是否讲标|是否述标|投标有效期|响应有效期)\s*[：:]"
)

_LEVEL_PRIORITY = {"star_disqualify": 0, "triangle_key": 1, "scoring": 2, "normal": 3}

MAX_TENDER_OCR_PAGES = 120

MAX_TIMEOUT_SPLIT_DEPTH = 3

SINGLE_UNIT_RETRY_SECONDS = 120.0


class _TenderBase:
    _ADDENDUM_NON_SOURCE_QUOTE_KEYS = frozenset({"original_quote", "old_quote", "old_text"})
    _ADDENDUM_SOURCE_QUOTE_ALIAS_KEYS = frozenset({
        "addendum_quote", "new_quote", "new_text",
        "source_quote", "source_text", "excerpt", "addendum_text",
    })
    _ADDENDUM_SCALAR_STR_KEYS = frozenset({
        "change_id", "diff_type", "change_type", "action", "op", "change",
        "target_section_path", "section_path", "target_clause_id",
        "target_clause_no", "new_clause_no", "clause_no", "addendum_no",
        "impact_summary", "note", "target_req_id", "req_id", "target_kind",
        "matched_requirement_id", "source_unit_id",
    })
    _ADDENDUM_ALLOWED_SURFACES = frozenset({"deviation", "draft", "vendor"})
    _ADDENDUM_SURFACE_MAPPING_KEYS = frozenset({"surface", "section_path"})
    _ADDENDUM_CHANGE_TYPE_MAP = {
        "added": "add", "新增": "add", "add": "add",
        "modified": "modify", "修改": "modify", "modify": "modify",
        "revoked": "revoke", "撤销": "revoke", "withdraw": "revoke",
        "withdrawn": "revoke", "deleted": "revoke", "revoke": "revoke",
        "conflict": "conflict", "冲突": "conflict",
        "clarified": "clarify", "澄清": "clarify", "note": "clarify",
    }
    def __getattr__(self, name: str) -> Any:
        raise AttributeError(name)


def _pkg_attr(name: str) -> Any:
    import sys
    pkg = sys.modules.get("core.services.workbench.tender")
    if pkg is not None and hasattr(pkg, name):
        return getattr(pkg, name)
    raise AttributeError(name)

