---
name: tw-cli
description: "通过 tw --json CLI 安全接入织标工作台 · TenderWeave：默认 --engine agent 零 API 宿主驱动与 --engine api 显式批跑，tw work 任务包节奏、幂等续做、预演零写与统一退出码。"
---
# 织标工作台 · TenderWeave CLI 接入与通用约定

## 1. 接入模式

- 在宿主 Agent 运行环境中，如系统已注入 `TW_SERVER_URL` 与访问令牌 `TW_API_TOKEN`，可直接执行 `tw --json ...`；未注入时使用 `--root` 或 `--server` 显式接入。
- `tw` 是唯一命令入口，统一使用 `tw` / `TW_*` 约定。**默认 `--engine agent`（零 API 宿主驱动）**：即使预置了 `TW_MODEL_*` 也不调用模型/视觉/嵌入/重排/远程解析端点（硬阻断并抛 `ENGINE_AGENT_EGRESS_BLOCKED`，宿主任务写独立任务收据而不新增 `llm_invocation_logs`）；只有显式传 `--engine api` 才走原有模型 API 批跑，绝不按有无 Key 自动切换。
- **必须通过 CLI 或 HTTP API 读写业务数据**，保留权限校验与审计；**严禁**直接打开或修改任何本地 `project.db`、`settings.db` 等 SQLite 文件绕过 API。
- 若遇 `CONNECTION_FAILED` 或 `UNAUTHENTICATED`，先检查 `TW_SERVER_URL` 与令牌环境变量，或查看 `tw --json auth status`；不要改读本地数据库绕过。
- 服务直连：`--server <url>`（或 `TW_SERVER_URL`）。服务令牌默认读 `TW_API_TOKEN` 或 `--token-file <0600 文件>`；需人类审批/覆盖/正式导出时使用 `tw auth login-session` 写入的人类会话（目录 `0700`、文件 `0600`）。
- **禁止**在命令行传明文密码或 token；密码只支持交互式隐藏输入或标准输入。
- **本地隔离**：`--root <DIR>` 直接构建隔离 `CoreService`，在目录内创建独立 `settings.db` 与项目；CI、评测、校标一律用它。`--root` 目录应仅本人可写（建议 `0700`）。
- **绝对禁止**操作生产服务、把命令指向生产服务地址或读取系统默认生产数据目录。

## 2. 固定节奏与重试铁律

0. 引擎边界：默认 `--engine agent` 下，已接入的本地确定性命令（如 `project`/`lot`/`source register`/`source search`/`tender view`/`tender verify`/`tender intake`/`rag` 本地词法检索等）与 `tw work` 直接执行；未接入的旧语义命令（如 `tender ingest`、`tender extract-chapter`、`deviation draft`、`outline generate`、`draft chapter`/`rewrite`、`review run`/`fresh-check`、`vendors upload-return`、`style extract`/`learn`、`copilot` 等）明确返回结构化错误 `AGENT_COMMAND_UNSUPPORTED`（退出码 `2`，含 `hint` 与 `next_actions`），未执行任何模型或外网调用。确需原模型批跑时由用户明确授权并在子命令前显式加 `--engine api`（`--server` 远程批跑同理需 `--engine api`）。
1. 所有写命令固定按 **预演 → 写入 → 复核** 三步：先加 `--dry-run` 预演查看 `planned_changes` 与影响范围，确认无误后再正式执行，最后用 `verify`/`show`/`report` 回读状态与 revision。
2. 自愈重试最多 **2 次**：每次重试必须先依据退出码、`anomalies[]`、`next_actions[]` 与最新 revision 修正输入或环境；连续 2 次失败立即停机，不得盲目重放同一请求，向用户回报 `request_id`、`error_code` 与已收集证据。
3. 人类确认、审批、锁门禁（退出码 `3`）必须停机等待自然人；禁止模型自行“确认”、伪造确认人或绕过人工门禁。
4. **独立只读子代理盲审**：凡执行标书体检、交叉核对或复审，强烈建议宿主 Agent 派发一个全新的隔离只读子代理（fresh subagent）执行，严禁携带撰写/改稿阶段的对话历史与草稿思路；仅向子代理传入招标原文/澄清、待审投标文件、上轮缺陷清单（如有）及审查范围；盲审子代理只读不改稿，仅输出带原文定位的缺陷清单与六态处置建议；若当前宿主 Agent 不支持派发子代理，须明确提示用户新开一个干净对话再加载 `tw-module-e-review` 独立复核。

## 2.1 零 API 任务包节奏（`tw work`，S1 支持 `kind=tender.map`）

- 最小闭环：读取一片 → 宿主填写章节归属 → 预验/提交 → 续取下一片 → 全集发布后回读。当前仅开放 `--kind tender.map`；其余语义 `kind` 或未接入旧命令在 `agent` 下均明确拒绝，绝不降级冒充 AI 完成。

```bash
tw --root ./ws --json --idempotency-key prep-1 --out ./p1.json work prepare -p PRJ-1 -l LOT-01 --kind tender.map --file ./rfp.docx --parts 2
tw --root ./ws --json --dry-run --idempotency-key ans-1 work apply -p PRJ-1 -l LOT-01 --input ./r1.json
tw --root ./ws --json --idempotency-key ans-1 work apply -p PRJ-1 -l LOT-01 --input ./r1.json
tw --root ./ws --json work prepare -p PRJ-1 -l LOT-01 --run <R1> --out ./p2.json
tw --root ./ws --json --idempotency-key fin-1 work finish -p PRJ-1 -l LOT-01 --run <R1>
tw --root ./ws --json work status -p PRJ-1 -l LOT-01 --run <R1>
```

- `prepare`：首次给 `--kind` 与 `--file`（本地 DOCX，只读不改原件）或已登记的 `--source-doc-id`，可用 `--parts N` 或 `--units-per-part K` 控制切分。返回 `run`、`part`、`input_digest` 和 `packet`（含 `sources`、`targets`、`result_template`、`instructions_zh`，并原子写入 `--out` 与受管工作目录）；续取只给 `--run`（可选 `--part`），全部已交时 `work_state="ready"` 且 `packet=null`。
- 结果格式（`tw.result/1`，用 `--input <file>` 或 `--input -` 从 stdin 传，禁止正文塞进命令行）：从 `result_template` 复制 `schema/kind/run/part/epoch/input_digest`，把 `items` 填成本片全部目标的 `{"unit_id","chapter","classification"}`（`classification` 取 `technical_core`/`commercial_core`/`template_skip`）；可选 `skipped:[{"unit_id","reason"}]`（理由≥2字）与 `unread:[unit_id]`，要求 `items ∪ skipped ∪ unread = targets` 且三集合互斥、无未知字段、JSON 无重复键。
- 幂等与版本：务必给稳定 `--idempotency-key`（不传时按内容派生确定性键）。同键同请求返回 `idempotent_replay=true`，`version`/`baseline_revision`/`workbench_commands` 行数均不变；同键异文报 `IDEMPOTENCY_CONFLICT`；不同键对同一 `(run,part,epoch)` 重交不同候选也拒绝覆盖。每次新片验收入账 `version` +1，但不提前推进全局 `baseline_revision`（防兄弟片互踢），仅 `finish` 发布时 +1。
- 拒发与事务回滚（退出码均为 `2`）：跨标包（`-p/-l` 不属于该运行或结果 `scope` 不符）、旧 `epoch`、错 `input_digest`、标包 `baseline_revision` 或来源 `sha256` 快照漂移、缺片、`unread` 未清、`--server` 未协商协议。失败整事务回滚，不写入也不覆盖 `tender_chapter_map`。
- 预演与续做：`--dry-run` 进入领域只读预检（只读连接 + `query_only`），`prepare` 返回 `planned_parts` 体量估计、`apply` 返回 `would_accept`、`finish` 返回 `chapters_preview`，严格零数据库/文件/网络写入。中途重启后用 `work status --run <R>`（或 `work status` 列出本标包运行）查看 `accepted_part_ids`/`missing_part_ids`/`current_part`，再 `prepare --run` 续领未交片。
- 收据与回读：宿主提交写独立任务收据（SQLite `workbench_commands` + `02_work/<lot>/agent_work/<run>/receipts/*.json` 落盘并回读校验摘要），**新增 `llm_invocation_logs` 恒为 0**。`finish` 发布到 `tender_chapter_map` 后可用 `work status --run`（`chapters`/`chapter_map`）或 `tender view`（`chapter_map`；未完成条款拆标时可能带待核告警退出码 `5`，属非阻断告警）回读章节清单；后续招标范围人工确认仍需自然人执行，宿主不得自签。

## 3. 全局选项位置、统一信封与退出码

- **全局选项必须写在子命令之前**：用法骨架为 “tw --root <dir> --json [--engine agent|api] [--dry-run] [--idempotency-key K] [--out F] [--summary] [--fields ...] <子命令>”；`--engine` 默认 `agent`；全局选项写在子命令之后视为错误。
- 固定加 `--json`：stdout 只输出单个合法 JSON 信封，进度、心跳、告警全部走 stderr。
- `--summary` 折叠 `rows/requirements/items/findings/blocks/chapters` 等大数组至最多 10 条并保留计数与门禁；`--fields a,b,c` 做顶层或一层点路径字段投影；`--dry-run` 用于写命令预演，严禁提交数据库或写盘。
- 长任务（拆标、原厂核验、偏离草拟、大纲、章节起草、体检、RAG 重建、断点续拆）加 `--wait`；`--timeout 0` 表示按命令自适应。通用参数还有 `--idempotency-key`、`--bypass-cache`、`--out`（同目录临时文件→`fsync`→格式校验→原子替换）。
- 所有项目作用域命令支持 `-p/--project` 与 `-l/--lot`（缺省回退 `TW_PROJECT_ID` / `TW_LOT_ID`，标包默认 `LOT-01`）。
- 所有 JSON 回执统一信封：保留业务字段并追加 `quality_gate`（`pass|warn|fail`）、`anomalies[]`、`next_actions[]`、`bound`、`unreviewed_scope`；`anomalies` 含 `code/severity/target_id/evidence/auto_fixable`。
- 用退出码分支，不要盲猜文本：

| 退出码 | 语义 | Agent 动作 |
|---|---|---|
| `0` | 成功 / 门禁通过 | 继续下一步 |
| `2` | 参数 / Schema / 状态或 revision 错误 | 修正参数或刷新 revision；不要重试同请求 |
| `3` | 人工确认 / 审批 / 锁门禁停机（含权限与安全红线） | 立即停机；改用人类会话或请自然人审批，禁止自签 |
| `4` | 依赖 / 上游 / 内部错误（服务、模型槽位、网络、超时、未预期内部错） | 检查 `--server`、模型槽位与网络；可带 `task_id` 续查，最多自愈 2 次 |
| `5` | 已执行但待核告警（`quality_gate=warn`） | **不是失败**：先查告警、待核项与 `next_actions` 再决定，不要盲目重跑 |
| `6` | 确定性失败（至少 1 条 blocking anomaly / 校验不通过） | 按 `anomalies` 与 `next_actions` 修复后重跑 |

## 3.1 面向用户的错误与告警人话规约（error / warning 必读）

当 `tw` 返回**硬错误 `error`** 或**软警告 `warning`** 时，助手是面向普通用户说话的翻译官，不是日志转发器。必须遵守以下三条：

1. **优先转述 `user_message` 中文大白话结论与下一步建议**：
   - **硬错误 `error`（硬阻断）**：当返回信封 `ok=false`（或退出码为 `2`/`3`/`4`/`6`，含 `error_code` / `code`）时，优先读取并转述 `error.user_message` 或 `details.user_message`；若该字段缺失，则把 `message` 改写成通顺的中文大白话转述（绝不照读英文报错或异常类名）。
   - **软警告 `warning`（非阻断告警）**：当返回信封 `quality_gate="warn"`（常见退出码 `5`）或 `warnings[]` / `anomalies[]` 中存在 `severity="warning"`（或 `warn`）的条目时，逐条读取并转述各条的 `user_message`（若某条未提供 `user_message`，则把该条的 `evidence` 或 `reason` 翻译成中文大白话，并保留其影响说明）。
2. **严格区分两类话术，绝不混淆严重度**：
   - **“必须先解决才能继续”**（硬阻断 `error`、退出码 `2`/`3`/`4`/`6`，或 `severity` 为 `blocking`/`critical` 的阻断项）：明确告诉用户“当前这一步还没有完成/没有写入，必须先处理才能继续”，说清发生了什么、影响什么，再给出明确的下一步动作（如“请核对招标依据文件路径后重新提供”“请确认这条问题对应的正确段落后重试”“这一步需要您本人确认审批后才能继续”）。问题解决前不得继续推进依赖步骤或盲目重放同一命令。
   - **“已继续产出但请核对”**（软警告 `warning`、`quality_gate="warn"`、退出码 `5` 或非阻断提示）：明确告诉用户“系统已经继续产出了结果，但有以下事项请你核对后再用于正式投标”，逐条用大白话说明发生了什么、可能影响什么、建议怎么核对（例如：某段文字超过单片建议长度但已完整保留未截断、只审了部分章节、还有图片未人工查看、未提供招标原文只能查内部一致性等）。不得把软警告谎报成“任务失败”，也不得隐瞒警告宣称“整本合格/全部通过”。
3. **绝不直接向用户甩程序细节**：面向用户的自然语言回复中，**禁止直接抛出**程序错误码（如 `INVALID_INPUT`、`REVIEW_QUOTE_UNVERIFIED` 等 `error_code`/`code` 原值）、JSON 字段名（如 `bid_ref`、`target_id`、`input_digest`、`details`、`anomalies`）或堆栈信息（`Traceback`、`exception` 类名、文件行号栈）。这些字段仅供你内部判断和日志留存；只有在用户主动索要技术诊断细节或需要向运维/开发反馈时，才可附上 `request_id` 与必要代码，并用一句话解释含义。内部自愈重试仍须遵守第 2 节“最多 2 次、不得盲目重放”铁律。

## 4. 人类审批与安全红线

- 人类会话专属：`★` 告警 `dismiss`（必须人类主体 + ≥4 字说明并落审计）、override 放行、正式（`formal`）偏离表/合稿导出。
- 正式导出遇未处置 `★` 告警返回 `OVERRIDE_CONFIRMATION_REQUIRED`（退出码 `3`）；必须先由自然人确认，禁止模型自行确认。
- 原件只读：不得修改 `01_originals/`；`--out` 只写本地目标路径，不覆盖原件或输入文件。
- 零密钥原则：stdout/stderr/日志不会回显密码或令牌；不要把 `--token-file` 内容打印出来。设置中心只允许受控白名单键；凭据写入走 Web 设置中心，不在 CLI 明文传。
- 模型槽位由设置中心统一配置，不在 Skill 写死模型名；`verify` 与 `audit-rubric` 的确定性裁判绝不调用 LLM。

## 5. 五模块 Skill 导航

五个模块平级，共用项目、条款、证据、决定和版本；按用户当前目标选择对应模块，不强行串行。

| 模块 | 覆盖能力 | Skill |
|---|---|---|
| A 招标拆解与澄清 | 接件识别、拆标、审阅纠正、范围确认、外部查证对照、补遗 | `tw-module-a-tender` |
| B 厂商、选型与原厂备料 | 九维查漏、三方对照、材料批次、换厂与函件边界 | `tw-module-b-vendors` |
| C 偏离表与点对点应答 | 四项确认、红黑底稿、最小改字、点对点原章照录 | `tw-module-c-deviation` |
| D 分章撰写与证明材料 | 大纲分章、模板事实分离、无框合册、红框举证、局部修订 | `tw-module-d-drafting` |
| E 投标体检与独立复审 | 定向审查、交标取证、清上下文复审与六态处置 | `tw-module-e-review` |

- **模块 E 导航纪律**：执行标书体检、交叉核对或复审时，默认按「独立只读子代理盲审纪律」执行——强烈建议派发全新隔离只读子代理（fresh subagent），严禁携带撰写/改稿阶段对话历史与草稿思路，仅传入招标原文/澄清、待审投标文件、上轮缺陷清单（如有）与审查范围；子代理只读不改稿，只输出带原文定位的缺陷清单与六态处置建议；宿主不支持子代理时须提示用户新开干净对话并加载 `tw-module-e-review` 独立复核。
- 可选 MCP 入口：`tw-mcp`（详见对应 Skill；工具集合以现场 `list_tools` 发现为准，不替代 CLI 审计）。

## 6. 通用接入与项目命令示例

```bash
tw --json auth login-session --username "$USER"
tw --json auth status
tw --json project create "项目名" --project-id PRJ-X --lot LOT-01
tw --json project show -p PRJ-X -l LOT-01
tw --json project dashboard --limit 20
tw --json lot create -p PRJ-X --lot-id LOT-02 --name "标包二"
tw --json lot list -p PRJ-X
tw --json source register --project PRJ-X --lot LOT-01 --path 01_originals/LOT-01/招标文件.docx --doc-id DOC-1 --source-key rfp --operation-key REG-1
tw --json workbench get --project PRJ-X --lot LOT-01
```

## 7. 兼容与退役

- 旧命令兼容仅保留真实存在的 `source`、`task`、`check` 三组；`check` 是 Phase-1 阻断检查（有阻断时退出码 `6`），不等于历史 CP5 放行，也不替代五模块门禁。
- 清上下文复审统一用 `tw --root ./projects --json review fresh-check -p PRJ-X -l LOT-01 --scope chapter --module M-1 --max-rounds 2`；已退役入口与旧七步剧本不再提供可执行路径。
- 目录接件识别（`tender intake`）、条款纠正（`tender patch`）、外部查证（`tender compare-external`）、四项确认（`deviation confirm`，仅 `--root`）、无框合册（`draft pdf-book`）、红框举证（`draft tech-proof`）与结构化差异（`review diff`）均有正式 CLI；禁止用不存在的命令或临时脚本冒充。
- 故障自查：退出码 `2` 先刷新 `show`/`status` 拿最新 revision；退出码 `3` 转人类会话或请自然人审批；退出码 `4` 检查 `--server`/模型槽位/网络并带 `task_id` 续查；退出码 `5`/`6` 先查告警、`anomalies` 与 `next_actions`。
- 统一入口约定：`tw` 统一命令树、退出码与 JSON 信封；环境变量使用 `TW_*` 前缀，Skill 目录使用 `tw-*` 命名。
