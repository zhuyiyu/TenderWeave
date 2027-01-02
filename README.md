# TenderWeave（织标）

干招投标最容易熬夜又最容易翻车的，往往不是方案写不出来，而是**漏看一条星号条款、偏离表和厂家彩页对不上、临交标前才发现承诺函缺了一页**。

**TenderWeave（织标）**是一套开源的 **AI 投标协作工具包**（Skill + `tw` 命令行，v1.3.0）。它不替你瞎编标书，也不做花哨的大屏，而是把你平时办标的规矩拆成一套可核查的流程，直接挂进你正在用的 AI 助手（Hermes、OpenCode、Claude Code 等）里。所有项目资料都留在你自己的电脑或内网目录里，关键拍板一律等你本人点头。

> 当前发行版是 **Skill + CLI 最小发行集**（Apache-2.0），不含旧版 Web 前端和额外中间件，装好就能配合 AI 助手开工。
>
> **关于模型 API 的说明（v1.3.0）**：默认 `--engine agent` 是零 API 模式，**不需要**配置 `TW_MODEL_API_KEY`；由你的宿主 Agent（Hermes、OpenCode、Claude Code、WorkBuddy 等）分片接管 `tw work` 任务包，即可跑通招标拆解、原厂备料、偏离表、分章撰写与独立复审全 5 大模块，全程不调用模型、视觉、嵌入或远程解析，也不新增 `llm_invocation_logs`。只有明确需要后台模型批跑时，才在子命令前显式加 `--engine api`（见文末折叠块）。

---

## 日常办标：人和 AI 怎么配合？

拿到一份招标文件后，整个过程按这条线走，每一关都能回查来源：

```text
1. 丢给招标文件  ──→  2. AI 全面拆标  ──→  3. 你确认范围与红线
                                               │
                                               ▼
5. 独立盲审体检  ←──  4. 分模块出偏离表 / 备料清单 / 应答正文 / 证明材料合册
```

- **AI 干苦力**：读招标文件、列条款清单、拉九维备料清单、起草偏离表和应答初稿、打包无框合册和举证材料。
- **你掌方向**：碰到需要拍板的事项（比如招标范围确认、偏离表最终口径、审批锁定、正式导出），工具会自动停下来等你本人确认，AI 不会自作主张代你签字或跳过。
- **写完再换个「冷眼睛」审**：做标书审核时，建议单独开一个**没参与过写作的只读子代理**去做盲审，只看招标原件和你的成稿，避免自己写自己改、越看越漏。

---

## 最省事用法：交给你的 AI 助手一键装好

如果你已经在用 Hermes、OpenCode 或 Claude Code，不用自己一行行敲命令。把下面这段话直接复制发给它，它会按顺序帮你装好、配好并自检；缺什么也会停下来直接告诉你：

```text
请帮我安装和配置 TenderWeave（织标）v1.3.0。按下面顺序做，每一步做完简短汇报结果：

1. 检查环境：看当前是什么系统（Linux / macOS / Windows），确认 Python >= 3.12、有没有 uv 或 pip，以及有没有装 PDF 工具 Poppler（pdftoppm、pdfinfo、pdftotext）。
2. 独立安装：新建一个独立的虚拟环境（推荐 .venv），不要装到系统全局 Python。如果当前目录有 tenderweave-1.3.0-py3-none-any.whl 就直接装它；没有的话，去 GitHub Releases（https://github.com/zhuyiyu/TenderWeave/releases）或国内 Gitee 镜像（https://gitee.com/xian-yi/TenderWeave/releases）下载最新安装包再装。
3. 挂上技能：从安装好的 site-packages/skills/ 或发行包 skills/ 里，把 tw-cli、tw-module-a-tender、tw-module-b-vendors、tw-module-c-deviation、tw-module-d-drafting、tw-module-e-review 和可选的 tw-mcp 复制到你自己的 Skills 目录，保留 SKILL.md 和 references/ 目录结构。
4. 初始化工作区：建一个默认项目目录（比如 ./projects），配置 TW_WORKSPACE_ROOT。v1.3.0 默认零 API，由宿主 Agent 分片接管 `tw work` 任务包即可跑通全 5 大模块，不需要配置模型 Key；只有我明确要用 `--engine api` 后台模型批跑时，才按需设置 TW_MODEL_BASE_URL、TW_MODEL_API_KEY、TW_MODEL_MAIN；如果我要用 OCR 识图，再配 TW_OCR_DOCLING_URL 或 TW_OCR_VISION_URL。不要把 API Key 写进仓库、技能文件或日志里。
5. 自检：在虚拟环境里运行 tw --version 和 tw --root <工作区目录> --json pack list，确认版本号正确，并且能看到 bidding 和 general 两个内置模板包。
6. 缺东西就停：默认零 API 模式只需要 Python 3.12+、uv/pip 和 Poppler，缺这些（或只有我明确要开 OCR 识图 / `--engine api` 后台批跑时缺对应 OCR 地址或模型 API 配置）别硬装也别猜，直接告诉我「缺什么、会影响哪些功能、下一步怎么补」，等我补完再继续。
```

---

## 5 大核心模块，分别能帮你干什么？

安装包里自带 **7 个 Skill**（放在 `skills/` 与安装后的 `site-packages/skills/` 里），对应日常办标的 5 个环节加 2 个接入说明：

| Skill 名称 | 业务里用来干嘛 |
| --- | --- |
| `tw-module-a-tender` | **A. 拆招标文件与澄清**：收到招标文件先认清楚类型和标包，逐条拆出商务与技术要求，等你核对确认范围；有补遗文件或需要查证的外部口径，也能跟着对照更新。多源合并、补遗覆盖与标准核验按需读 `references/` 参考。 |
| `tw-module-b-vendors` | **B. 厂商选型与原厂备料**：按九个维度查漏，对照多方参数，整理原厂分工与备料批次，守住对外沟通函件的边界。选型证据、配单来料与接入前提按需读 `references/` 参考。 |
| `tw-module-c-deviation` | **C. 偏离表与点对点应答**：先确认口径再生成底稿，按红黑档标清差异，尽量少改原话；后补的材料可以回填，你自己手改过的内容会被锁住，不会被 AI 覆盖。写答与重复条款定位按需读 `references/` 参考。 |
| `tw-module-d-drafting` | **D. 分章撰写与证明材料**：先定大纲再分章写，模板话术和项目真实参数分开管理；支持无框合册、红框标注举证页和局部小改。中文文风、章节规划、Word 排版、报价核算与进度排期按需读 `references/` 参考。 |
| `tw-module-e-review` | **E. 投标体检与独立复审**：交标前做针对性审查和取证。**建议派一个独立、只读、没有写作记忆的子代理来盲审**，逐条核对并记录处理结果，直到问题清零。否决评分、证据核验、主体与两稿范围差异按需读 `references/` 参考。 |
| `tw-cli` | **命令行总手册**：教 AI 助手怎么正确调用 `tw` 命令、默认零 API 任务包与评分/复审入口，按「先预演 → 再写入 → 后复核」的节奏干活，碰到需要人工确认的地方立刻停下。 |
| `tw-mcp` | **MCP 接入说明（可选）**：给只支持 MCP 协议的客户端用，说明能调哪些工具、参数边界和报错怎么处理。 |

把这些 Skill 复制到你的 AI 助手对应的 Skills 目录（保持 `SKILL.md` 和 `references/` 结构不变），先读入口 `SKILL.md`，再按触发链接加载对应的 `references/` 按需参考，重开一次对话就能直接用。

---

## 手动安装（含国内镜像）

### 前置条件

- **Python**：3.12 及以上
- **系统**：Linux（x86_64）或原生 Windows 10/11（x86_64），普通用户本地目录即可运行
- **存储**：自带 SQLite 和本地文件夹，不用额外装 Redis、消息队列或数据库服务
- **Poppler（推荐）**：PDF 转图片、合册和回读需要它，没有时相关命令会直接提示缺工具，不会悄悄跳过
  - Ubuntu / Debian：`sudo apt-get install poppler-utils`
  - Windows：安装 Poppler for Windows，把包含 `pdftoppm.exe`、`pdfinfo.exe`、`pdftotext.exe` 的 `bin` 目录加进 `PATH`
- **LibreOffice / `officecli`（可选）**：用于旧版文档转换和视觉检查；不装也能跑基础文档校验

### 安装 `tenderweave`

先去下面任一地址下载 `tenderweave-1.3.0-py3-none-any.whl`：

- GitHub Releases：<https://github.com/zhuyiyu/TenderWeave/releases>
- Gitee Releases（国内镜像）：<https://gitee.com/xian-yi/TenderWeave/releases>

然后建个干净的虚拟环境装上：

```bash
# Linux / macOS
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install ./tenderweave-1.3.0-py3-none-any.whl
```

```powershell
# Windows PowerShell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install .\tenderweave-1.3.0-py3-none-any.whl
```

如果是从源码安装：

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install .
```

### 装完验一下

```bash
tw --version
tw --root ./projects --json pack list
```

正常会打印 `织标工作台 · TenderWeave 1.3.0`，并列出 `bidding`（招投标）和 `general`（通用）两个内置模板包。

### 建个示例项目试试手

下面命令只在本地 `./projects` 目录里跑，不会连任何外部服务：

```bash
# 新建示例项目和标包
tw --root ./projects --json project create "示例项目" \
  --project-id PRJ-DEMO --lot LOT-01 --lot-name "第一标包"

# 看一眼项目状态和工作台概览
tw --root ./projects --json project show -p PRJ-DEMO -l LOT-01
tw --root ./projects --json workbench dashboard --limit 20

# 看当前配置（不会打印密钥）
tw --root ./projects --json settings show
```

---

## 进阶配置（可选后台批跑、服务模式与企业扩展）

平时直接让 AI 助手调本地 `--root` 目录就行。需要时再展开下面几项：


<details>
<summary>本地 / 远程服务与可选 MCP 接入</summary>

- **本地单机（默认推荐）**：`tw --root <目录> --json <命令>`，适合个人办标、自动化脚本和隔离测试。
- **API 服务模式**：`TW_WORKSPACE_ROOT=./projects tw serve --host 127.0.0.1 --port 8000`。当前发行集不含 Web 前端，根路径返回 API 状态信息，配好令牌后可访问 `/docs`。
- **远程客户端模式**：`tw --server http://127.0.0.1:8000 --json <命令>`，令牌用 `TW_API_TOKEN` 或 `--token-file <受保护文件>` 传入；涉及人工审批、覆盖或正式导出时，先跑 `tw auth login-session` 建立本人会话。
- **可选 MCP**：本地调用跑 `tw mcp`；服务端设 `TW_ENABLE_MCP=1` 后可通过 `/mcp` 提供 MCP 接口（需配合鉴权使用，只是可选入口，不影响 `tw` 命令行记录）。
- **查看可执行动作清单**：`tw --root ./projects --json actions manifest`。

</details>

<details>
<summary>可选企业扩展与目录结构</summary>

如果团队部署需要外部数据库、对象存储或单点登录，可以按需加装：

```bash
python -m pip install ".[postgres]"   # PostgreSQL 存储（动态依赖 psycopg，LGPL-3.0-only）
python -m pip install ".[s3]"         # S3 / MinIO 对象存储
python -m pip install ".[oidc]"       # OIDC 统一登录
```

仓库目录一览：

```text
.
├── README.md                  # 本文件
├── LICENSE                    # Apache License 2.0
├── THIRD_PARTY_NOTICES.md     # 第三方依赖许可与声明
├── pyproject.toml             # 构建、依赖与 tw 命令入口
├── uv.lock                    # 依赖锁文件（全部来自公开 PyPI）
├── packs/                     # 内置模板包：bidding 与 general
├── skills/                    # 7 个随包 Skill
└── src/
    ├── core/                  # 业务核心、存储、文档解析、安全与审计
    └── interfaces/
        ├── cli/               # tw 命令行入口
        ├── mcp/               # 可选 MCP 接入
        └── api/               # API 服务（不含 Web 前端）
```

</details>

<details>
<summary>可选后台批跑模式（--engine api）与模型/OCR 环境变量</summary>

默认 `--engine agent` 零 API 模式不需要任何模型 Key；只有你明确要用原模型后台批跑时，才在子命令前显式加 `--engine api`，并配置 OpenAI 兼容模型接口：

```bash
export TW_MODEL_BASE_URL="http://127.0.0.1:3425/v1"   # OpenAI 兼容接口地址
export TW_MODEL_API_KEY="<your-api-key>"              # 放环境变量或受保护文件里，别提交到仓库
export TW_MODEL_MAIN="<model-id>"                     # 主模型；也可按需要配 FAST/EXTRACT/DRAFT/REVIEW 等槽位
tw --root ./projects --json --engine api tender ingest -p PRJ-X -l LOT-01 --file ./招标文件.docx --kind procurement --wait
```

未配置模型时 `--engine api` 会明确报错提醒，不会用死模板冒充 AI 输出；默认零 API 模式下即使预置了 `TW_MODEL_*` 环境变量也不会发起模型或外网请求。Windows PowerShell 用 `$env:TW_MODEL_BASE_URL = "..."` 这种写法。

OCR 视觉识别默认关闭，需要时先在设置里明确开启，再配 `TW_OCR_DOCLING_URL` 或 `TW_OCR_VISION_URL`（`ocr.mode` 支持 `disabled`、`docling_http`、`vision_model`）。

</details>

---

## 安全与数据边界

- **原件只读**：放进 `01_originals/` 的招标原件和参考件默认只读，导出文件只写到你指定的目录。
- **本地权限与防泄露**：工作区和配置默认用当前用户私有权限（Linux `0700` / `0600`，Windows 私有 ACL）；命令行和日志不打印 API Key 或令牌。输出正文和清单前，会先筛一遍占位符、内部编号和报价信息。
- **文档与联网防护**：解析 Office 文档前会先做宏和异常压缩包检查；对外请求默认拦截内网地址和云元数据地址，防止误连。
- **关键动作不越权**：招标范围确认、偏离表锁定（例如 `deviation confirm`）、审批与正式导出必须由人确认，AI 不能自己签字通过。不要把 Token、API Key、密码或个人本地绝对路径写进 Skill 文件或提示词里。
- **名称说明**：`tw` 是 v1.3.0 唯一的命令行入口，安装包名为 `tenderweave`（`tenderweave-1.3.0-py3-none-any.whl`），环境变量统一以 `TW_` 开头。

---

## 许可证

本项目采用 **Apache-2.0** 许可证，详见 [`LICENSE`](LICENSE)。第三方依赖的许可与声明见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。
