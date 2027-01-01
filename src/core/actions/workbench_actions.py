"""V1.6 live-canvas ActionRegistry additions (single source of truth for Agent tools)."""

from __future__ import annotations

from dataclasses import replace
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from core.actions.registry import ActionRegistry, ActionSpec, _spec


class TenderItemsListInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    level: Literal["all", "star_disqualify", "triangle_key", "scoring", "normal"] | None = None
    domain: Literal["all", "technical", "commercial"] = "all"
    q: str | None = Field(default=None, max_length=80)
    limit: int = Field(default=30, ge=1, le=100)


class DeviationRowsListInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    domain: Literal["all", "technical", "commercial"] = "technical"
    q: str | None = Field(default=None, max_length=80)
    status: Literal["all", "red_pending", "black_ready", "needs_vendor_confirm"] | None = None
    readiness_color: Literal["all", "red_pending", "black_ready", "needs_vendor_confirm"] | None = None
    limit: int = Field(default=30, ge=1, le=100)


class ReviewFindingsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    report_id: str = Field(min_length=1, max_length=128, description="体检报告编号；请先调用 review.check_status 查询是否存在报告")


class DraftBlocksReadInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["module", "assembly"] = Field(description="正文类型：module=章节，assembly=合稿")
    target_id: str = Field(min_length=1, max_length=128, description="章节编号或合稿编号；请先查询 document-modules 列表")

# Every entry maps to an existing V1.5/V1.6 HTTP action or the small V1.6 agent seam.
# Path parameters are kept in the HTTP path; the Sidecar resolves them from RunRequest
# and the Pi tool arguments without ever constructing a command line.
WORKBENCH_ACTION_SPECS: list[ActionSpec] = [
    _spec(
        "projects.create",
        "新建投标项目",
        "project.manage",
        "POST",
        "/api/v1/projects",
        ("project", "create"),
        workspace_event="workspace.updated",
        requires_human=True,
    ),
    _spec(
        "lots.create",
        "新建标包",
        "project.manage",
        "POST",
        "/api/v1/projects/{project_id}/lots",
        ("lot", "create"),
        workspace_event="workspace.updated",
        requires_human=True,
    ),
    _spec(
        "tender.extract",
        "招标拆标",
        "lot.mutate",
        "POST",
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/tender/chapters/{chapter_id}/extract",
        ("tender", "extract-chapter"),
        workspace_event="tender.updated",
    ),
    _spec(
        "tender.addendum_apply",
        "应用补遗澄清",
        "lot.mutate",
        "POST",
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/tender/addenda/{addendum_id}/apply",
        ("tender", "addendum-apply"),
        workspace_event="tender.updated",
    ),
    _spec(
        "tender.attachments",
        "上传招标附件",
        "lot.mutate",
        "POST",
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/tender/sources",
        ("tender", "ingest"),
        workspace_event="tender.updated",
        transport="multipart_upload_only",
    ),
    _spec(
        "vendors.assign",
        "原厂备料指派",
        "lot.mutate",
        "POST",
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/vendors/assignments/bulk",
        ("vendors", "assign"),
        workspace_event="vendor.updated",
    ),
    _spec(
        "vendors.export_pack",
        "导出原厂备料包",
        "artifact.export",
        "POST",
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/vendors/{vendor_id}/checklist",
        ("vendors", "export-pack"),
        workspace_event="vendor.updated",
    ),
    _spec(
        "vendors.tracker",
        "下载备料台账",
        "artifact.export",
        "GET",
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/vendors/tracker.xlsx",
        ("vendors", "export-tracker"),
        transport="cli_only",
        read_only=False,
    ),
    _spec(
        "assets.audit_reuse",
        "资产复用审计",
        "asset.read",
        "POST",
        "/api/v1/projects/{project_id}/lots/{lot_id}/assets/audit-reuse",
        ("assets", "audit-reuse"),
        workspace_event="vendor.updated",
    ),
    _spec(
        "tender.items_list",
        "招标条款明细",
        "lot.read",
        "GET",
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/tender",
        ("tender", "list"),
        input_schema=TenderItemsListInput,
        description=(
            "读取招标拆解条款明细，可按重要度 level（star_disqualify/triangle_key/scoring/normal）、"
            "领域 domain（technical/commercial）、关键词 q 过滤并分页（limit 默认 30，上限 100）；"
            "返回条目编号、章节、重要度、产品组、材料类型、清洗后的标题与原文摘要。"
        ),
    ),
    _spec(
        "deviation.rows_list",
        "偏离表明细",
        "lot.read",
        "GET",
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/deviation/rows",
        ("deviation", "list"),
        input_schema=DeviationRowsListInput,
        description=(
            "读取偏离表明细行，可按 domain（technical/commercial/all）、关键词 q、状态 status 或 "
            "readiness_color（red_pending/black_ready/needs_vendor_confirm）过滤并分页（limit 默认 30，上限 100）；"
            "返回招标要求、我方应答、偏离结论、就绪度与是否缺原厂依据。"
        ),
    ),
    _spec(
        "deviation.template",
        "偏离表模板",
        "lot.read",
        "GET",
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/deviation/template",
        ("deviation", "template-show"),
    ),
    _spec(
        "deviation.frame",
        "偏离表框架",
        "lot.mutate",
        "POST",
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/deviation/frame",
        ("deviation", "frame"),
        workspace_event="deviation.updated",
    ),
    _spec(
        "deviation.generate",
        "偏离表生成",
        "lot.mutate",
        "POST",
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/deviation/draft",
        ("deviation", "draft"),
        workspace_event="deviation.updated",
    ),
    _spec(
        "deviation.patch_row",
        "偏离表行修改",
        "lot.mutate",
        "PATCH",
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/deviation/rows/{row_id}",
        ("deviation", "update"),
        workspace_event="human_lock.changed",
    ),
    _spec(
        "deviation.sync_vendors",
        "偏离表厂商同步",
        "lot.mutate",
        "POST",
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/deviation/sync-vendor",
        ("deviation", "sync-vendors"),
        workspace_event="deviation.updated",
    ),
    _spec(
        "deviation.export",
        "导出偏离表",
        "artifact.export",
        "POST",
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/deviation/exports",
        ("deviation", "export-xlsx"),
    ),
    _spec(
        "gaps.list",
        "缺口问题列表",
        "lot.read",
        "GET",
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/gaps",
        ("gaps", "list"),
    ),
    _spec(
        "gaps.apply",
        "缺口拍板应用",
        "lot.mutate",
        "POST",
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/gaps/apply",
        ("gaps", "apply"),
        workspace_event="gaps.updated",
        requires_human=True,
    ),
    _spec(
        "draft.blocks_read",
        "读取正文块",
        "lot.read",
        "GET",
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/editor/{kind}/{target_id}",
        (),
        input_schema=DraftBlocksReadInput,
        description=(
            "读取章节/合稿正文块。前置依赖：请先通过 document-modules 列表确认 module_id（kind=module）"
            "或合稿编号（kind=assembly），缺少 kind/target_id 时先查询列表再调用，不要盲目传空参数。"
        ),
    ),
    _spec(
        "draft.blocks_write",
        "保存正文块",
        "lot.mutate",
        "PUT",
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/editor/{kind}/{target_id}",
        (),
        workspace_event="draft.updated",
    ),
    _spec(
        "draft.rewrite_block",
        "段落改写",
        "lot.mutate",
        "POST",
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/editor/{kind}/{target_id}/rewrite-suggestions",
        ("draft", "rewrite"),
        workspace_event="draft.updated",
    ),
    _spec(
        "draft.rubric_check",
        "四项快审",
        "lot.mutate",
        "GET",
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/document/rubric",
        (),
        workspace_event="review.updated",
    ),
    _spec(
        "templates.infer_mapping",
        "模板映射草案",
        "lot.mutate",
        "POST",
        "/api/v1/projects/{project_id}/lots/{lot_id}/templates/mappings/plan",
        ("template", "plan"),
        workspace_event="template.updated",
    ),
    _spec(
        "templates.confirm_mappings",
        "人工确认模板映射",
        "lot.mutate",
        "POST",
        "/api/v1/projects/{project_id}/lots/{lot_id}/templates/mappings/confirm",
        ("template", "confirm"),
        workspace_event="template.updated",
        requires_human=True,
    ),
    _spec(
        "document.assemble_chapters",
        "分章无损合稿",
        "artifact.export",
        "POST",
        "/api/v1/projects/{project_id}/lots/{lot_id}/draft/assemble",
        ("draft", "assemble"),
        workspace_event="draft.updated",
    ),
    _spec(
        "document.export_docx",
        "导出整本标书",
        "artifact.export",
        "POST",
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/assemblies/{assembly_id}/exports",
        ("assembly", "export-docx"),
    ),
    _spec(
        "review.apply_objective_fixes",
        "应用客观瑕疵修复",
        "lot.mutate",
        "POST",
        "/api/v1/projects/{project_id}/lots/{lot_id}/review/fresh-check/{run_id}/apply-objective-fixes",
        (),
        workspace_event="review.updated",
        requires_human=True,
    ),
    _spec(
        "review.enqueue_check",
        "提交标书体检",
        "lot.mutate",
        "POST",
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/check/runs",
        (),
        workspace_event="review.updated",
    ),
    _spec(
        "review.check_status",
        "标书体检状态",
        "lot.read",
        "GET",
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/check/runs",
        (),
    ),
    _spec(
        "review.findings",
        "标书体检问题",
        "lot.read",
        "GET",
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/check/runs/{report_id}",
        (),
        input_schema=ReviewFindingsInput,
        description=(
            "读取标书体检问题与发现（需提供 report_id）。前置依赖：请先调用 review.check_status "
            "查询已有体检报告并确认存在 report_id；无体检报告时不要调用本动作。"
        ),
    ),
    _spec(
        "review.page_thumb",
        "体检页面缩略图",
        "artifact.read",
        "GET",
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/check/pages/{page}/thumb",
        (),
    ),
    _spec(
        "review.harvest",
        "结项收割回资产池",
        "asset.write",
        "POST",
        "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/harvest",
        (),
        workspace_event="review.updated",
    ),
    _spec(
        "review.structured_diff",
        "结构化文档 Diff",
        "lot.read",
        "POST",
        "/api/v1/projects/{project_id}/lots/{lot_id}/review/structured-diff",
        ("review", "diff"),
        workspace_event="review.updated",
        transport="cli_only",
        read_only=True,
    ),
    _spec(
        "style.rules",
        "写作风格规则",
        "style.read",
        "GET",
        "/api/v1/style/rules",
        (),
        transport="cli_only",
    ),
    _spec(
        "style.extract_drafts",
        "风格草案提取",
        "style.write",
        "POST",
        "/api/v1/style/extract-drafts",
        (),
        workspace_event="style.updated",
        transport="cli_only",
    ),
    _spec(
        "style.confirm_drafts",
        "人工确认风格草案",
        "style.write",
        "POST",
        "/api/v1/style/confirm-drafts",
        (),
        workspace_event="style.updated",
        requires_human=True,
        transport="cli_only",
    ),
]


SENSITIVE_FIELDS_BY_ID: dict[str, tuple[str, ...]] = {
    "vendors.assign": ("vendor_name", "contact", "email", "phone", "items"),
    "vendors.export_pack": ("materials", "items", "files", "deducted_assets", "rows", "content"),
    "vendors.tracker": ("materials", "items", "files", "rows", "content"),
    "assets.audit_reuse": ("items", "findings", "matched", "reuse"),
    "draft.blocks_read": ("blocks", "text", "content"),
    "draft.audit_rubric": ("rubric", "rules", "findings", "text", "evidence"),
    "review.findings": ("findings", "evidence", "technical_detail", "source_quote"),
    "review.page_thumb": ("image", "bytes", "content", "data"),
    "deviation.export": ("rows", "items", "content", "source_quote"),
    "document.export_docx": ("content", "bytes", "blocks"),
    "style.rules": ("rules", "rules_text", "examples", "sanitized_example"),
    "style.learn": ("from_bids", "inputs", "text", "content"),
    "style.extract_drafts": ("drafts", "rules", "examples", "inputs", "content"),
    "style.confirm_drafts": ("drafts", "rules", "examples", "content"),
    "review.fresh_check": ("findings", "evidence", "text", "quotes", "prompt"),
    "review.structured_diff": ("old_text", "new_text", "diff", "changes", "rows", "blocks"),
}


def register_workbench_actions(registry: ActionRegistry) -> None:
    sensitive_ids = {
        "vendors.assign", "vendors.export_pack", "vendors.tracker", "assets.audit_reuse",
        "draft.blocks_read", "draft.audit_rubric", "review.findings", "review.page_thumb",
        "deviation.export", "document.export_docx", "style.rules",
        "review.fresh_check", "review.structured_diff",
    }
    for raw_spec in WORKBENCH_ACTION_SPECS:
        updates: dict[str, object] = {}
        if raw_spec.action_id in sensitive_ids:
            updates.update(privacy_class="sensitive_no_persist", persist_in_chat_history=False)
        if raw_spec.action_id in SENSITIVE_FIELDS_BY_ID:
            updates["sensitive_fields"] = SENSITIVE_FIELDS_BY_ID[raw_spec.action_id]
        spec = replace(raw_spec, **updates) if updates else raw_spec
        try:
            registry.get(spec.action_id)
        except KeyError:
            registry.register(spec)


def _phase1_spec(action_id: str, title: str, cli_path: tuple[str, ...], *, read_only: bool,
                 capability: str, requires_confirmation: bool = False,
                 sensitive_fields: tuple[str, ...] = (), description: str | None = None) -> ActionSpec:
    return _spec(action_id, title, capability, None, None, cli_path, description=description,
                 requires_human=requires_confirmation, read_only=read_only, cli_only=True,
                 sensitive_fields=sensitive_fields, catalog="phase1", supported_engines=("agent", "api"))


PHASE1_ACTION_SPECS: list[ActionSpec] = [
    _phase1_spec("tender.intake", "招标资料目录识别", ("tender", "intake"), read_only=True,
                 capability="tender.read", sensitive_fields=("sources", "files", "dir")),
    _phase1_spec("tender.view", "招标条款视图", ("tender", "view"), read_only=True,
                 capability="tender.read", sensitive_fields=("source_quote", "items")),
    _phase1_spec("tender.patch", "招标条款人工纠正", ("tender", "patch"), read_only=False,
                 capability="tender.mutate", requires_confirmation=True,
                 sensitive_fields=("source_quote", "value", "reason")),
    _phase1_spec("tender.compare_external", "外部查证事实对照", ("tender", "compare-external"), read_only=False,
                 capability="tender.mutate", sensitive_fields=("facts", "quote", "url"),
                 description="一期离线外部事实对照（仅本地 CLI，不联网；--dry-run 零落账）"),
    _phase1_spec("vendors.reconcile", "三方对照只查不改", ("vendors", "reconcile"), read_only=True,
                 capability="vendor.read", sensitive_fields=("materials", "items", "mismatches", "rows")),
    _phase1_spec("vendors.audit_batch", "来料批次审计", ("vendors", "audit-batch"), read_only=True,
                 capability="vendor.read", sensitive_fields=("items", "files", "materials")),
    _phase1_spec("vendors.fill_letters", "批量生成原厂函件", ("vendors", "fill-letters"), read_only=False,
                 capability="vendor.mutate", requires_confirmation=True,
                 sensitive_fields=("projects", "contact", "phone", "email", "address", "bank_account")),
    _phase1_spec("deviation.confirm", "偏离表四项人工确认", ("deviation", "confirm"), read_only=False,
                 capability="deviation.mutate", requires_confirmation=True, sensitive_fields=("confirmed_by",)),
    _phase1_spec("draft.p2p", "点对点应答导出", ("draft", "p2p"), read_only=False,
                 capability="draft.export", sensitive_fields=("responses", "source_docx", "content")),
    _phase1_spec("draft.pdf_book", "PDF 证明合册", ("draft", "pdf-book"), read_only=False,
                 capability="draft.export", sensitive_fields=("inputs", "files", "pages")),
    _phase1_spec("draft.tech_proof", "技术指标红框举证", ("draft", "tech-proof"), read_only=False,
                 capability="draft.export", sensitive_fields=("serials", "evidence", "screenshots", "specs")),
    _phase1_spec("review.scoped_audit", "定向只读复审", ("review", "scoped-audit"), read_only=True,
                 capability="review.read", sensitive_fields=("findings", "evidence", "contracts", "items")),
]


def register_phase1_actions(registry: ActionRegistry) -> None:
    for spec in PHASE1_ACTION_SPECS:
        try:
            registry.get(spec.action_id)
        except KeyError:
            registry.register(spec)
