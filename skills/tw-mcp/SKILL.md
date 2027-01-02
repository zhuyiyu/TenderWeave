---
name: tw-mcp
description: "可选 MCP 调用说明：通过 stdio 或受控 Streamable HTTP 接入织标工作台 · TenderWeave，了解实际发现的工具集合、参数形态、资源模板与权限边界。"
---
# 织标工作台 · TenderWeave 可选 MCP 接入

## 前提

- MCP 是可选入口。未启用远程 MCP 时不得假设存在 MCP HTTP 端口，CLI 与 HTTP API 仍可正常使用。
- 本地 stdio 由宿主启动 `tw mcp`；远程 Streamable HTTP 仅在服务端开启 MCP（`TW_ENABLE_MCP=true`，对应 `ApiConfig.mcp_enabled=True`）时挂载于 `/mcp`，必须置于受管 Bearer 与网络边界之后，不得暴露匿名公网入口。

## 实际工具与资源发现（非只读三工具）

- `tw mcp` stdio 入口使用统一服务端构建逻辑，`serverInfo.name` 为 `tenderweave`。实测 `list_tools` 返回 **41 个工具**，并非只有 3 个只读工具：
  - **18 个只读查询工具**：3 个固定查询工具（`search_sources`、`workbench_get`、`workbench_task_get`）加 15 个 `read_only=True` 的投影动作工具；
  - **23 个写/执行类工具**（`ActionSpec.read_only=False`）：例如 `draft_blocks_write`、`deviation_patch_row`、`tender_extract` 会写入业务数据、触发任务、导出或调用模型，调用前必须确认用户意图与参数，不能当作只读探测。
- 工具集合由 3 个固定工具与 `ActionRegistry` 动态投影共同决定，须现场调用 `list_tools` 发现，不得按“固定三工具”硬编码；本 Skill 只讲接入与边界，不承载业务方法。当前完整 41 个工具名（每行一组，空格分隔）：

<!-- mcp-tools:start -->
```text
assets_audit_reuse deviation_export deviation_frame deviation_generate deviation_patch_row deviation_rows_list
deviation_sync_vendors deviation_template document_assemble_chapters document_export_docx draft_assemble draft_blocks_read
draft_blocks_write draft_export_chapter draft_replace_chapter draft_rewrite_block draft_rubric_check gaps_list
review_check_status review_enqueue_check review_findings review_fresh_check review_harvest review_page_thumb
search_sources style_bind style_list style_show template_plan templates_infer_mapping
tender_addendum_apply tender_extract tender_items_list vendors_assign vendors_export_pack verify_deviation
verify_draft verify_tender verify_vendors workbench_get workbench_task_get
```
<!-- mcp-tools:end -->

- **资源模板（不是工具）**：`list_resource_templates` 返回 1 个模板 `pack_resource`，URI 为 `tw://packs/{pack_id}/{version}`，用于读取白名单 Pack 目录的固定版本投影；它不出现在 `list_tools` 结果中。

## 参数与作用域边界

- 3 个固定查询工具直接接收显式参数：`search_sources` 必填 `project_id`、`lot_id`、`query`（可选 `limit`，服务端限制为 1～20）；`workbench_get` 必填 `project_id`、`lot_id`；`workbench_task_get` 必填 `project_id`、`lot_id`、`task_id`。
- 38 个投影工具的函数签名统一为可选顶层 `project_id`、`lot_id` 与可选对象 `payload`：路径参数和业务字段放入 `payload`（顶层 `project_id`/`lot_id` 会自动补入同名参数），必填项以该工具的 `inputSchema` 及服务端模型校验为准。
- 参数中不得传宿主机绝对路径绕过登记边界（Schema 不含 `host_path`/`absolute_path`），也不得越出已授权项目/标包范围。唯一含文件上传参数的投影工具 `draft_replace_chapter` 在 `payload` 中通过 `file_base64`（Base64 文件内容）与 `filename` 接收文件，`filename` 必须以 `.docx` 结尾（拒绝 `.docm` 含宏文件），另需在 `payload` 提供 `module_id`。
- `pack_resource` 资源只接收 URI 模板参数 `pack_id` 与 `version`（不要求 `project_id`/`lot_id`）。请求体里自行夹带的身份、审批人或 `can_approve` 字段不构成授权。

## 零 API 引擎与本地 `work` 任务包边界

- CLI 默认全局选项 `--engine agent`（零 API 宿主驱动，位于子命令之前）：硬阻断模型/视觉/嵌入/重排/远程解析出站（预置 `TW_MODEL_*` 也不偷跑），宿主执行以独立任务收据记账，不新增 `llm_invocation_logs`。显式 `--engine api` 才走原模型 API 路径。未接入的旧语义命令在 `agent` 下返回 `AGENT_COMMAND_UNSUPPORTED`（退出码 `2`），绝不自动切付费 API。
- `work.prepare` / `work.status` / `work.apply` / `work.finish` 在 `ActionRegistry` 中标记 `supported_engines`（含 `agent`）且 `transport="cli_only"`，**不投影为 MCP 工具**，上文 41 个工具的 `list_tools` 集合保持不变。默认 `agent` 引擎启动的 `tw mcp` 同样受零模型出站约束保护。
- MCP 未投影 `work` 动作时，仅当宿主已有合法本地访问权限时，才改用本地 CLI `--root` 跑同一任务包循环：`work prepare`（领取小包）→ 宿主生成 `tw.result/1` → `--dry-run work apply` 预验 → `work apply` 带稳定 `--idempotency-key` 提交 → `work prepare --run` 续取下一片 → `work finish` 全集发布 → `work status --run` 或 `tender view` 回读；交接走受控本地 JSON 文件或 stdin/stdout，不把正文塞进命令行，也不依赖 MCP 服务身份。若权限不足（`UNAUTHENTICATED`/`SCOPE_DENIED`）或 ACL 未授权，须停下请用户授权或转人类会话，不得借本地 CLI 绕过。
- 幂等、续做与拒发规则与 `tw-cli` 一致：同键同文重放 `idempotent_replay=true` 不增版本，同键异文/跨标包/旧 `epoch` 或错 `input_digest`/快照漂移/缺片均拒绝（退出码 `2`）且不发布；`--dry-run` 严格零写。MCP 服务身份 `actor_type="service"`、`can_approve=false`，不承担人工审批、确认或放行；招标范围确认等人类专属动作交 CLI/HTTP 人类会话。

## 权限、审批与网络门禁

- **工具可见不等于可执行，更不等于可审批**：每次工具调用都要求非空认证主体 `operator`（缺失返回 `UNAUTHENTICATED`），随后强制以 `actor_type="service"`、`approver=None` 执行，并在返回数据中把 `can_approve` 递归强制为 `False`——包括本地启动的 stdio 会话。
- **逐工具能力鉴权**：每次执行都会按 Action 的能力（如 `lot.read`、`lot.mutate`、`artifact.export`、`asset.write`，以及资源的 `pack.read`）调用服务端 `AccessControl.authorize` 或 `authorize_global`。开启 ACL 强制（`TW_ACL_ENFORCE=true`，对应 `acl_enforce=True`）时，主体必须在服务端被授予对应范围与能力，否则拒绝并返回 `SCOPE_DENIED`；未开启 ACL 强制的本地模式下，下述人工门禁与业务服务自身校验仍然生效。
- **人工确认与自然人专属操作不开放给 MCP 服务身份**：`requires_human_confirmation=True` 的动作、非 `http_json` 传输动作，以及命中 `is_human_only_agent_path` 的自然人专属路径（如 `/confirm`、`/unlock`、`/gaps/apply`、`/apply-objective-fixes` 等）在投影时即被排除；分发层还会再次拒绝自然人专属路径。人工审批、门禁覆盖、最终拍板或规定须人类会话执行的操作，必须改用 HTTP 人类会话 API，或 CLI 人类登录会话（`tw auth login-session`）下的对应命令，长任务通过任务查询接口跟踪状态。
- **Streamable HTTP `/mcp` 鉴权**：未开启 `mcp_enabled` 时不挂载。开启后 `/mcp` 及子路径经过 API 同一 Bearer 中间件：缺失、无效或过期的 Bearer 返回 HTTP 401；`actor_type="agent"` 的 Run-Scoped Agent 令牌访问 `/mcp` 被拒绝（HTTP 403 / `SCOPE_DENIED`）。通过 HTTP 层认证后，工具内部仍按上述 `actor_type="service"`、`approver=None` 规则逐调用鉴权。
- **本地 stdio 运行边界**：`tw mcp` 的 stdout 只输出 MCP 协议帧，日志走 stderr；工作区根目录由全局 `--root` 或 `TW_WORKSPACE_ROOT` 决定（默认 `projects`），停止进程即关闭入口。

## 错误契约

- 工具业务与权限错误以 `ToolError` 返回，服务端开启 `mask_error_details=True`，公开消息体为稳定 JSON 错误信封（含 `code`、`message`、`request_id`、`retryable` 等字段）。
- 参数或 Schema 校验失败映射 `INVALID_INPUT`；未知工具或不存在的资源映射 `NOT_FOUND`；缺少真实认证主体映射 `UNAUTHENTICATED`；能力、范围或自然人专属门禁拒绝映射 `SCOPE_DENIED`；未在公开错误码表中的内部异常统一收敛为 `INTERNAL_ERROR`。资源读取失败通过资源错误通道返回同类 JSON 文本。不要把错误文本或重试提示当作授权依据。
