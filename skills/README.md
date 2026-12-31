# TenderWeave（织标）v1.0.1 可分发 Skills

本目录包含 TenderWeave（织标）v1.0.1 公开发行的 7 个活跃 Skill。目录名与 frontmatter `name` 统一使用 `tw-*` 标识；命令示例统一使用 `tw` 主命令入口，参数与 JSON 输出信封一致。

## 发行清单（7 个）

- `tw-cli/`：主 CLI 接入 Skill，覆盖 `tw --json` 通用约定、全局选项位置、统一信封与退出码、人工确认门禁、五模块 Skill 导航与接入约定。
- `tw-module-a-tender/`：模块 A — 招标拆解与澄清（接件识别、全面拆标、审阅纠正、范围确认、外部查证对照与补遗）。
- `tw-module-b-vendors/`：模块 B — 厂商、选型与原厂备料（九维查漏、要求—来料—入稿三方对照、材料批次与函件边界）。
- `tw-module-c-deviation/`：模块 C — 技术、商务偏离表与点对点应答（四项合并确认、红黑底稿、最小改字、补料回灌与手改锁）。
- `tw-module-d-drafting/`：模块 D — 投标文件分章撰写与证明材料（大纲分章、模板与事实分离、无框图片合册、红框举证与局部修订）。
- `tw-module-e-review/`：模块 E — 投标体检与独立复审（定向审查、跨文件对账、清上下文复审与六态处置）。
- `tw-mcp/`：可选 MCP 接入说明（`tw mcp`），说明工具发现、参数边界、权限与错误契约。

## 安装到宿主 Agent

1. 从发行 Wheel 的 `site-packages/skills/` 或发行资产中的 `skills/` 目录获取上述 Skill 目录。
2. 将需要的 Skill 目录整体复制到宿主 Agent 的 Skills 目录（按宿主 Agent 的官方约定放置，保留 `SKILL.md` 与 `references/` 子目录结构）。
3. 启动新的宿主 Agent 会话，确认 Skill 索引能发现 `tw-cli`、`tw-mcp` 与 `tw-module-a-tender` ～ `tw-module-e-review`。
4. 先用只读命令验证连接与版本，例如 `tw --version`、`tw --root ./projects --json pack list`、`tw --root ./projects --json project list`。

## 使用与安全注意

- 优先复制 `tw-cli` 与当前任务对应的模块 Skill；五个模块平级，共用项目、条款、证据、决定与版本。
- 所有写命令遵循“预演 → 写入 → 复核”节奏；遇到人工确认/审批/锁门禁（退出码 `3`）必须停机等待自然人，不得自行确认或绕过。
- 不要把 Token、API Key、密码或项目绝对路径写入 Skill 文件、提示词或提交记录；凭据通过设置中心、环境变量或仅本人可读的令牌文件提供。
- 本地隔离模式使用 `tw --root <DIR> --json ...`；远程模式使用 `tw --server <URL> --json ...`。Linux 与原生 Windows（Python 3.12+）均支持本地模式；Windows PowerShell 设置环境变量可使用 `$env:NAME = "value"`。
- PDF 渲染与回读相关能力（如 `draft pdf-book`、`draft tech-proof`）需要系统安装 Poppler（`pdftoppm`、`pdfinfo`、`pdftotext`）；未安装时相关命令会返回明确的阻断错误。
- MCP 为可选入口，不替代 CLI 审计；工具集合以客户端现场 `list_tools` 发现为准，人工审批与正式导出仍须走人类会话入口。
