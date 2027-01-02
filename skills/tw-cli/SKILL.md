---
name: tw-cli
description: "通过 tw --json CLI 安全接入织标工作台 · TenderWeave：默认 --engine agent 零 API 宿主驱动与显式 --engine api 批跑，tw work 任务包、幂等续做、预演零写、统一退出码与人工门禁。"
---
# 织标工作台 · TenderWeave CLI 通用接入

## 1. 接入与引擎边界

- 宿主已注入 `TW_SERVER_URL` 与 `TW_API_TOKEN` 时可直接 `tw --json ...`；否则用 `--root <DIR>`（本地隔离）或 `--server <URL>` 显式接入。`--root` 目录建议 `0700`，不得指向生产服务或系统生产数据目录。
- 服务令牌读 `TW_API_TOKEN` 或 `--token-file`（`0600`）；人类审批、覆盖或正式导出用 `tw auth login-session` 会话（`0700`/`0600`）。禁止命令行传明文密码或 token。
- **必须通过 CLI 或 HTTP API 读写业务数据**；严禁直接打开或修改 `project.db`、`settings.db` 等 SQLite 文件。遇 `CONNECTION_FAILED`/`UNAUTHENTICATED` 先查环境与 `auth status`，勿改读本地库。
- **默认 `--engine agent`（零 API 宿主驱动）**：即使预置 `TW_MODEL_*` 也不调用模型/视觉/嵌入/重排/远程解析（硬阻断 `ENGINE_AGENT_EGRESS_BLOCKED`）；宿主任务只写独立收据，不新增 `llm_invocation_logs`。仅显式 `--engine api` 走模型 API 批跑，不按 Key 自动切换。
- 未接入的旧语义命令（如 `tender ingest`、`deviation draft`、`outline generate`、`review run` 等）在 agent 下返回 `AGENT_COMMAND_UNSUPPORTED`（退出码 `2`，含 `hint`/`next_actions`），零模型与外网调用。
- TenderWeave 负责招投标项目状态、证据、人工确认和可重复的 Word/Excel 产物；联网查证、读图、原生 Office 编辑和渲染由宿主工具完成，并把实际证据回写或在交付中列明未验范围。

## 2. 固定节奏与安全纪律

1. 写命令按 **预演 → 写入 → 复核**：先 `--dry-run` 看 `planned_changes`，确认后执行，再用 `verify`/`show`/`report` 回读 revision。
2. 自愈重试最多 **2 次**：每次依据退出码、`anomalies[]`、`next_actions[]` 与最新 revision 修正输入；连续 2 次失败立即停机，向用户回报 `request_id`、`error_code` 与证据，不盲目重放。
3. 人工确认、审批、锁门禁（退出码 `3`）必须停机等待自然人；禁止模型自行确认、伪造确认人或绕过门禁。
4. **独立只读盲审**：标书体检、交叉核对或复审应派发全新隔离只读子代理（fresh subagent），不携带撰写/改稿历史与草稿思路，只传招标依据、待审文件、上轮缺陷清单（如有）与审查范围；子代理只读不改稿，只输出带原文定位的缺陷清单与六态处置建议。宿主不支持子代理时，提示用户新开干净对话并加载 `tw-module-e-review`。

## 3. 零 API 任务包节奏（`tw work`）

- 统一闭环：`work prepare` 领片 → 宿主按 `result_template` 生成 `tw.result/1` → `--dry-run work apply` 预验 → `work apply --input` 提交 → `work prepare --run` 续取 → 全部提交后 `work finish` 发布 → `work status --run` 或对应 `show`/`view` 回读。
- 源码共注册 **15 种** 任务（按模块）：A `tender.map`、`tender.extract`、`tender.addendum`；B `vendors.match`、`vendors.verify`；C `deviation.rows`、`deviation.vendor_diff`、`deviation.p2p`；D `outline.plan`、`draft.blocks`、`draft.rewrite`、`draft.rubric`、`gaps.fuse`；E `review.blind`、`review.recheck`。`tender.map` 只是示例；各任务的输入类型、结果数组、是否允许 `unread` 与发布效果以对应任务包契约为准，勿把 `items` 套到 `requirements` 或 `blocks`。默认零 API 路径含 `draft.rubric`、`review.blind`、`review.recheck`；`draft audit-rubric`、`review fresh-check` 仅在用户明确授权并显式 `--engine api` 时使用。
- 结果文件用 `--input <file>` 或 `--input -` 提交（禁止正文塞进命令行）；按 `result_template` 复制 `schema/kind/run/part/epoch/input_digest` 并严格覆盖本片目标，不增未知字段或重复键。
- 幂等与版本：给稳定 `--idempotency-key`；同键同文返回 `idempotent_replay=true` 且不增版本，同键异文报 `IDEMPOTENCY_CONFLICT`；每次片验收入账 `version` +1，仅 `finish` 发布推进全局 `baseline_revision`。
- 拒发（退出码 `2`）：跨标包、旧 `epoch`、错 `input_digest`、快照漂移、缺片、未清 `unread`、`--server` 未协商协议；失败整事务回滚不覆盖主表。`--dry-run` 只读预检、零写入。中途重启用 `work status` 查 `accepted_part_ids`/`missing_part_ids`/`current_part` 后 `work prepare --run` 续领。

```bash
tw --root ./ws --json --idempotency-key prep-1 --out ./p1.json work prepare -p PRJ-1 -l LOT-01 --kind tender.map --file ./rfp.docx --parts 2
tw --root ./ws --json --dry-run --idempotency-key ans-1 work apply -p PRJ-1 -l LOT-01 --input ./r1.json
tw --root ./ws --json --idempotency-key ans-1 work apply -p PRJ-1 -l LOT-01 --input ./r1.json
tw --root ./ws --json --out ./p2.json work prepare -p PRJ-1 -l LOT-01 --run <R1>
tw --root ./ws --json --idempotency-key fin-1 work finish -p PRJ-1 -l LOT-01 --run <R1>
tw --root ./ws --json work status -p PRJ-1 -l LOT-01 --run <R1>
```

## 4. 全局选项、信封与退出码

- **全局选项必须写在子命令之前**：`tw --root <dir> --json [--engine agent|api] [--dry-run] [--idempotency-key K] [--out F] [--summary] [--fields ...] <子命令>`；写在子命令之后视为错误；领域子命令自带同名参数（如 `draft p2p --out`）按其帮助。
- 固定加 `--json`：stdout 仅输出单个合法 JSON 信封，进度与告警走 stderr。信封含业务字段及 `quality_gate`（`pass|warn|fail`）、`anomalies[]`、`next_actions[]`、`bound`、`unreviewed_scope`；`anomalies` 含 `code/severity/target_id/evidence/auto_fixable`。
- `--summary` 折叠大数组至最多 10 条并保留计数与门禁；`--fields a,b,c` 做顶层或一层点路径投影。长任务加 `--wait`，`--timeout 0` 自适应；`--out` 原子落盘，不覆盖原件或输入。项目作用域支持 `-p/--project`、`-l/--lot`（缺省回退 `TW_PROJECT_ID`/`TW_LOT_ID`，标包默认 `LOT-01`）。
- 用退出码分支，不猜文本：

| 退出码 | 语义 | Agent 动作 |
|---|---|---|
| `0` | 成功 / 门禁通过 | 继续下一步 |
| `2` | 参数 / Schema / 状态或 revision 错误 | 修正参数或刷新 revision，不重试同请求 |
| `3` | 人工确认 / 审批 / 锁门禁停机 | 立即停机，转人类会话或请自然人审批 |
| `4` | 依赖 / 上游 / 内部错误 | 查服务、模型槽位与网络，可带 `task_id` 续查，最多自愈 2 次 |
| `5` | 已执行但待核告警（`quality_gate=warn`） | 不是失败：先查告警与 `next_actions` 再决定 |
| `6` | 确定性失败（存在阻断异常或校验不通过） | 按 `anomalies` 与 `next_actions` 修复后重跑 |

## 5. 面向用户的中文转述

- 硬错误（`ok=false` 或退出码 `2/3/4/6`）：优先转述 `error.user_message`/`details.user_message`，缺失时把 `message` 改写为通顺中文，不照读英文异常或类名；明确告知“当前步骤未完成/未写入，必须先处理”及影响与下一步。
- 软警告（`quality_gate="warn"`、退出码 `5` 或 `severity` 为 `warning`）：逐条转述 `user_message`（缺失时翻译 `evidence`/`reason`），明确告知“已继续产出，请核对后再用于正式投标”；不得谎报失败或隐瞒警告宣称整本合格。
- 面向用户的自然语言禁止直接抛 `error_code`、内部字段名（如 `target_id`、`input_digest`）或堆栈；仅在用户索要诊断或反馈运维时附 `request_id` 与必要代码，并用一句话解释。

## 6. 人类审批与安全红线

- 人类会话专属：`★` 告警 `dismiss`（人类主体 + ≥4 字说明并落审计）、override 放行、正式（`formal`）偏离表/合稿导出；`OVERRIDE_CONFIRMATION_REQUIRED`（退出码 `3`）须自然人确认。
- 原件只读：不修改 `01_originals/`；`--out` 只写目标路径。零密钥：stdout/stderr/日志不回显密码或令牌，不打印 `--token-file` 内容；凭据走设置中心，不命令行明文传。
- 模型槽位由设置中心配置，不在 Skill 写死模型名；`verify` 与确定性裁判绝不调用 LLM。

## 7. 五模块导航

五个模块平级，共用项目、条款、证据、决定与版本，按目标选择，不强行串行。

| 模块 | 覆盖能力 | Skill |
|---|---|---|
| A 招标拆解与澄清 | 接件识别、拆标、补读、多源合并、补遗、范围确认 | `tw-module-a-tender` |
| B 厂商、选型与备料 | 九维查漏、选型证据、配单来料、三方对照、批次函件 | `tw-module-b-vendors` |
| C 偏离表与点对点应答 | 四项确认、分批写答、补料回读、手改锁、原章照录 | `tw-module-c-deviation` |
| D 分章撰写与证明 | 大纲分章、模板事实分离、评分覆盖、无框合册、红框举证 | `tw-module-d-drafting` |
| E 投标体检与复审 | 定向审查、独立盲审、证据对账、复审六态 | `tw-module-e-review` |

- 可选 MCP 入口 `tw-mcp`：工具以现场 `list_tools` 发现为准，不替代 CLI 审计。
- 故障自查：`2` 先刷新 `show`/`status` 拿最新 revision；`3` 转人类会话或请自然人审批；`4` 查连接与模型槽位；`5/6` 先查告警与 `next_actions`。禁止用不存在的命令或临时脚本冒充正式流程。
