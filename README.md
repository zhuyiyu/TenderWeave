# TenderWeave（织标）v1.0.1

TenderWeave（织标）是面向招投标与文档审核场景的开源 **Skill + CLI 工作台底座**：以可验证的 Python 领域内核和本地优先 SQLite 存储为基础，通过 `tw` 命令行、可选 MCP 与 7 个可分发 Agent Skill，把招标拆解、厂商与选型备料、偏离表与点对点应答、分章撰写与证明材料、投标体检与独立复审串成可审计、可回读、人工拍板的完整工作流。

本仓库是 v1.0.1 的 **Skill + CLI 最小发行集**：不包含旧 Web 前端、Node Sidecar、内部评测与历史文档，只保留运行所需的领域内核、CLI/MCP/API 接口、Pack 与活跃 Skill。

## 给 AI Agent 的一键安装与配置指南

把下面这段中文指令完整复制发送给任意 AI Agent（如 Hermes、OpenCode、Claude Code 等）。Agent 应按顺序完成环境检测、隔离安装、Skill 挂载、工作区初始化与自检；遇到缺失的前置条件必须停止猜测并清晰说明。

```text
你正在为用户安装和配置 TenderWeave（织标）Skill + CLI 工作台。请严格按以下顺序执行，并在每一步完成后简要回报结果：

1. 环境检测：识别当前操作系统（Linux / macOS / Windows），检查 Python 版本是否 >= 3.12、是否可用 uv 或 pip，以及 PDF 渲染工具 Poppler 是否已安装（pdftoppm、pdfinfo、pdftotext 是否在 PATH 中）。
2. 隔离安装：创建独立虚拟环境（推荐 .venv），在其中安装最新 tenderweave Wheel（当前目录若有 tenderweave-1.0.1-py3-none-any.whl 则安装该文件，否则从 GitHub Release 或 Gitee Releases 国内镜像 https://gitee.com/xian-yi/TenderWeave/releases 获取最新版本）；不要安装到系统全局 Python。
3. 挂载 Skill：从已安装 Wheel 的 site-packages/skills/ 或发行资产 skills/ 目录中，复制 tw-cli 与五个模块 Skill（tw-module-a-tender、tw-module-b-vendors、tw-module-c-deviation、tw-module-d-drafting、tw-module-e-review），以及可选的 tw-mcp，到当前宿主 Agent 对应的 Skills 目录，保留 SKILL.md 与 references/ 目录结构。
4. 初始化工作区与配置：创建默认工作区目录（例如 ./projects），配置环境变量 TW_WORKSPACE_ROOT、TW_MODEL_BASE_URL、TW_MODEL_API_KEY、TW_MODEL_MAIN；需要 OCR 时再配置 TW_OCR_DOCLING_URL 或 TW_OCR_VISION_URL。不要把 API Key 写入仓库、Skill 文件或日志。
5. 自检：激活虚拟环境后运行 tw --version 与 tw --root <工作区目录> --json pack list，确认版本可正常输出，且能列出 bidding 与 general 两个内置 Pack。
6. 缺前置条件处理：如果缺少 Python 3.12+、uv/pip、Poppler、模型 API Key 或 OCR 地址，立即停止猜测与继续安装，向用户清晰列出「缺少什么、影响哪些具体功能、下一步该如何提供或安装」（例如缺 Python 阻断安装；缺 Poppler 影响 PDF 转图、合册与回读；缺模型 API Key 影响拆标、撰写、体检等 AI 命令；缺 OCR 地址影响 docling_http/vision_model 模式），等待用户补齐后再继续。
```

## 核心特性

- **可验证的五模块工作流**：A 招标拆解与澄清、B 厂商与选型备料、C 偏离表与点对点应答、D 分章撰写与证明材料、E 投标体检与独立复审。
- **Skill + CLI 双入口**：`tw` 为统一主命令入口，子命令、参数、JSON 输出信封与退出码完全一致。
- **本地优先、零中间件**：默认使用 SQLite 本地库与私有目录对象存储，无需 Redis、Kafka 或外部消息队列；`--root <DIR>` 可创建完全隔离的本地工作区。
- **Linux 与原生 Windows 普通用户支持**：内置跨平台文件/目录安全适配、Windows 私有 ACL 设置库、SQLite 只读/写守卫与沙箱化文档解析；Windows 10/11 上可直接使用本地 `--root` 模式。
- **人工确认门禁**：人工确认、审批与锁门禁统一返回退出码 `3` 并停机等待自然人，不允许模型自签或绕过。
- **安全边界**：`01_originals/` 只读、私有目录权限、SSRF 防护与出网策略、OOXML 宏/解压炸弹清洗、审计日志追加写不可篡改。
- **可选企业扩展**：按需安装 `[postgres]`、`[s3]`、`[oidc]` extras 启用 PostgreSQL 行级安全、对象存储与 OIDC 身份。

## 平台与运行要求

| 项目 | 要求 |
|---|---|
| Python | 3.12 及以上 |
| 操作系统 | Linux（x86_64）与原生 Windows 10/11（x86_64）普通用户本地模式 |
| 本地存储 | 内置 SQLite 与本地文件系统，无需额外数据库 |
| 可选 PDF 工具 | Poppler（`pdftoppm`、`pdfinfo`、`pdftotext`），用于 PDF 转图、合册与回读类命令 |
| 可选办公工具 | LibreOffice（旧格式转换/视觉 QA 降级）与 `officecli`（缺失时 OOXML 校验回退内建 `zipfile` + `defusedxml`） |

## 安装

### 从 Release Wheel 安装（推荐）

从 GitHub Release 或 Gitee Releases 国内镜像下载 `tenderweave-1.0.1-py3-none-any.whl`，在全新虚拟环境中安装：

- GitHub Release：<https://github.com/zhuyiyu/TenderWeave/releases>
- Gitee Releases（国内镜像）：<https://gitee.com/xian-yi/TenderWeave/releases>

```bash
# Linux
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install ./tenderweave-1.0.1-py3-none-any.whl
```

```powershell
# Windows PowerShell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install .\tenderweave-1.0.1-py3-none-any.whl
```

### 从源码安装

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install .
```

按需安装可选 extras：

```bash
python -m pip install ".[postgres]"   # PostgreSQL 后端（LGPL-3.0-only 动态依赖）
python -m pip install ".[s3]"         # S3/MinIO 对象存储
python -m pip install ".[oidc]"       # OIDC 身份提供方
```

### 安装校验

```bash
tw --version          # 织标工作台 · TenderWeave 1.0.1
tw --root ./projects --json pack list
```

`pack list` 应列出 `bidding` 与 `general` 两个内置 Pack。

## 快速开始

以下示例全部使用本地隔离目录 `./projects` 与合成项目名，不会触碰任何外部服务：

```bash
# 查看版本与可用 Pack
tw --version
tw --root ./projects --json pack list

# 创建示例项目与标包
tw --root ./projects --json project create "示例项目" \
  --project-id PRJ-DEMO --lot LOT-01 --lot-name "第一标包"
tw --root ./projects --json project show -p PRJ-DEMO -l LOT-01

# 查看工作台与受控动作清单
tw --root ./projects --json workbench dashboard --limit 20
tw --root ./projects --json actions manifest

# 查看当前设置（凭据不会回显）
tw --root ./projects --json settings show
```

### 本地模式与远程模式

- **本地隔离模式**：`tw --root <DIR> --json <命令>`，适合个人使用、CI 与验收；`--root` 目录建议仅当前用户可写（Linux `0700`，Windows 私有 ACL）。
- **服务端模式**：`TW_WORKSPACE_ROOT=./projects tw serve --host 127.0.0.1 --port 8000` 启动 API 服务；本 Skill + CLI 发行集不包含 Web 前端，`/` 返回 API-only 状态 JSON，`/docs` 在配置令牌后可访问。
- **远程客户端模式**：`tw --server http://127.0.0.1:8000 --json <命令>`，令牌通过 `TW_API_TOKEN` 或 `--token-file <0600 文件>` 提供；需要人类审批/覆盖/正式导出时使用 `tw auth login-session` 创建人类会话。
- **MCP 可选入口**：本地 stdio 使用 `tw mcp`；服务端设置 `TW_ENABLE_MCP=1` 后可在 `/mcp` 挂载受控 HTTP MCP。MCP 为可选能力，不替代 CLI 审计。

### 模型与 OCR 配置

AI 类命令需要先在设置中心（`settings show` / 设置 API）或环境变量中配置 OpenAI 兼容模型网关；未配置时返回 `MODEL_NOT_CONFIGURED`（退出码 `4`），不会静默降级或用模板冒充模型调用。

常用环境变量（均为可选）：

```bash
export TW_MODEL_BASE_URL="http://127.0.0.1:3425/v1"   # OpenAI 兼容接口地址
export TW_MODEL_API_KEY="<your-api-key>"              # 仅从环境或受保护文件提供，勿写入仓库
export TW_MODEL_MAIN="<model-id>"                     # 主业务模型槽位；另有 FAST/EXTRACT/DRAFT/REVIEW 等槽位
```

Windows PowerShell 使用 `$env:TW_MODEL_BASE_URL = "..."` 设置同名变量。OCR 视觉识别默认关闭，启用前需在设置中心完成显式授权；`ocr.mode` 支持 `disabled`、`docling_http` 与 `vision_model`。

## 7 个发行 Skill 快速上手

本仓库 `skills/` 与 Wheel 内 `site-packages/skills/` 包含 7 个活跃 Skill：

| Skill 目录 | 用途 |
|---|---|
| `tw-cli` | 主 CLI 接入约定：`tw --json` 全局选项、统一信封、退出码、预演→写入→复核节奏与五模块导航 |
| `tw-module-a-tender` | A 招标拆解与澄清：接件识别、全面拆标、审阅纠正、范围确认、外部查证对照与补遗 |
| `tw-module-b-vendors` | B 厂商、选型与原厂备料：九维查漏、三方对照、材料批次与函件边界 |
| `tw-module-c-deviation` | C 偏离表与点对点应答：四项确认、红黑底稿、最小改字、补料回灌与手改锁 |
| `tw-module-d-drafting` | D 分章撰写与证明材料：大纲分章、模板与事实分离、无框合册、红框举证与局部修订 |
| `tw-module-e-review` | E 投标体检与独立复审：定向审查、交标取证、清上下文复审与六态处置 |
| `tw-mcp` | 可选 MCP 接入说明：工具发现、参数边界、权限与错误契约 |

### 把 Skill 安装到宿主 Agent

1. 从 Wheel 的 `site-packages/skills/` 或发行资产 `skills/` 目录复制需要的 Skill 目录（建议至少复制 `tw-cli` 与当前任务对应的模块 Skill）。
2. 粘贴到宿主 Agent 的官方 Skills 目录，保持 `SKILL.md` 与 `references/` 子目录结构不变。
3. 启动新的宿主 Agent 会话，确认 Skill 索引能发现上述名称。
4. 先用只读命令验证：`tw --version`、`tw --root ./projects --json pack list`，再让 Agent 按 `tw-cli` 与模块 Skill 自主调用 `tw --json ...`。

安全注意：不要把 Token、API Key、密码或项目绝对路径写入 Skill 文件或提示词；Skill 中所有写操作均应遵循“预演 → 写入 → 复核”，遇退出码 `3` 必须停机等待自然人确认。

## Poppler 与可选外部依赖

- **Poppler（可选但推荐）**：`draft pdf-book`、`draft tech-proof` 及 PDF 转图/回读能力依赖 `pdftoppm`、`pdfinfo`、`pdftotext`。
  - Debian/Ubuntu：`sudo apt-get install poppler-utils`
  - Windows：安装 Poppler for Windows，并将包含 `pdftoppm.exe`、`pdfinfo.exe`、`pdftotext.exe` 的 `bin` 目录加入 `PATH`。
  - 未安装时相关命令会返回明确的阻断错误（`ChecksBlockedError` 或结构化失败信封），不会静默跳过校验。
- **LibreOffice / `officecli`（可选）**：缺失时旧格式转换/视觉 QA 会降级或跳过；OOXML 校验回退内建 `zipfile` + `defusedxml`。

## 安全与数据边界

- 原件目录 `01_originals/` 严格只读；导出与写入仅落在显式指定的输出路径或工作区私有目录。
- 设置与凭据使用私有权限（Linux `0700/0600`，Windows 私有 ACL）与静态加密；CLI 与日志不回显密钥或令牌。
- 出网请求经过 SSRF 防护与域名/IP 策略，默认禁止访问云元数据地址与私网段（标准私网/CGNAT 掩码常量用于安全拦截）。
- OOXML 文档解析前进行宏与解压炸弹清洗；正文与清单输出前执行占位符/内部编号/报价泄露检查。
- 人工确认、审批、锁门禁（退出码 `3`）必须由自然人完成；`deviation confirm` 等确认动作禁止由 Agent 或模型自签。
- 可选 `[postgres]` 使用 `psycopg`（LGPL-3.0-only）动态依赖，不 vendoring 进源码或 Wheel。

## 仓库与文档结构

```text
.
├── README.md                  # 本文件：v1.0.1 开源首页与快速上手
├── LICENSE                    # Apache License 2.0
├── THIRD_PARTY_NOTICES.md     # 第三方依赖许可与声明
├── pyproject.toml             # 构建、依赖、tw 入口与工具配置
├── uv.lock                    # 锁定依赖（全部来自公开 PyPI）
├── .github/workflows/         # 发布与镜像同步工作流（GitHub → Gitee）
├── packs/                     # 内置 Pack：bidding（招投标）与 general（通用）
├── skills/                    # 7 个发行 Skill（见 skills/README.md）
└── src/
    ├── core/                  # 领域内核、存储、解析、工作台服务、安全与审计
    └── interfaces/
        ├── cli/               # tw 命令行入口与命令实现
        ├── mcp/               # 可选 MCP 服务端
        └── api/               # FastAPI 服务端（API-only，无内置 Web 前端）
```

## 兼容性说明

- `tw` 是 v1.0.1 唯一主命令入口。
- 发行包名为 `tenderweave`，Wheel 文件名 `tenderweave-1.0.1-py3-none-any.whl`；环境变量统一使用 `TW_*` 前缀，Skill 目录统一使用 `tw-*` 命名。
- 本发行集不包含旧 Web 前端、Node Sidecar、内部评测语料与历史文档；`tw serve` 以 API-only 模式运行。

## 许可证

本项目采用 **Apache-2.0** 许可证（Apache License 2.0），详见 [`LICENSE`](LICENSE)。第三方依赖许可与声明见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。
