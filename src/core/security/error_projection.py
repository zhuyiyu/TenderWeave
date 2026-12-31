"""Safe, transport-neutral error payloads for public responses and logs."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any, get_args

from pydantic_core.core_schema import ErrorType

from core.errors import DomainError

_MESSAGES = {
    "INTERNAL_ERROR": "服务暂时无法完成请求",
    "INVALID_INPUT": "请求参数不合法，请核对后重试",
    "UNAUTHENTICATED": "请先登录或重新验证身份",
    "SCOPE_DENIED": "当前身份无权执行此操作",
    "ORIGINALS_READ_ONLY": "原件只读，无法修改",
    "ORIGINALS_HASH_MISMATCH": "原件校验未通过",
    "NOT_FOUND": "找不到请求的资源",
    "INVALID_STATE": "资源当前状态不允许此操作",
    "READONLY_UNAVAILABLE": "无法建立只读连接，请刷新后重试",
    "DEVIATION_NEEDS_SYNC": "偏离表尚未同步最新招标基线，请先重建或核对后再导出",
    "DEVIATION_DOMAIN_CONFLICT": "合并偏离行关联条款同时涉及技术与商务域，请先解除合并或统一领域",
    "UPLOAD_STORAGE_QUOTA_EXCEEDED": "上传暂存磁盘空间不足，请稍后重试或联系管理员清理空间",
    "DEVIATION_TEMPLATE_UNSUPPORTED": "当前招标未识别到可复用的偏离表原表模板，请改用标准模板",
    "EDITOR_LIMIT_EXCEEDED": "文档内容超过编辑器容量上限，请拆分后重试",
    "EXPORT_FORMULA_BLOCKED": "导出文件含活动公式，已被安全阻断",
    "UPLOAD_STORAGE_INTEGRITY_FAILED": "任务输入文件长度或摘要与接收快照不一致",
    "TASK_INPUT_MISSING": "任务输入文件缺失或已被清理，请重新上传",
    "INPUT_INTEGRITY_FAILED": "任务输入接收快照缺失或完整性异常，请重新上传",
    "WORD_TEMPLATE_MARKERS_REQUIRED": "Word 模板必须包含 gaw_toc 与 gaw_body 两处内容控件",
    "DOCX_SANITIZE_UNSUPPORTED": "该 Word 文件包含无法安全净化的结构",
    "WORD_FEATURE_UNSUPPORTED": "该 Word 包含暂不支持保真的正文对象",
    "REVIEW_INPUT_LIMIT": "体检输入超过全本或分片上限",
    "ATTACHMENT_ANCHOR_STALE": "附件插入位置已失效，请重新选择",
    "ASSEMBLY_BLOCK_ID_CONFLICT": "合稿块 ID 冲突，请重新选择章节版本",
    "TEMPLATE_MAPPING_UNCONFIRMED": "章节模板映射尚未经自然人确认",
    "CHAPTER_SLOT_MISSING": "章节 Word 槽位缺失或校验失败，请先完成分章导出",
    "ASSEMBLY_LAYOUT_DRIFT": "总标书组装过程中版式或源文件发生漂移",
    "HUMAN_LOCKED_CONFLICT": "目标内容已被人工锁定，禁止自动覆盖",
    "STYLE_DESENSITIZATION_BLOCKED": "风格规则未通过脱敏门禁",
    "BANNED_MODEL": "命中已禁用模型",
    "PRIVACY_OUTBOUND_BLOCKED": "隐私策略禁止该内容外发解析",
    "CHAPTER_CONTEXT_LIMIT": "写章材料超出单次模型上下文，系统会自动分批撰写并合并",
    "TENDER_CONTEXT_LIMIT": "招标正文超出单次拆标上下文，系统会自动分批拆解并合并",
    "TENDER_EMPTY_BODY": "未找到可读正文。检查内容、另存可读 Word/PDF，或对扫描件先做文字识别。",
    "TENDER_UNIT_LIMIT": "单个段落或单元格异常过长，系统会自动多级切分后拆解",
    "TENDER_SUPPLEMENT_LIMIT": "补抽批次超出单次上下文，系统会自动分批补抽",
    "TENDER_INCOMPLETE_EXTRACTION": "部分必核条款仍未覆盖，已发布已提取条款并留下待核告警，可在拆标告警中处置",
    "TENDER_DEADLINE_EXCEEDED": "拆标处理总时长超出截止时间，请重试或缩小文件范围",
    "CHAPTER_EVIDENCE_UNVERIFIED": "写章模型引用了无法反查的证据，请重新生成或补充证据",
    "VENDOR_PRODUCT_REASSIGNMENT_REQUIRES_CONFIRMATION": "产品组已归属其他原厂，请确认整组换厂后再提交",
    "DEVIATION_DRIFT_REJECTED": "AI 应答改变了招标数值或单位，已拒绝写入；系统会保留可核验结果，必要时请人工处理",
    "STALE_APPROVAL": "审批版本已变化，请刷新后重新确认",
    "SOURCE_CHANGED": "来源已变化，请刷新后重试",
    "IDEMPOTENCY_CONFLICT": "操作编号已用于其他请求",
    "CHECKS_BLOCKED": "存在阻断项，请处理后重试",
    "CONFIRMATION_REQUIRED": "请先完成拆标范围与偏离表四项确认后再执行写入",
    "RATE_LIMITED": "请求过于频繁，请稍后重试",
    "BUSY": "服务繁忙，请稍后重试",
    "UPSTREAM_UNAVAILABLE": "上游服务暂时不可用",
    "INVALID_MODEL_CONFIG": "模型配置无效，请检查模型分配",
    "PACK_LOAD_ERROR": "业务规则包加载失败",
    "SKILL_SECURITY_VIOLATION": "此技能未通过安全检查",
    "ANCHOR_VERIFY_FAILED": "原文锚点核验失败",
    "STALE_OUTLINE_REVISION": "大纲版本已变化，请刷新后重试",
    "STALE_REVISION": "版本已变化，请刷新后重试",
    "VENDOR_HAS_ASSIGNMENTS": "原厂仍有有效分派，请先改派",
    "VENDOR_HAS_VERIFYING_FILES": "原厂仍有核验中的回稿，暂不能删除",
    "SOURCE_VERSION_STALE": "来源业务版次(version_label)或内容已变化，请刷新后重试",
    "ANNOTATION_WINDOW_CLOSED": "当前阶段已停止接收标注",
    "CROSS_REF_BROKEN": "存在失效的跨章节引用，请修复后重试",
    "OPERATION_KEY_CONFLICT": "操作编号已用于其他请求",
    "ADDENDUM_TARGET_AMBIGUOUS": "请明确补遗适用的目标条目",
    "ACTIVE_CONTENT_BLOCKED": "文件含不允许的活动内容",
    "NOT_ACCEPTABLE": "副驾驶流式回答需要 Accept: text/event-stream",
    "COPILOT_BUSY": "当前会话正在回答，请稍后重试",
    "STALE_CONTEXT": "上下文版本已变化，请刷新后重试",
    "WORKER_UNAVAILABLE": "后台任务队列未启用，请稍后重试",
    "REVIEW_NOT_RESUMABLE": "仅失败的体检任务可以续跑",
    "SEMANTIC_REVIEW_UNAVAILABLE": "语义体检模型不可用，请检查模型设置后重试",
    "WRITING_PROMPT_BLOCKED": "自定义写作提示词包含绕过安全或校验的指令，请删除后重试",
    "PROMPT_CONTEXT_LIMIT": "输入超出模型可用上下文，系统会自动分批处理；如仍提示，请减少单次材料范围",
    "MODEL_NOT_CONFIGURED": "所选用途没有可用模型，请检查模型分配",
    "LLM_SCHEMA_VALIDATION_FAILED": "模型返回格式不符合业务要求",
    "LLM_CALL_BUDGET_EXCEEDED": "招标文件拆解超出本次调用上限，请拆分文件后重试",
    "UPSTREAM_RATE_LIMITED": "模型响应受限，请稍后重试",
    "UPSTREAM_TIMEOUT": "模型响应超时，请稍后重试",
    "GATEWAY_NETWORK_BLOCKED": "无法访问模型网关地址",
    "PROTECTED_TARGET_ASSIST_DENIED": "受保护的内容无法使用辅助编辑",
    "PARAGRAPH_SCOPE_MISMATCH": "请选择相邻且类型相同的段落",
    "MIXED_REGISTER_SELECTION": "请选择语态相同的段落",
    "SELECTION_BUDGET_EXCEEDED": "所选内容超过当前安全预算，系统已自动分段处理；如仍失败请稍后重试",
    "OPEN_HIGH_RISK_MARKS": "请处理未解决的高风险标记后再正式导出",
    "OPEN_MARKS_CONFIRMATION_REQUIRED": "请核对当前的未解决标记后确认导出",
    "ASSEMBLY_REVIEW_REQUIRED": "请完成全本总检并处理阻断项",
    "PAYLOAD_TOO_LARGE": "请求内容超过大小限制",
    "SCOPE_MISMATCH": "请求中的项目或标包与目标不一致",
    "UNAVAILABLE": "服务暂时不可用",
    "HEAVY_SLOT_UNAVAILABLE": "重型任务并发已达上限，请稍后重试",
    "RESUME_FAILED": "任务未能恢复，请刷新后重试",
    "PARAGRAPH_ASSIST_RUNTIME_FAILED": "段落辅助任务执行失败",
    "PARAGRAPH_ASSIST_VALIDATION_FAILED": "候选内容未通过段落辅助校验",
    "OCR_TASK_LEASE_LOST": "OCR 任务执行授权已失效",
    "OCR_DISABLED": "OCR 未启用",
    "OCR_PROVIDER_INVALID": "OCR 供应商配置无效",
    "OCR_NOT_AUTHORIZED": "请先确认 OCR 外部处理授权",
    "OCR_ENDPOINT_NOT_ALLOWED": "OCR 目标地址未通过安全策略检查",
    "PAGE_RANGE_INVALID": "所选页码范围不合法",
    "LIMIT_COUNT": "所选条目数量超出限制",
    "TYPE_MISMATCH": "文件类型与要求不符",
    "RASTERIZER_UNAVAILABLE": "PDF 页面渲染服务不可用",
    "RASTER_FAILED": "PDF 页面渲染失败",
    "TIMEOUT": "任务处理超时",
    "IMAGE_CORRUPT": "图片无法安全解码",
    "LIMIT_PIXELS": "图片像素超出限制",
    "MODE_INVALID": "所选导出模式不受支持",
    "SETTINGS_INVALID_INPUT": "设置参数不合法",
    "SETTINGS_PROVIDER_NOT_FOUND": "找不到指定的供应商",
    "SETTINGS_REVISION_CONFLICT": "设置已变化，请刷新后重试",
    "SETTINGS_CONFIRMATION_REQUIRED": "请先确认受影响的设置",
    "SETTINGS_BUILTIN_PROTECTED": "无法修改此内置供应商的受保护设置",
    "SETTINGS_CREDENTIAL_TARGET_CHANGED": "目标已变化，请替换或清除访问凭据",
    "SETTINGS_ENDPOINT_BLOCKED": "目标地址未通过安全策略检查",
    "SETTINGS_OCR_CONSENT_REQUIRED": "请先确认 OCR 目标的外部处理授权",
    "SETTINGS_PRECONDITION_REQUIRED": "请提供当前设置版本",
    "SETTINGS_PROBE_LIMIT": "设置检测过于频繁，请稍后重试",
    "SETTINGS_UPSTREAM_AUTH_FAILED": "上游服务拒绝鉴权，请检查访问凭据",
    "SETTINGS_UPSTREAM_REDIRECT": "上游服务返回了重定向，请检查目标设置",
    "SETTINGS_UPSTREAM_LIMIT": "上游响应超出大小限制",
    "SETTINGS_MODELS_UNSUPPORTED": "上游服务未提供可用的模型目录",
    "SETTINGS_MODEL_NOT_FOUND": "上游服务找不到所选模型",
    "SETTINGS_OCR_PROTOCOL_MISMATCH": "上游服务不支持所选的 OCR 协议",
    "SETTINGS_UPSTREAM_BAD_RESPONSE": "上游服务返回了无效响应",
    "SETTINGS_OCR_EMPTY": "上游服务没有返回 OCR 文本",
    "SETTINGS_UPSTREAM_UNREACHABLE": "暂时无法连接上游服务",
    "SETTINGS_STORE_UNAVAILABLE": "设置服务暂时不可用",
    "SETTINGS_CREDENTIAL_UNAVAILABLE": "无法读取访问凭据",
    "SETTINGS_PROBE_TIMEOUT": "上游服务响应超时",
    "OVERRIDE_CONFIRMATION_REQUIRED": "需要你确认后继续",
    "OVERRIDE_EXPIRED": "确认已过期",
    "BASELINE_REQUIRED": "当前操作缺少需要的招标资料",
    "MODEL_UNAVAILABLE": "当前模型暂不可用",
    "FORMAL_CONTENT_UNVERIFIED": "正式出件仍有未核内容",
    "WORKSPACE_UPGRADED": "项目已切换到新工作台",
    "ZONE_BUSY": "此区域正在处理其他任务",
    "ZONE_LOCKED": "此区域正在处理其他任务",
    "QUICK_WORKSPACE_EXPIRED": "临时工作区已到期",
    "DOCUMENT_SANDBOX_RESTRICTED": "暂时无法安全处理文档",
    "PROCESSING_UNAVAILABLE": "暂时无法完成处理",
    "DOCUMENT_UNSAFE": "文件无法安全读取",
    "UNSUPPORTED_DOCUMENT": "暂不支持这种文件格式",
    "OUTPUT_TOKEN_LIMIT_EXCEEDED": "模型输出已达上游物理上限，系统会自动二分或续写自愈；如仍出现，请拆分该条内容后重试",
}

_INPUT_MESSAGES = frozenset(
    {
        "word 侧须为 DOCX 源",
        "excel 侧须为 XLSX 源",
        "excel 侧须为 XLSX 源（XML 结构损坏）",
        "这项材料不能按当前分工确认，请根据招标原文调整归属",
    }
)
_RETRYABLE = frozenset(
    {
        "RATE_LIMITED",
        "BUSY",
        "UPSTREAM_UNAVAILABLE",
        "HEAVY_SLOT_UNAVAILABLE",
        "SETTINGS_PROBE_LIMIT",
        "SETTINGS_UPSTREAM_UNREACHABLE",
        "SETTINGS_STORE_UNAVAILABLE",
        "SETTINGS_PROBE_TIMEOUT",
        "UPLOAD_STORAGE_QUOTA_EXCEEDED",
    }
)

_FIELDS = frozenset(  # noqa: SIM905
    [
        "action",
        "active",
        "actor_type",
        "addendum_source_doc_id",
        "addendum_source_version",
        "annotation_id",
        "annotation_ids",
        "approver",
        "artifact_id",
        "asset_id",
        "assist_id",
        "attachment_id",
        "attachment_ids",
        "batch_id",
        "capability",
        "char_start",
        "checkpoint_id",
        "cited_evidence_ids",
        "confirmed_addendum_directives",
        "confirmed_owner_ids",
        "db_name",
        "deviation_rows",
        "disposition_scope",
        "document_id",
        "draft_id",
        "evidence_id",
        "evidence_refs",
        "expected_annotation_revision",
        "expected_batch_revision",
        "expected_body_revision",
        "expected_checkpoint_revision",
        "expected_content_revision",
        "expected_intake_revision",
        "expected_outline_revision",
        "expected_requirement_revision",
        "expected_revision",
        "expected_targets",
        "export_mode",
        "export_profile_id",
        "file",
        "companion_docx",
        "finding_id",
        "formula_cells",
        "from_run_id",
        "host",
        "item_id",
        "item_revision",
        "kind",
        "ledger_bindings",
        "linked_mark_ids",
        "lot_id",
        "mark_id",
        "material_owner",
        "mode",
        "name",
        "ocr_unit_id",
        "operation_key",
        "ordered_groups",
        "out",
        "outline_revision",
        "owner_epoch",
        "pack_id",
        "page_no",
        "page_or_section",
        "page_range",
        "paragraph_id",
        "parent_section_id",
        "plan_id",
        "project_id",
        "proposal_id",
        "quote",
        "reason",
        "relative_path",
        "report_id",
        "resolve_mark_refs",
        "result_id",
        "return_stage",
        "review_run_id",
        "reviewed_text",
        "row_id",
        "row_refs",
        "run_id",
        "scope",
        "section_id",
        "section_ids",
        "selected_paragraphs",
        "sort_order",
        "source_doc_id",
        "source_kind",
        "source_quote",
        "source_run_id",
        "source_version",
        "start_stage",
        "target_req_id",
        "target_req_ids",
        "target_section_id",
        "targets",
        "task_id",
        "task_progress",
        "template_id",
        "unit_id",
        "unit_ids",
        "upload_id",
        "vendor_label",
        "version",
        "whole_bid_assembly_qa",
    ]
)

_Validator = Callable[[Any], Any]


def _integer(lower: int = 0, upper: int = (1 << 63) - 1) -> _Validator:
    return lambda value: value if type(value) is int and lower <= value <= upper else None


def _clamped_int(lower: int = 0, upper: int = (1 << 31) - 1) -> _Validator:
    def validate(value: object) -> int | None:
        if type(value) is not int or value < lower:
            return None
        return upper if value > upper else value

    return validate


def _choice(options: frozenset[str]) -> _Validator:
    return lambda value: value if type(value) is str and value in options else None


def _identifier(pattern: str) -> _Validator:
    matches = re.compile(pattern).fullmatch
    return lambda value: value if type(value) is str and len(value) <= 64 and matches(value) else None


def _fields(value: object, rules: Mapping[str, _Validator]) -> dict[str, Any]:
    if type(value) is not dict:
        return {}
    public = {}
    for key, validate in rules.items():
        item = validate(value.get(key))
        if item is not None:
            public[key] = item
    return public


def _bounded_list(validate: _Validator) -> _Validator:
    def project(value: object) -> list[Any] | None:
        if type(value) is not list:
            return None
        return [item for entry in value[:100] if (item := validate(entry)) is not None]

    return project


_nonnegative = _integer()
_mark_id = _identifier(r"MRK-[0-9A-F]{20}")
_document_id = _identifier(r"(?:working|(?:ART|RUN|DOC|SRC)-[0-9A-Fa-f]{20})")
_section_id = _identifier(r"SEC-[0-9A-F]{20}")
_row_id = _identifier(r"ROW-[0-9A-F]{20}")
_paragraph_id = _identifier(r"PARA-(?:SEC|ROW)-[0-9A-F]{20}")
_request_id = _identifier(r"ERR-[0-9a-f]{32}")
_REQUEST_ORIGINS = frozenset({"local", "http", "api", "mcp", "cli", "worker"})
_state = _choice(frozenset({"open", "resolved", "needs_recheck"}))
_severity = _choice(frozenset({"blocker", "high", "warning", "info", "low", "medium", "human_decision_required"}))
_finding_code = _choice(
    frozenset(
        {
            "AI_OWNER_SELF_APPROVAL_DENIED",
            "BIDDER_OWN_MATERIAL_MISASSIGNED",
            "DELIVERABLE_OWNER_MISMATCH",
            "QUOTE_STAGE_ITEM_LEAK_OR_AUTOFILL",
            "QUOTE_STAGE_VENDOR_ITEM_SUSPECTED_OMISSION",
            "VENDOR_OWNER_ESCALATION_FORBIDDEN",
            "VENDOR_OWNER_MISSING_ANCHOR",
            "CHECKLIST_AI_PACKAGING_DETECTED",
            "CHECKLIST_EMPTY_SCOPE_OR_ALERT_IN_BODY",
            "CHECKLIST_HIGHLIGHT_POLICY_VIOLATION",
            "CHECKLIST_HIGHLIGHT_RATIO_EXCEEDED",
            "CHECKLIST_INTERNAL_OR_QUOTE_LEAK",
            "CHECKLIST_META_LABEL_LEAK",
            "CHECKLIST_TYPOGRAPHY_VIOLATION",
            "CHECKLIST_VERBATIM_FIDELITY_LOW",
            "DOCX_FIELD_MISSING",
            "DOCX_MANUAL_PAGE_BREAK_OR_IMAGE_OVERFLOW",
            "DOCX_MULTILEVEL_HEADING_DRIFT",
            "DOCX_OOXML_RPR_OR_THEME_VIOLATION",
            "FORBIDDEN_RELEASE_VERDICT_PHRASE",
            "ANCHOR_VERIFY_FAILED",
        }
    )
)


def _mark(value: object) -> dict[str, Any] | None:
    public = _fields(
        value,
        {
            "mark_id": _mark_id,
            "mark_type": _choice(frozenset({"needs_edit", "needs_evidence", "important", "note"})),
            "document_kind": _choice(frozenset({"working", "artifact", "source"})),
            "document_id": _document_id,
            "paragraph_id": _paragraph_id,
            "locator": lambda item: _fields(item, {"section_id": _section_id, "row_id": _row_id}) or None,
            "paragraph_index": _nonnegative,
            "content_revision": _nonnegative,
            "resolved_content_revision": _nonnegative,
            "current_content_revision": _nonnegative,
            "revision": _nonnegative,
            "state": _state,
            "effective_state": _state,
        },
    )
    return public if "mark_id" in public else None


def _finding(value: object) -> dict[str, Any] | None:
    return (
        _fields(
            value,
            {
                "rule_id": _identifier(r"DET-(?:00[1-9]|01[0-9]|020)"),
                "code": _finding_code,
                "severity": _severity,
                "blocking": lambda item: item if type(item) is bool else None,
            },
        )
        or None
    )


_MARK_DETAILS = {
    "marks_revision": _nonnegative,
    "mark_ids": _bounded_list(_mark_id),
    "open_high_risk": _bounded_list(_mark),
    "informational_marks": _bounded_list(_mark),
    "hidden_count": _nonnegative,
}
_MODEL_REASON = _choice(
    frozenset(
        {
            "unconfigured",
            "missing",
            "unassigned",
            "provider_disabled",
            "model_disabled",
            "credential_unavailable",
            "policy_blocked",
            "address_policy",
            "endpoint_syntax",
            "configuration",
        }
    )
)
TENDER_ERROR_CODES = frozenset(
    {
        "TENDER_EMPTY_BODY",
        "TENDER_UNIT_LIMIT",
        "TENDER_CONTEXT_LIMIT",
        "TENDER_SUPPLEMENT_LIMIT",
        "TENDER_INCOMPLETE_EXTRACTION",
        "TENDER_DEADLINE_EXCEEDED",
    }
)
_TENDER_REASONS_BY_CODE: dict[str, frozenset[str]] = {
    "TENDER_EMPTY_BODY": frozenset({"empty_body", "unreadable_body", "scanned_body"}),
    "TENDER_UNIT_LIMIT": frozenset({"abnormal_unit"}),
    "TENDER_CONTEXT_LIMIT": frozenset({"too_many_batches"}),
    "TENDER_SUPPLEMENT_LIMIT": frozenset({"supplement_limit"}),
    "TENDER_INCOMPLETE_EXTRACTION": frozenset({"incomplete_extraction"}),
    "TENDER_DEADLINE_EXCEEDED": frozenset({"deadline_exceeded"}),
}
_TENDER_INT_RULES: dict[str, _Validator] = {
    "planned_batches": _clamped_int(0, 101),
    "max_batches": _clamped_int(0, 101),
    "supplement_batches": _clamped_int(0, 13),
    "max_supplement_batches": _clamped_int(0, 13),
    "unit_count": _clamped_int(0, (1 << 31) - 1),
    "total_chars": _clamped_int(0, (1 << 31) - 1),
    "kept_chapters": _clamped_int(0, (1 << 31) - 1),
    "skipped_chapters": _clamped_int(0, (1 << 31) - 1),
    "max_unit_chars": _clamped_int(0, (1 << 31) - 1),
    "missing_units": _clamped_int(0, (1 << 31) - 1),
}


def _tender_detail_rules(code: str) -> dict[str, _Validator]:
    return {
        "reason": _choice(_TENDER_REASONS_BY_CODE[code]),
        "ocr_calls": _clamped_int(0, 10_000),
        "ocr_log_ids": _bounded_list(_identifier(r"[A-Za-z0-9:_-]{1,64}")),
        **_TENDER_INT_RULES,
    }


def sanitize_tender_error_details(code: str, details: object) -> dict[str, Any]:
    """Validate and clamp tender failure statistics with a closed whitelist."""
    if code not in TENDER_ERROR_CODES:
        return {}
    return _fields(details, _tender_detail_rules(code))


_UPSTREAM_STATUS = {"upstream_status": _integer(100, 599)}
_TENDER_HREF = re.compile(r"/projects/[A-Za-z0-9][A-Za-z0-9_-]{0,63}/lots/[A-Za-z0-9][A-Za-z0-9_-]{0,63}/tender")
V11_ERROR_CODES = frozenset(
    {
        "OVERRIDE_CONFIRMATION_REQUIRED",
        "OVERRIDE_EXPIRED",
        "BASELINE_REQUIRED",
        "MODEL_UNAVAILABLE",
        "FORMAL_CONTENT_UNVERIFIED",
        "WORKSPACE_UPGRADED",
        "ZONE_BUSY",
        "QUICK_WORKSPACE_EXPIRED",
        "DOCUMENT_SANDBOX_RESTRICTED",
        "PROCESSING_UNAVAILABLE",
        "DOCUMENT_UNSAFE",
        "UNSUPPORTED_DOCUMENT",
        "VENDOR_HAS_ASSIGNMENTS",
        "VENDOR_HAS_VERIFYING_FILES",
        "OUTPUT_TOKEN_LIMIT_EXCEEDED",
    }
)


def _public_challenge(value: object) -> dict[str, Any] | None:
    if type(value) is not dict:
        return None
    allowed = {
        "challenge_id",
        "action",
        "target_type",
        "target_id",
        "target_revision",
        "risk_summary",
        "risks",
        "statement_text",
        "statement_version",
        "expires_at",
    }
    public = {key: value[key] for key in allowed if key in value}
    if hasattr(public.get("expires_at"), "isoformat"):
        public["expires_at"] = public["expires_at"].isoformat().replace("+00:00", "Z")
    return public if {"challenge_id", "action", "statement_text"} <= set(public) else None


_DETAILS: dict[str, dict[str, _Validator]] = {
    "RATE_LIMITED": {"retry_after": _integer(0, 86400)},
    "OVERRIDE_CONFIRMATION_REQUIRED": {
        "challenge": _public_challenge,
        "user_title": lambda value: value if type(value) is str and len(value) <= 120 else None,
        "user_reason": lambda value: value if type(value) is str and len(value) <= 500 else None,
        "user_next_step": lambda value: value if type(value) is str and len(value) <= 300 else None,
    },
    "OVERRIDE_EXPIRED": {"href": lambda value: value if type(value) is str and value.startswith("/") else None},
    "BASELINE_REQUIRED": {
        "href": lambda value: value if type(value) is str and _TENDER_HREF.fullmatch(value) else None
    },
    "MODEL_UNAVAILABLE": {"href": lambda value: value if type(value) is str and value.startswith("/") else None},
    "FORMAL_CONTENT_UNVERIFIED": {
        "finding_ids": _bounded_list(_identifier(r"[A-Za-z0-9_-]{1,64}")),
        "reason_code": _choice(
            frozenset({"FORMAL_PLACEHOLDER_REMAINS", "FORMAL_REDLINE_REMAINS", "DEVIATION_NEEDS_SYNC"})
        ),
        "needs_sync": _nonnegative,
    },
    "WORKSPACE_UPGRADED": {"href": lambda value: value if type(value) is str and value.startswith("/") else None},
    "ZONE_BUSY": {"zone_id": _identifier(r"[A-Za-z0-9:_-]{1,150}"), "task_id": _identifier(r"[A-Za-z0-9_-]{1,64}")},
    "ZONE_LOCKED": {"zone_id": _identifier(r"[A-Za-z0-9:_-]{1,150}"), "task_id": _identifier(r"[A-Za-z0-9_-]{1,64}")},
    "QUICK_WORKSPACE_EXPIRED": {"href": lambda value: value if type(value) is str and value.startswith("/") else None},
    "DOCUMENT_SANDBOX_RESTRICTED": {
        "href": lambda value: value if type(value) is str and value.startswith("/") else None
    },
    "UNSUPPORTED_DOCUMENT": {
        "allowed_formats": _bounded_list(lambda value: value if type(value) is str and len(value) < 20 else None)
    },
    "DOCUMENT_UNSAFE": {"safe_reason": lambda value: value if type(value) is str and len(value) <= 120 else None},
    "PAYLOAD_TOO_LARGE": {"max_bytes": _nonnegative, "max_expanded_bytes": _nonnegative},
    "EDITOR_LIMIT_EXCEEDED": {
        "dimension": _choice(frozenset({"blocks", "characters", "grid", "bytes"})),
        "actual": _nonnegative,
        "limit": _nonnegative,
    },
    "CHAPTER_CONTEXT_LIMIT": {"actual": _nonnegative, "limit": _nonnegative, "dispatch_count": _nonnegative},
    **{code: _tender_detail_rules(code) for code in TENDER_ERROR_CODES},
    "DEVIATION_DOMAIN_CONFLICT": {
        "row_id": _identifier(r"[A-Za-z0-9_-]{1,64}"),
        "domain": _choice(frozenset({"technical", "commercial"})),
    },
    "STALE_REVISION": {"current": _nonnegative, "current_revision": _nonnegative, **_MARK_DETAILS},
    "STALE_OUTLINE_REVISION": {"current": _nonnegative},
    "INVALID_STATE": {"current": _nonnegative, "current_revision": _nonnegative, "duplicates": _nonnegative},
    "SCOPE_DENIED": {
        "action": _choice(
            frozenset(
                {
                    "lot.read",
                    "lot.mutate",
                    "workflow.review",
                    "artifact.read",
                    "artifact.export",
                    "artifact.read_internal",
                    "ocr.confirm",
                    "material.confirm",
                    "ocr.send",
                    "pack.read",
                }
            )
        )
    },
    "OPEN_HIGH_RISK_MARKS": _MARK_DETAILS,
    "OPEN_MARKS_CONFIRMATION_REQUIRED": _MARK_DETAILS,
    "ASSEMBLY_REVIEW_REQUIRED": {
        "require_assembly_review": lambda value: True if value is True else None,
        "review_run_id": _identifier(r"REV-[0-9A-F]{20}"),
        "finding_id": _identifier(r"F-[0-9]{4,6}"),
    },
    "INVALID_INPUT": {"findings": _bounded_list(_finding)},
    "CHECKS_BLOCKED": {"findings": _bounded_list(_finding)},
    "CONFIRMATION_REQUIRED": {
        "reason": lambda value: value if type(value) is str and len(value) <= 64 else None,
        "changed_req_ids": _bounded_list(_identifier(r"[A-Za-z0-9_.:/\-\u4e00-\u9fff]{1,64}")),
        "reopened_scope": _bounded_list(_identifier(r"[A-Za-z0-9_.:/\-\u4e00-\u9fff]{1,64}")),
    },
    "WRITING_PROMPT_BLOCKED": {
        "slot": _choice(frozenset({"chapter_draft", "inline_rewrite", "outline_gen", "deviation_draft"})),
        "field": _choice(frozenset({"global", "request"})),
        "reason": _choice(frozenset({"bypass_instruction", "too_long"})),
    },
    "PROMPT_CONTEXT_LIMIT": {
        "slot": _choice(frozenset({"chapter_draft", "inline_rewrite", "outline_gen", "deviation_draft"})),
        "reason": _choice(frozenset({"writing_prompt_block_exceeds_32k"})),
        "estimated_tokens": _nonnegative,
        "context_window": _nonnegative,
    },
    "MODEL_NOT_CONFIGURED": {
        "reason": _MODEL_REASON,
        "slot": _choice(
            frozenset(
                {"main", "fast", "tender_parse", "vendor_verify", "deviation", "draft_rewrite", "bid_review", "copilot"}
            )
        ),
        "purpose": _choice(frozenset({"regular", "classification"})),
    },
    "SETTINGS_INVALID_INPUT": {"reason": _MODEL_REASON},
    "SETTINGS_ENDPOINT_BLOCKED": {"reason": _MODEL_REASON},
    "SETTINGS_REVISION_CONFLICT": {"current_revision": _nonnegative},
    **{
        code: _UPSTREAM_STATUS
        for code in (
            "SETTINGS_UPSTREAM_AUTH_FAILED",
            "SETTINGS_UPSTREAM_REDIRECT",
            "SETTINGS_UPSTREAM_LIMIT",
            "SETTINGS_MODELS_UNSUPPORTED",
            "SETTINGS_MODEL_NOT_FOUND",
            "SETTINGS_OCR_PROTOCOL_MISMATCH",
            "SETTINGS_UPSTREAM_BAD_RESPONSE",
            "SETTINGS_OCR_EMPTY",
            "SETTINGS_UPSTREAM_UNREACHABLE",
            "SETTINGS_PROBE_TIMEOUT",
        )
    },
}


_ASSIST_MESSAGES = frozenset(
    {
        "辅助任务的大纲或 Pack 版本已变化",
        "排队期间选区依据或标记已发生变化",
        "选区内容或对象版本已变化",
        "选区包含只读、受保护或不可辅助的内容",
        "选区必须按阅读顺序连续",
        "选区必须属于同一类型",
        "选区须使用同一语态",
        "请拆分超出预算的选区",
        "关联标记必须唯一、位于本选区且仍在当前版本开放",
    }
)


def paragraph_assist_error_message(error: DomainError) -> str:
    if error.message in _ASSIST_MESSAGES:
        return error.message
    return project_error(error)["message"]


_ACTION_TYPES = frozenset(
    {
        "open_model_settings",
        "retry",
        "explicit_rule_fallback",
        "refresh",
        "replace_file",
        "request_access",
        "contact_admin",
    }
)
_ACTION_LABELS = {
    "open_model_settings": "前往模型设置",
    "retry": "重试",
    "explicit_rule_fallback": "使用基础规则兜底（非 AI 生成）",
    "refresh": "刷新后重试",
    "replace_file": "更换文件后重试",
    "request_access": "申请访问权限",
    "contact_admin": "联系管理员",
}


def _public_action(value: object) -> dict[str, Any] | None:
    if not isinstance(value, dict) or value.get("type") not in _ACTION_TYPES:
        return None
    if not isinstance(value.get("label"), str) or not 1 <= len(value["label"]) <= 80:
        return None
    out = {"type": value["type"], "label": value["label"]}
    if value["type"] == "open_model_settings":
        slot = value.get("slot")
        if slot in {
            "main",
            "fast",
            "tender_parse",
            "vendor_verify",
            "deviation",
            "draft_rewrite",
            "bid_review",
            "copilot",
        }:
            out["slot"] = slot
    if value["type"] == "retry":
        out["mode"] = value.get("mode") if value.get("mode") in {"same_request", "new_attempt"} else "same_request"
    if value["type"] == "explicit_rule_fallback":
        out["requires_confirmation"] = True
    return out


def _default_action(code: str, details: dict[str, Any]) -> dict[str, Any]:
    href = details.get("href")
    if code == "BASELINE_REQUIRED" and isinstance(href, str) and _TENDER_HREF.fullmatch(href):
        return {"type": "open_tender", "label": "前往招标", "href": href}
    slot = (
        details.get("slot")
        if details.get("slot")
        in {
            "main",
            "fast",
            "tender_parse",
            "vendor_verify",
            "deviation",
            "draft_rewrite",
            "bid_review",
            "copilot",
        }
        else None
    )
    if code in {
        "MODEL_NOT_CONFIGURED",
        "SETTINGS_ENDPOINT_BLOCKED",
        "MODEL_UNAVAILABLE",
        "SETTINGS_UPSTREAM_AUTH_FAILED",
        "SETTINGS_MODEL_NOT_FOUND",
        "SETTINGS_CREDENTIAL_UNAVAILABLE",
        "GATEWAY_NETWORK_BLOCKED",
    }:
        action = {"type": "open_model_settings", "label": _ACTION_LABELS["open_model_settings"]}
        if slot:
            action["slot"] = slot
        return action
    if code in {
        "RATE_LIMITED",
        "BUSY",
        "UPSTREAM_RATE_LIMITED",
        "UPSTREAM_TIMEOUT",
        "SETTINGS_UPSTREAM_UNREACHABLE",
        "SETTINGS_PROBE_TIMEOUT",
        "LLM_SCHEMA_VALIDATION_FAILED",
        "UPSTREAM_UNAVAILABLE",
    }:
        return {"type": "retry", "label": _ACTION_LABELS["retry"], "mode": "same_request"}
    if code in {
        "STALE_REVISION",
        "IDEMPOTENCY_CONFLICT",
        "SOURCE_VERSION_CONFLICT",
        "STALE_APPROVAL",
        "OVERRIDE_EXPIRED",
        "WORKSPACE_UPGRADED",
        "SETTINGS_REVISION_CONFLICT",
        "ZONE_BUSY",
        "ZONE_LOCKED",
        "ATTACHMENT_ANCHOR_STALE",
        "ASSEMBLY_BLOCK_ID_CONFLICT",
        "VENDOR_PRODUCT_REASSIGNMENT_REQUIRES_CONFIRMATION",
        "DEVIATION_DOMAIN_CONFLICT",
    }:
        return {"type": "refresh", "label": _ACTION_LABELS["refresh"]}
    if code == "PAYLOAD_TOO_LARGE" or code in {
        "INVALID_INPUT",
        "PARSE_LIMIT_EXCEEDED",
        "PARSE_FAILED",
        "LLM_CALL_BUDGET_EXCEEDED",
        "TENDER_CONTEXT_LIMIT",
        "TENDER_EMPTY_BODY",
        "TENDER_UNIT_LIMIT",
        "TENDER_SUPPLEMENT_LIMIT",
        "TENDER_INCOMPLETE_EXTRACTION",
    }:
        return {"type": "replace_file", "label": _ACTION_LABELS["replace_file"]}
    if code == "TENDER_DEADLINE_EXCEEDED":
        return {"type": "retry", "label": _ACTION_LABELS["retry"], "mode": "new_attempt"}
    if code == "SCOPE_DENIED":
        return {"type": "request_access", "label": _ACTION_LABELS["request_access"]}
    if code in {"WRITING_PROMPT_BLOCKED", "PROMPT_CONTEXT_LIMIT"}:
        return {"type": "retry", "label": "调整提示词或重试", "mode": "new_attempt"}
    if code == "SETTINGS_INVALID_INPUT":
        return {"type": "retry", "label": "修正输入后重试", "mode": "new_attempt"}
    if code == "INTERNAL_ERROR" or code.startswith("SETTINGS_"):
        return {"type": "contact_admin", "label": _ACTION_LABELS["contact_admin"]}
    return {"type": "retry", "label": _ACTION_LABELS["retry"], "mode": "same_request"}


def project_error(
    error: BaseException | None = None,
    *,
    code: str | None = None,
    details: object = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Build the public envelope from a domain exception or an adapter-owned code.

    Persisted errors can be projected by code alone. Adapters may supply a local request
    identifier or a generated ``ERR-<uuid hex>`` correlation ID. Transport status and
    headers belong to the adapter.
    """
    domain = error if isinstance(error, DomainError) else None
    if domain is not None:
        code, details = domain.code, domain.details
    if type(code) is not str or code not in _MESSAGES:
        code = "INTERNAL_ERROR"
    retryable = code in _RETRYABLE
    if (
        domain is not None
        and code not in TENDER_ERROR_CODES
        and code != "INTERNAL_ERROR"
        and type(domain.retryable) is bool
    ):
        retryable = domain.retryable
    origin = request_id
    if origin is None and domain is not None:
        origin = domain.request_id
    safe_id = _request_id(request_id) or _choice(_REQUEST_ORIGINS)(origin) or "local"
    message = _MESSAGES[code]
    if code == "INVALID_INPUT" and domain is not None:
        message = _choice(_INPUT_MESSAGES)(domain.message) or message
    payload = {"code": code, "message": message, "request_id": safe_id, "retryable": retryable}
    if domain is not None and code != "INTERNAL_ERROR":
        field = _choice(_FIELDS)(domain.field)
        if field is not None:
            payload["field"] = field
    if code in TENDER_ERROR_CODES:
        public = sanitize_tender_error_details(code, details)
    else:
        public = _fields(details, _DETAILS.get(code, {}))
        if isinstance(details, dict):
            fallback = _public_action(details.get("fallback_action"))
            if fallback is not None:
                public["fallback_action"] = fallback
    if public:
        payload["details"] = public
    if code == "TENDER_CONTEXT_LIMIT" and public.get("reason") == "too_many_batches":
        payload["message"] = "正文超过可处理批数，系统已自动分批处理；如仍失败请稍后重试。"
    if code in V11_ERROR_CODES:
        payload["user_title"] = payload["message"]
        payload["user_reason"] = (
            public.get("user_reason")
            or (public.get("challenge", {}).get("risk_summary") if isinstance(public.get("challenge"), dict) else None)
            or payload["message"]
        )
        payload["user_next_step"] = public.get("user_next_step") or "请核对当前状态后重试，仍无法继续时联系管理员。"
        if code == "BASELINE_REQUIRED" and public.get("href"):
            payload["user_next_step"] = "请前往招标页面补充招标资料后重试。"
    what = payload.get("user_title") or ("操作未完成" if code == "INTERNAL_ERROR" else payload["message"])
    payload["what"] = what
    payload["reason"] = f"{payload['message']}（错误码：{code}）"
    payload["action"] = _default_action(code, public)
    return payload


def log_tender_warning(target_logger: Any, public_payload: Mapping[str, Any]) -> None:
    """Emit a strictly sanitized warning for controlled tender ingestion failures."""
    code = public_payload.get("code")
    if type(code) is not str or code not in TENDER_ERROR_CODES:
        return
    raw_req = public_payload.get("request_id")
    safe_req = raw_req if (type(raw_req) is str and (_request_id(raw_req) or raw_req in _REQUEST_ORIGINS)) else None
    projected = project_error(
        code=code,
        details=sanitize_tender_error_details(code, public_payload.get("details")),
        request_id=safe_req,
    )
    event = {
        "event": "tender_ingest_error",
        "code": projected["code"],
        "request_id": projected["request_id"],
        "message": projected["message"],
        "retryable": projected["retryable"],
        "what": projected["what"],
        "reason": projected["reason"],
        "action": projected["action"],
        "details": projected.get("details") or {},
    }
    target_logger.warning("tender_ingest_error %s", json.dumps(event, ensure_ascii=False, separators=(",", ":")))


_SETTINGS_ERRORS = {
    "UNAUTHENTICATED": (401, "Authentication is required.", False),
    "SCOPE_DENIED": (403, "Permission to manage settings is required.", False),
    "SETTINGS_PROVIDER_NOT_FOUND": (404, "The settings provider was not found.", False),
    "SETTINGS_REVISION_CONFLICT": (409, "Settings have changed. Refresh and retry.", False),
    "SETTINGS_REVIEW_VISUAL_TARGET_CHANGED": (409, "体检视觉模型或目标已变更，请重新确认授权。", False),
    "SETTINGS_CONFIRMATION_REQUIRED": (409, "Confirm the affected settings before proceeding.", False),
    "SETTINGS_BUILTIN_PROTECTED": (409, "The built-in provider is protected.", False),
    "PAYLOAD_TOO_LARGE": (413, "The settings request exceeds the body limit.", False),
    "SETTINGS_INVALID_INPUT": (422, "The settings request contains invalid input.", False),
    "SETTINGS_ENDPOINT_BLOCKED": (422, "The endpoint was blocked by policy.", False),
    "SETTINGS_CREDENTIAL_TARGET_CHANGED": (422, "Replace or clear the credential for the changed endpoint.", False),
    "SETTINGS_OCR_CONSENT_REQUIRED": (422, "Confirmation for the OCR target is required.", False),
    "SETTINGS_REVIEW_VISUAL_CONSENT_REQUIRED": (422, "请确认标书体检视觉核验授权。", False),
    "OCR_DISABLED": (422, "OCR is disabled.", False),
    "SETTINGS_PRECONDITION_REQUIRED": (428, "The settings If-Match header is required.", False),
    "SETTINGS_PROBE_LIMIT": (429, "The settings probe limit was reached.", True),
    "SETTINGS_UPSTREAM_AUTH_FAILED": (502, "The upstream service rejected authentication.", False),
    "SETTINGS_UPSTREAM_REDIRECT": (502, "The upstream service returned a redirect.", False),
    "SETTINGS_UPSTREAM_LIMIT": (502, "The upstream response exceeded the allowed limits.", False),
    "SETTINGS_MODELS_UNSUPPORTED": (502, "The upstream service does not provide a model catalog.", False),
    "SETTINGS_MODEL_NOT_FOUND": (502, "The upstream service could not find the model.", False),
    "SETTINGS_OCR_PROTOCOL_MISMATCH": (502, "The upstream service does not support the selected OCR protocol.", False),
    "SETTINGS_UPSTREAM_BAD_RESPONSE": (502, "The upstream service returned an invalid response.", False),
    "WRITING_PROMPT_BLOCKED": (422, "The custom writing prompt contains a blocked instruction.", False),
    "PROMPT_CONTEXT_LIMIT": (422, "The request exceeds the model context budget.", False),
    "SETTINGS_OCR_EMPTY": (502, "The upstream service returned no OCR text.", False),
    "SETTINGS_UPSTREAM_UNREACHABLE": (502, "The upstream service could not be reached.", True),
    "SETTINGS_STORE_UNAVAILABLE": (503, "The settings service is unavailable.", True),
    "SETTINGS_CREDENTIAL_UNAVAILABLE": (503, "The settings credential is unavailable.", False),
    "SETTINGS_PROBE_TIMEOUT": (504, "The settings probe timed out.", True),
}

_SETTINGS_SLOTS = frozenset(
    {
        "general",
        "main",
        "fast",
        "extract",
        "draft",
        "review",
        "embedding",
        "rerank",
        "ocr",
        "ocr.vision",
        "vision",
        "tender_parse",
        "vendor_verify",
        "deviation",
        "deviation_draft",
        "chapter_draft",
        "draft_rewrite",
        "bid_review",
        "copilot",
        "copilot_qa",
        *(f"stage_{i}" for i in range(1, 6)),
    }
)

_SETTINGS_REASONS = frozenset(
    {
        "required",
        "invalid",
        "out_of_range",
        "unknown_field",
        "duplicate",
        "conflict",
        "not_found",
        "disabled",
        "blocked",
        "target_changed",
        "confirmation_required",
        "timeout",
        "dns",
        "connect",
        "tls",
        "redirect",
        "auth",
        "bad_response",
        "unsupported",
        "empty",
        "too_large",
        "bypass_instruction",
        "control_character",
        "writing_prompt_type",
        "too_long",
        "writing_prompt_block_exceeds_32k",
        "unknown_writing_slot",
    }
)


_PROBE_ID = re.compile(r"(?:[a-f0-9]{16}|[a-f0-9]{32}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})")


def project_settings_error(
    code: str,
    details: object = None,
    *,
    status: int | None = None,
    allowed_fields: frozenset[str] = frozenset(),
) -> tuple[int, dict[str, Any]]:
    """Preserve the settings wire contract while projecting only known values."""
    if (
        type(code) is not str
        or code not in _SETTINGS_ERRORS
        or (status is not None and status != _SETTINGS_ERRORS[code][0])
    ):
        code, details = "SETTINGS_STORE_UNAVAILABLE", None
    status, message, retryable = _SETTINGS_ERRORS[code]
    if code == "SETTINGS_REVISION_CONFLICT":
        rules = {"current_revision": _nonnegative}
    elif code == "SETTINGS_CONFIRMATION_REQUIRED":
        rules = {"affected_slots": _bounded_list(_choice(_SETTINGS_SLOTS))}
    else:
        rules = {}
        if status == 422:
            rules["field"] = _choice(allowed_fields)
        if status in {502, 504}:
            rules.update(
                {
                    **_UPSTREAM_STATUS,
                    "probe_id": lambda value: value if type(value) is str and _PROBE_ID.fullmatch(value) else None,
                    "elapsed_ms": _nonnegative,
                }
            )
        if status in {422, 502, 504}:
            rules["reason"] = _choice(_SETTINGS_REASONS)
    public = _fields(details, rules)
    if "affected_slots" in public:
        public["affected_slots"] = list(dict.fromkeys(public["affected_slots"]))
    payload = {"code": code, "message": message, "retryable": retryable}
    if public:
        payload["details"] = public
    payload["what"] = message if code != "INTERNAL_ERROR" else "操作未完成"
    payload["reason"] = f"{message}（错误码：{code}）"
    payload["action"] = _default_action(code, public)
    return status, payload


_VALIDATION_TYPES = frozenset(get_args(ErrorType))


def project_validation_errors(
    errors: Sequence[dict[str, Any]],
    locate: Callable[[tuple[Any, ...], str], list[str | int]],
) -> list[dict[str, Any]]:
    """Project Pydantic errors using the adapter's declared schema for locations."""
    items = []
    for error in errors[:20]:
        kind = error.get("type")
        if type(kind) is not str or kind not in _VALIDATION_TYPES:
            kind = "value_error"
        loc = error.get("loc")
        location = locate(tuple(loc[:16]), kind) if isinstance(loc, (tuple, list)) else []
        items.append({"loc": location, "type": kind, "msg": "参数校验失败"})
    return items
