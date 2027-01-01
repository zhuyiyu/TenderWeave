"""Thin ActionRegistry seam for V1.6 sidecar / Pi SDK manifest projection."""

from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Callable
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

PrivacyClass = Literal["public_meta", "business_standard", "sensitive_no_persist"]
ActionTransport = Literal["http_json", "multipart_upload_only", "sse_stream_only", "cli_only"]
ActionCatalog = Literal["v1.6", "phase1"]


def _redact_sensitive_fields(value: Any, fields: tuple[str, ...]) -> Any:
    if isinstance(value, dict):
        return {
            key: ("[redacted]" if str(key) in fields else _redact_sensitive_fields(item, fields))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_sensitive_fields(item, fields) for item in value]
    return value


class ScreenContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    active_view: Literal["deviation", "tender", "vendor", "document", "audit", "settings"] | None = None
    active_lot: str | None = Field(default=None, max_length=128)
    active_filters: dict[str, str | bool | int] = Field(default_factory=dict)
    focused_id: str | None = Field(default=None, max_length=128)
    selected_ids: list[str] = Field(default_factory=list, max_length=50)


@dataclass(frozen=True)
class ActionSpec:
    action_id: str
    title_zh: str
    description_zh: str
    input_schema: type[BaseModel]
    output_schema: type[BaseModel]
    capability: str
    http_method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] | None
    http_path: str | None
    cli_path: tuple[str, ...]
    transport: ActionTransport = "http_json"
    persist_in_chat_history: bool = True
    privacy_class: PrivacyClass = "business_standard"
    audit_event_type: str | None = None
    workspace_event_type: str | None = None
    idempotent: bool = False
    requires_confirmation: bool = False
    handler: Callable[..., Any] | None = None
    read_only: bool = False
    cli_only: bool = False
    sensitive_fields: tuple[str, ...] = ()
    catalog: ActionCatalog = "v1.6"
    supported_engines: tuple[str, ...] = ("api",)

    def __post_init__(self) -> None:
        if self.cli_only and self.transport != "cli_only":
            object.__setattr__(self, "transport", "cli_only")
        elif self.transport == "cli_only" and not self.cli_only:
            object.__setattr__(self, "cli_only", True)
        if not isinstance(self.sensitive_fields, tuple):
            object.__setattr__(self, "sensitive_fields", tuple(self.sensitive_fields or ()))

    @property
    def requires_human_confirmation(self) -> bool:
        return self.requires_confirmation


class ActionRegistry:
    def __init__(self) -> None:
        self._specs: dict[str, ActionSpec] = {}

    def register(self, spec: ActionSpec) -> ActionSpec:
        if spec.action_id in self._specs:
            raise ValueError(f"duplicate action_id: {spec.action_id}")
        if spec.privacy_class == "sensitive_no_persist" and spec.persist_in_chat_history:
            raise ValueError("sensitive_no_persist actions must set persist_in_chat_history=False")
        self._specs[spec.action_id] = spec
        return spec

    def get(self, action_id: str) -> ActionSpec:
        if action_id not in self._specs:
            raise KeyError(action_id)
        return self._specs[action_id]

    def list_specs(self, *, catalog: str | None = None) -> list[ActionSpec]:
        specs = [self._specs[key] for key in sorted(self._specs)]
        if catalog is not None:
            return [spec for spec in specs if spec.catalog == catalog]
        return specs

    def strip_non_persisted_payload(self, action_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        spec = self.get(action_id)
        if not spec.persist_in_chat_history:
            return {
                "action_id": spec.action_id,
                "redacted": True,
                "privacy_class": spec.privacy_class,
                "summary_keys": sorted(str(key) for key in (payload or {})),
                "sensitive_fields": list(spec.sensitive_fields),
            }
        if not spec.sensitive_fields:
            return dict(payload)
        redacted = _redact_sensitive_fields(dict(payload), spec.sensitive_fields)
        return redacted if isinstance(redacted, dict) else dict(payload)

    def export_pi_tool_manifest(self, *, include_cli_only: bool = False) -> list[dict[str, Any]]:
        manifest: list[dict[str, Any]] = []
        for spec in self.list_specs():
            if not include_cli_only and spec.transport == "cli_only":
                continue
            manifest.append(
                {
                    "name": spec.action_id.replace(".", "_"),
                    "description": spec.description_zh or spec.title_zh,
                    "parameters": spec.input_schema.model_json_schema(),
                    "x_gaw": {
                        "action_id": spec.action_id,
                        "capability": spec.capability,
                        "persist_in_chat_history": spec.persist_in_chat_history,
                        "privacy_class": spec.privacy_class,
                        "title_zh": spec.title_zh,
                        "cli_path": list(spec.cli_path),
                        "http_method": spec.http_method,
                        "http_path": spec.http_path,
                        "requires_human_confirmation": spec.requires_human_confirmation,
                        "requires_confirmation": spec.requires_confirmation,
                        "read_only": spec.read_only,
                        "cli_only": spec.cli_only,
                        "sensitive_fields": list(spec.sensitive_fields),
                        "transport": spec.transport,
                        "catalog": spec.catalog,
                        "supported_engines": list(spec.supported_engines),
                    },
                }
            )
        return manifest

    def project_cli_metadata(self) -> list[dict[str, Any]]:
        return [
            {
                "action_id": spec.action_id,
                "title_zh": spec.title_zh,
                "description_zh": spec.description_zh,
                "cli_path": list(spec.cli_path),
                "privacy_class": spec.privacy_class,
                "persist_in_chat_history": spec.persist_in_chat_history,
                "requires_human_confirmation": spec.requires_human_confirmation,
                "requires_confirmation": spec.requires_confirmation,
                "read_only": spec.read_only,
                "cli_only": spec.cli_only,
                "sensitive_fields": list(spec.sensitive_fields),
                "transport": spec.transport,
                "catalog": spec.catalog,
                "supported_engines": list(spec.supported_engines),
            }
            for spec in self.list_specs()
        ]

    def project_openapi_extensions(self) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        for spec in self.list_specs():
            if not spec.http_method or not spec.http_path:
                continue
            result.setdefault(f"{spec.http_method.lower()} {spec.http_path}", {})[spec.action_id] = {
                "capability": spec.capability,
                "privacy_class": spec.privacy_class,
                "persist_in_chat_history": spec.persist_in_chat_history,
                "requires_human_confirmation": spec.requires_human_confirmation,
                "requires_confirmation": spec.requires_confirmation,
                "read_only": spec.read_only,
                "cli_only": spec.cli_only,
                "sensitive_fields": list(spec.sensitive_fields),
                "cli_path": list(spec.cli_path),
            }
        return result

    def register_mcp_tools(
        self,
        mcp: Any,
        core: Any,
        access: Any,
        *,
        actor_resolver: Callable[[], Any] | None = None,
    ) -> list[str]:
        """Project controlled HTTP JSON actions as MCP tools."""
        from interfaces.mcp.action_dispatch import register_action_tools

        return register_action_tools(self, mcp, core, access, actor_resolver=actor_resolver)


class _EmptyInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _AnyOutput(BaseModel):
    model_config = ConfigDict(extra="allow")


class DraftAssembleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    module_ids: list[str] | None = None
    filename: str | None = Field(
        default=None, max_length=120, pattern=r"^[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._-]{0,114}\.docx$"
    )
    include_toc: bool = True
    visual_qa: bool = False
    overwrite: bool = False

    @field_validator("filename")
    @classmethod
    def _no_traversal(cls, value: str | None) -> str | None:
        if value is not None and (".." in value or "/" in value or "\\" in value):
            raise ValueError("filename 不允许路径穿越")
        return value


class TemplateRegisterInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["tender_statutory", "company_layout"]
    name: str = Field(min_length=1, max_length=200)
    is_workspace_shared: bool = False


class StyleLearnInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    layer: Literal["personal_base", "industry_pack"] = "personal_base"
    industry_tag: str = ""
    profile_id: str | None = None
    dry_run: bool = False


def _spec(
    action_id: str,
    title: str,
    capability: str,
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] | None,
    path: str | None,
    cli_path: tuple[str, ...] = (),
    *,
    description: str | None = None,
    privacy: PrivacyClass = "business_standard",
    persist: bool = True,
    transport: ActionTransport = "http_json",
    audit: str | None = None,
    workspace_event: str | None = None,
    input_schema: type[BaseModel] | None = None,
    requires_human: bool = False,
    read_only: bool | None = None,
    cli_only: bool = False,
    sensitive_fields: tuple[str, ...] = (),
    catalog: ActionCatalog = "v1.6",
    supported_engines: tuple[str, ...] = ("api",),
) -> ActionSpec:
    return ActionSpec(
        action_id=action_id,
        title_zh=title,
        description_zh=description or title,
        input_schema=input_schema or _EmptyInput,
        output_schema=_AnyOutput,
        capability=capability,
        http_method=method,
        http_path=path,
        cli_path=tuple(cli_path),
        transport=transport,
        persist_in_chat_history=persist,
        privacy_class=privacy,
        audit_event_type=audit,
        workspace_event_type=workspace_event,
        idempotent=method in {"GET", "DELETE"},
        requires_confirmation=requires_human,
        read_only=(method == "GET") if read_only is None else bool(read_only),
        cli_only=cli_only,
        sensitive_fields=tuple(sensitive_fields),
        catalog=catalog,
        supported_engines=tuple(supported_engines),
    )


def default_registry() -> ActionRegistry:
    registry = ActionRegistry()
    specs = [
        _spec(
            "verify.tender",
            "招标拆标确定性裁判",
            "lot.read",
            "GET",
            "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/tender/verify",
            ("tender", "verify"),
        ),
        _spec(
            "verify.deviation",
            "偏离表确定性裁判",
            "lot.read",
            "GET",
            "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/deviation/verify",
            ("deviation", "verify"),
        ),
        _spec(
            "verify.vendors",
            "原厂备料确定性裁判",
            "lot.read",
            "GET",
            "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/vendors/verify",
            ("vendors", "verify"),
        ),
        _spec(
            "verify.draft",
            "正文章节确定性裁判",
            "lot.read",
            "GET",
            "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/draft/verify",
            ("draft", "verify"),
        ),
        _spec(
            "draft.audit_rubric",
            "评分细则清单快审",
            "lot.mutate",
            "POST",
            "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/draft/audit-rubric",
            ("draft", "audit-rubric"),
            workspace_event="review.updated",
            privacy="sensitive_no_persist",
            persist=False,
            transport="cli_only",
            sensitive_fields=("rubric", "rules", "findings", "text", "evidence"),
        ),
        _spec(
            "template.register",
            "登记双模板包",
            "lot.mutate",
            "POST",
            "/api/v1/projects/{project_id}/lots/{lot_id}/templates/packs",
            ("template", "register"),
            workspace_event="template.updated",
            input_schema=TemplateRegisterInput,
            transport="multipart_upload_only",
        ),
        _spec(
            "template.plan",
            "生成模板映射草案",
            "lot.mutate",
            "POST",
            "/api/v1/projects/{project_id}/lots/{lot_id}/templates/mappings/plan",
            ("template", "plan"),
        ),
        _spec(
            "template.confirm",
            "人工确认模板映射",
            "lot.mutate",
            "POST",
            "/api/v1/projects/{project_id}/lots/{lot_id}/templates/mappings/confirm",
            ("template", "confirm"),
            workspace_event="template.updated",
            requires_human=True,
        ),
        _spec(
            "draft.export_chapter",
            "分章导出 Word",
            "artifact.export",
            "POST",
            "/api/v1/projects/{project_id}/lots/{lot_id}/draft/chapters/{module_id}/export",
            ("draft", "export-chapter"),
            workspace_event="draft.updated",
        ),
        _spec(
            "draft.replace_chapter",
            "手改替换分章 Word",
            "lot.mutate",
            "POST",
            "/api/v1/projects/{project_id}/lots/{lot_id}/draft/chapters/{module_id}/replace",
            ("draft", "replace-chapter"),
            workspace_event="human_lock.changed",
        ),
        _spec(
            "draft.assemble",
            "无损组装总标书",
            "artifact.export",
            "POST",
            "/api/v1/projects/{project_id}/lots/{lot_id}/draft/assemble",
            ("draft", "assemble"),
            workspace_event="draft.updated",
            input_schema=DraftAssembleInput,
        ),
        _spec(
            "review.fresh_check",
            "清上下文独立复检",
            "lot.mutate",
            "POST",
            "/api/v1/projects/{project_id}/lots/{lot_id}/review/fresh-check",
            ("review", "fresh-check"),
            workspace_event="review.updated",
            privacy="sensitive_no_persist",
            persist=False,
            sensitive_fields=("findings", "evidence", "text", "quotes", "prompt"),
        ),
        _spec(
            "style.learn",
            "风格学习入库",
            "style.write",
            "POST",
            "/api/v1/style/learn",
            ("style", "learn"),
            input_schema=StyleLearnInput,
            requires_human=True,
            transport="multipart_upload_only",
        ),
        _spec("style.list", "风格档案列表", "style.read", "GET", "/api/v1/style/profiles", ("style", "list")),
        _spec(
            "style.show", "风格档案详情", "style.read", "GET", "/api/v1/style/profiles/{profile_id}", ("style", "show")
        ),
        _spec(
            "style.confirm",
            "人工确认风格规则",
            "style.write",
            "POST",
            "/api/v1/style/profiles/{profile_id}/confirm",
            ("style", "confirm"),
            workspace_event="style.updated",
            requires_human=True,
        ),
        _spec(
            "style.bind",
            "绑定标包风格包",
            "lot.mutate",
            "POST",
            "/api/v1/projects/{project_id}/lots/{lot_id}/style/bind",
            ("style", "bind"),
            workspace_event="style.updated",
        ),
        _spec(
            "workspace.events.stream",
            "产物变更事件流",
            "lot.read",
            "GET",
            "/api/v1/projects/{project_id}/lots/{lot_id}/events",
            (),
            transport="sse_stream_only",
        ),
        _spec(
            "tender.ocr_raw_read",
            "扫描 OCR 原文读取",
            "lot.read",
            "GET",
            "/api/v1/projects/{project_id}/lots/{lot_id}/workbench/tender/ocr-raw",
            (),
            privacy="sensitive_no_persist",
            persist=False,
            transport="cli_only",
            sensitive_fields=("ocr_text", "text", "raw_text", "content", "pages", "blocks"),
        ),
        _spec(
            "assets.commercial_price_read",
            "原厂底价报价读取",
            "asset.read",
            "GET",
            "/api/v1/assets/commercial-price",
            (),
            privacy="sensitive_no_persist",
            persist=False,
            transport="cli_only",
            sensitive_fields=("price", "unit_price", "quote", "cost", "prices", "commercial_price", "items"),
        ),
        _spec(
            "project.bidder_pii_read",
            "投标人敏感信息读取",
            "project.read",
            "GET",
            "/api/v1/projects/{project_id}/bidder-pii",
            (),
            privacy="sensitive_no_persist",
            persist=False,
            transport="cli_only",
            sensitive_fields=(
                "bidder_name",
                "legal_representative",
                "contact",
                "phone",
                "email",
                "id_number",
                "bank_account",
                "pii",
                "bidders",
            ),
        ),
        _spec("work.prepare", "领取/预演 Agent 任务包", "lot.mutate", None, None,
              ("work", "prepare"), transport="cli_only", cli_only=True, read_only=False,
              privacy="sensitive_no_persist", persist=False, supported_engines=("agent", "api"),
              sensitive_fields=("text", "sources", "packet")),
        _spec("work.status", "查询 Agent 任务包进度与回读", "lot.read", None, None,
              ("work", "status"), transport="cli_only", cli_only=True, read_only=True,
              supported_engines=("agent", "api")),
        _spec("work.apply", "预验/提交宿主候选分片", "lot.mutate", None, None,
              ("work", "apply"), transport="cli_only", cli_only=True, read_only=False,
              privacy="sensitive_no_persist", persist=False, supported_engines=("agent", "api"),
              sensitive_fields=("items", "chapter")),
        _spec("work.finish", "核全集并发布领域结果", "lot.mutate", None, None,
              ("work", "finish"), transport="cli_only", cli_only=True, read_only=False,
              supported_engines=("agent", "api")),
        _spec("review.blind", "独立只读盲审任务包", "review.read", None, None,
              ("review", "blind"), transport="cli_only", cli_only=True, read_only=True,
              supported_engines=("agent", "api"), sensitive_fields=("findings", "sources", "tender_basis", "quotes")),
        _spec("review.recheck", "修订稿复审六态处置", "review.read", None, None,
              ("review", "recheck"), transport="cli_only", cli_only=True, read_only=True,
              supported_engines=("agent", "api"), sensitive_fields=("findings", "dispositions", "prev_findings", "quotes")),
    ]
    for spec in specs:
        registry.register(spec)
    from core.actions.workbench_actions import register_workbench_actions

    register_workbench_actions(registry)
    return registry


_DEFAULT: ActionRegistry | None = None
_PHASE1: ActionRegistry | None = None

# CLI commands that are strictly read-only and therefore execute normally under --dry-run.
READ_ONLY_CLI_PATHS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("actions", "manifest"),
        ("assets", "list"),
        ("auth", "status"),
        ("copilot", "history"),
        ("draft", "show"),
        ("lot", "list"),
        ("outline", "show"),
        ("pack", "describe"),
        ("pack", "list"),
        ("project", "dashboard"),
        ("project", "list"),
        ("project", "show"),
        ("prompts", "list"),
        ("prompts", "show"),
        ("rag", "search"),
        ("rag", "status"),
        ("review", "report"),
        ("settings", "cache-stats"),
        ("settings", "models"),
        ("settings", "show"),
        ("source", "search"),
        ("style", "check-clean"),
        ("task", "status"),
        ("tender", "warnings"),
        ("vendors", "list"),
        ("vendors", "verify-report"),
        ("workbench", "dashboard"),
        ("workbench", "get"),
        ("workbench", "task"),
    }
)


def global_registry() -> ActionRegistry:
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = default_registry()
    return _DEFAULT


def phase1_registry() -> ActionRegistry:
    """Phase-1 A-E offline/local action catalog, kept separate from the frozen v1.6 58."""
    global _PHASE1
    if _PHASE1 is None:
        registry = ActionRegistry()
        from core.actions.workbench_actions import register_phase1_actions

        register_phase1_actions(registry)
        _PHASE1 = registry
    return _PHASE1


# Deterministic local commands that never invoke remote inference in agent mode
# (context_assembly forces lexical-only retrieval when active_engine() == "agent").
AGENT_LOCAL_CLI_PATHS: frozenset[tuple[str, ...]] = frozenset({
    ("actions", "manifest"),
    ("lot", "create"), ("lot", "list"),
    ("pack", "describe"), ("pack", "list"),
    ("project", "create"), ("project", "dashboard"), ("project", "list"), ("project", "show"),
    ("rag", "reindex"), ("rag", "search"), ("rag", "status"),
    ("settings", "cache-stats"), ("settings", "models"), ("settings", "show"),
    ("source", "register"), ("source", "search"),
    ("tender", "intake"), ("tender", "list"), ("tender", "verify"), ("tender", "view"),
    ("tender", "confirm-scope"), ("tender", "timeline"), ("tender", "warnings"),
    ("tender", "addendum-show"), ("tender", "addendum-apply"),
    ("tender", "patch"), ("tender", "compare-external"),
    ("deviation", "template-show"), ("deviation", "export-xlsx"), ("deviation", "frame"), ("deviation", "list"),
    ("deviation", "confirm"), ("deviation", "update"),
    ("deviation", "sync-vendors"), ("deviation", "import-edited"), ("deviation", "verify"), ("draft", "p2p"),
    ("draft", "show"), ("draft", "verify"), ("draft", "export-chapter"), ("draft", "import-edited"), ("draft", "replace-chapter"), ("draft", "pdf-book"), ("draft", "tech-proof"), ("draft", "apply"),
    ("outline", "show"), ("outline", "patch"), ("outline", "lock"), ("outline", "adopt"),
    ("gaps", "list"), ("gaps", "answer"), ("gaps", "apply"), ("gaps", "export"), ("gaps", "sync"),
    ("template", "register"), ("template", "plan"), ("template", "confirm"),
    ("review", "scoped-audit"), ("review", "diff"), ("review", "blind"), ("review", "recheck"),
    ("vendors", "audit-batch"), ("vendors", "list"), ("vendors", "reconcile"), ("vendors", "verify-report"),
    ("vendors", "create"), ("vendors", "assign"), ("vendors", "register-return"), ("vendors", "export-pack"),
    ("vendors", "export-tracker"), ("vendors", "verify"), ("vendors", "fill-letters"),
    ("workbench", "dashboard"), ("workbench", "get"), ("workbench", "task"),
})


def supports_agent_engine(cli_path: tuple[str, ...]) -> bool:
    """Return whether a CLI command path is integrated for the zero-API agent engine."""
    path = tuple(cli_path)
    if not path:
        return False
    if path[0] in {"work", "auth", "mcp", "serve"} or path in AGENT_LOCAL_CLI_PATHS:
        return True
    spec = resolve_cli_action(path)
    return spec is not None and "agent" in spec.supported_engines


def resolve_cli_action(cli_path: tuple[str, ...]) -> ActionSpec | None:
    path = tuple(cli_path)
    for registry in (global_registry(), phase1_registry()):
        for spec in registry.list_specs():
            if spec.cli_path == path:
                return spec
    return None
