# TenderWeave（织标）Skills 目录

本目录随 TenderWeave 发行包提供 7 个活跃 Skill：`tw-cli`、`tw-mcp` 与 `tw-module-a-tender` 至 `tw-module-e-review`。目录名与 frontmatter `name` 统一为 `tw-*`，命令示例统一使用 `tw` 入口；不依赖任何旧版标书技能。

## 目录导航（7 个）

- `tw-cli/`：CLI 通用接入、全局选项、统一 JSON 信封与退出码、人工门禁、任务包节奏与五模块导航。
- `tw-module-a-tender/`：模块 A — 招标拆解、多源附件合并、补遗与范围确认；按需读 `references/basis-and-clarification.md`。
- `tw-module-b-vendors/`：模块 B — 厂商选型与证据、配单与来料、三方对照、批次与函件；按需读 `references/selection-and-evidence.md`、`references/bom-and-materials.md`。
- `tw-module-c-deviation/`：模块 C — 偏离表四项确认、分批写答、补料与手改锁、点对点应答；按需读 `references/response-modes.md`。
- `tw-module-d-drafting/`：模块 D — 分章撰写、模板与事实分离、评分覆盖、无框合册与红框举证。
- `tw-module-e-review/`：模块 E — 投标体检、独立盲审、证据对账与复审六态。
- `tw-mcp/`：可选 MCP 接入说明（工具以现场 `list_tools` 发现为准，不替代 CLI 审计）。

## 安装与加载

1. 从发行 Wheel 的 `site-packages/skills/` 或发行资产 `skills/` 获取完整目录。
2. 将所需 Skill 目录整体复制到宿主 Agent 的 Skills 目录，保留 `SKILL.md` 与 `references/` 子目录结构；缺少参考文件时相对链接会断。
3. 启动新会话，确认宿主能发现 `tw-cli`、`tw-mcp` 与五个模块 Skill。
4. 先按入口 Skill 的触发链接只读命中主题的 `references/` 文档，复合任务随步骤加载；不要一次加载全部参考。
5. 用只读命令验证连接与版本，例如 `tw --version`、`tw --root ./projects --json pack list`、`tw --root ./projects --json project list`。

## 使用与安全

- 五个模块平级，共用项目、条款、证据、决定与版本；按当前目标选择模块，不强行串行。
- 写命令遵循“预演 → 写入 → 复核”；遇人工确认、审批或锁门禁（退出码 `3`）立即停机等待自然人，不得自签或绕过。
- 联网查证、读图、原生 Office 编辑与渲染由宿主工具完成；交付时写清实际使用的工具与未验范围。
- 不把 Token、API Key、密码或绝对路径写入 Skill、提示词或提交记录；凭据走设置中心、环境变量或仅本人可读的令牌文件。
- 本地隔离用 `tw --root <DIR> --json ...`；远程用 `tw --server <URL> --json ...`。Linux 与原生 Windows（Python 3.12+）均支持本地模式。
- PDF 渲染与回读（如 `draft pdf-book`、`draft tech-proof`）依赖 Poppler（`pdftoppm`、`pdfinfo`、`pdftotext`）；缺失时命令会给出明确阻断错误。
