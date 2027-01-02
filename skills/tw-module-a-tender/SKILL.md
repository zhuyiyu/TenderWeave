---
name: tw-module-a-tender
description: "A 招标拆解与澄清：默认零 API（tw --engine agent）拆标、unread 缺口补读恢复、补遗差异、自然人范围确认、时间线与依据回读；显式 --engine api 仅作可选批跑。"
---
# 模块 A：招标拆解与澄清（默认零 API · Agent-First）

## 核心原则

- **默认零 API**：默认引擎为 `--engine agent`。拆标与补遗**不再默认走 `tender ingest` 模型批跑**，而由宿主完成 `tw work` 任务包；`--engine api` 仅在用户明确要求模型批跑时使用。
- **本地 `--root` 执行**：零 API 模式只在本机 `--root` 运行，不调远程服务端点、不发外网模型请求、不写 `llm_invocation_logs`。
- **正式 ID 归系统**：宿主只交本片局部 `unit_id` 与逐字 `quote`；正式 `REQ-xxx`、章节、时间线与锚点由后端 `normalize`/`publish` 生成，宿主填 `req_id` 必拒收。
- **分级忠于原文**：仅原文 ★ 或明确否决/废标措辞判 `star_disqualify`；▲/# 判 `triangle_key`；普通“须/应”不臆造星标。`must_extract=true` 源块禁止 `skipped`。

## 1. 建项与只读识别（0 模型）

```bash
tw --root ./ws --json --engine agent project create "项目名" --project-id PRJ-X --lot LOT-01
tw --root ./ws --json --engine agent tender intake --dir ./招标资料目录
```
`intake` 剔除投标稿/BID、0 字节空文件与同名多稿歧义（先问用户）；也可先 `work prepare --kind tender.map` 做零 API 章节分类。

## 2. 零 API 拆标（`tender.extract` 循环）

1. **发包**（`--parts N` 或 `--units-per-part M`；`--dry-run` 预演零写入）：
```bash
tw --root ./ws --json --engine agent work prepare -p PRJ-X -l LOT-01 --kind tender.extract --file ./招标文件.docx --parts 6
```
2. **逐片推理与交片**（跨进程可续）：读 `packet`与 `instructions_zh`；用 `work status` 查进度，`work prepare --run <run>` 领下一片（有摘要校验）。结果 JSON 带 `schema=tw.result/1`、`kind/run/part/epoch/input_digest`（与包一致）及：
   - `requirements[{local_id,unit_ids,quote,domain,importance_level,owner,material_kind,product_group}]`（`unit_ids` 仅取本片 `sources.id`，`quote` 须源块原文子串）；
   - `skipped[{unit_id,reason}]`、`unread[unit_id]`、`timeline[{field,value,source,quote}]`（`field` 取 `clarification_deadline/bid_deadline/submission_mode/presentation_required/bid_validity_days`）。
   三类 `unit_id` 互斥且并集等于 `targets`。`work apply --input -` 支持从 stdin 读 JSON。
```bash
tw --root ./ws --json --engine agent work status -p PRJ-X -l LOT-01 --run <run>
tw --root ./ws --json --engine agent work apply -p PRJ-X -l LOT-01 --input ./result-P1.json
```
3. **预演与发布**：
```bash
tw --root ./ws --json --engine agent work finish -p PRJ-X -l LOT-01 --run <run> --dry-run
tw --root ./ws --json --engine agent work finish -p PRJ-X -l LOT-01 --run <run>
```
漏片、错引 `unit_id`、伪造 `quote`、跳过 `must_extract` 均拒收不发布；`finish`/`status` 回读 `chapters` 与 `next_actions`。
首轮速查：`work prepare` 回执里的 `packet` 是任务包本体（也可直接读 `packet_path`），提交 `work apply` 的 JSON 顶层按 `packet.result_template` 平铺 `schema`/`kind`/`run`/`part`/`epoch`/`input_digest` + `requirements[]`（每项 `local_id`/`unit_ids`/`quote`/`domain`/`importance_level`/`owner`/`material_kind`/`product_group`）、`skipped[]`、`unread[]`、`timeline[]`，不要再套一层 `packet` 键；`material_kind` 仅取 `brochure`/`test_report`/`qualification_cert`/`authorization_letter`/`service_commitment`/`bom_config`/`case_study`/`staff_cert`/`solution_doc`/`commercial_quote`/`other`/`none`（或留空，禁止填中文词）；全局 `--root`/`--json`/`--dry-run`/`--engine agent` 必须放在子命令之前（如 `tw --root ./ws --json --dry-run --engine agent work finish -p PRJ-X -l LOT-01 --run <run>`）。

## 3. 扫描不可读页 `unread` 与补可读副本恢复

- 无文字层扫描页作为 `unread_expected=true` 目标单列，其 `unit_id` 放 `unread`（不得假装已读，文字块也不得冒充扫描标 `unread`）。
- **彩页/规格书读取兜底**：读取 PDF 彩页或规格书若遇 OCR 提示或常规读取失败，必须先尝试本地文字层提取（`pdftotext` / PyMuPDF 逐页取文本），仍为空再转图片逐页看图；严禁把本身有文字层的彩页直接当成“无文字层扫描件”。每项参数须明确区分 **已载明**（原文逐字可见并给页码/引文）/ **部分支持**（只覆盖部分指标）/ **待补**（有线索但缺原文或证据）/ **未读成功**（工具确实无法读取），不得把未读成功写成已证或缺证。
- `finish` 发布已读条款并单列 `unread_gaps` 与 `coverage_state="partial_unread"`；`tender view` 的 `coverage_summary.unread_pages` 与 `tender warnings --state open` 同步列出缺口页。
- **恢复**：补可读副本后生成补读包（`targets` 为补读文本片，`prior_unread` 为原缺口；`unread` 仅填补读后仍未读到的原缺口 id）：
```bash
tw --root ./ws --json --engine agent work prepare -p PRJ-X -l LOT-01 --kind tender.extract --supplement-run <原run> --file ./可读副本.docx
tw --root ./ws --json --engine agent work finish -p PRJ-X -l LOT-01 --run <补读run>   # 先逐片 work apply 后执行
```
补读 `finish` 只追加未存在的新条款（不覆盖现行条款），已恢复警告自动闭环为 `included`，`open_unread_count` 与 `unread_pages` 归零。

## 4. 依据回读与自然人范围确认（`confirm-scope`）

```bash
tw --root ./ws --json --engine agent tender view -p PRJ-X -l LOT-01
tw --root ./ws --json --engine agent tender timeline -p PRJ-X -l LOT-01
tw --root ./ws --json --engine agent tender warnings -p PRJ-X -l LOT-01 --state open
tw --root ./ws --json --engine agent tender confirm-scope -p PRJ-X -l LOT-01 --scope all --table-kind both --confirmed-by 张工
tw --root ./ws --json --engine agent tender confirm-scope -p PRJ-X -l LOT-01 --status --confirmation-id <SCF-xxx>
```
`confirm-scope` 绑定 `baseline_revision` 与 `requirement_digest`/`req_revs`，返回 `scope_credential` 与 `basis`；`--status` 纯回读 `valid/status/reopened_scope`（`--confirmation-id` 核对凭证）。缺 `--confirmed-by` 或用默认 `local_user` 报 `CONFIRMATION_REQUIRED`（退出码 3）；空基线报 `EMPTY_TENDER_BASIS`（2）；条款/补遗变更推进基线后旧凭证变 `stale` 须重确认（偏离表四项确认 `deviation confirm` 另算）。

## 5. 补遗（`tender.addendum`）：只重做受影响片 → 人看 → 人确认应用

```bash
tw --root ./ws --json --engine agent work prepare -p PRJ-X -l LOT-01 --kind tender.addendum --file ./补遗01.docx
# 未受影响片段自动写复用收据（reused_part_ids），只派发 rework_part_ids；逐片提交后发布候选：
tw --root ./ws --json --engine agent work apply -p PRJ-X -l LOT-01 --input ./add-P1.json
tw --root ./ws --json --engine agent work finish -p PRJ-X -l LOT-01 --run <addendum_run>
tw --root ./ws --json --engine agent tender addendum-show -p PRJ-X -l LOT-01 --addendum <ADD-xxx>
tw --root ./ws --json --engine agent tender addendum-apply -p PRJ-X -l LOT-01 --addendum <ADD-xxx> --confirmed-by 张工
```
- `diff` 项为 `{unit_id,old_req,change_kind,quote,affected_ids}`：`change_kind` 取 `add/modify/revoke/clarify/conflict`，`old_req/affected_ids` 须为现行真实 `REQ-xxx`（`add` 的 `old_req` 为 `null`），`quote` 为补遗原文；非 diff 单元放 `skipped`，全集覆盖 `targets`。错引 `unit_id/old_req` 或伪造 `quote` 必拒收。
- `finish` 只产 `candidate` 候选，不改现行条款、不推基线；`addendum-apply` 在 agent 模式强制要求 `--confirmed-by` 自然人（未确认退出码 3 零写入），确认后应用差异/生效时间线并推基线、重开范围确认（结构变化按规则重开受影响范围）。可用 `--target AIC-001` 或 `--timeline-field bid_deadline` 局部生效。

## 6. 偏离表查看/导出绝不隐式视觉推理

```bash
tw --root ./ws --json --engine agent deviation template-show -p PRJ-X -l LOT-01
tw --root ./ws --json --engine agent deviation frame -p PRJ-X -l LOT-01 --kind all
tw --root ./ws --json --engine agent deviation export-xlsx -p PRJ-X -l LOT-01 --out ./偏离表.xlsx --overwrite
```
`template-show`/`export-xlsx` 结构识别（`docx_direct`）优先，未命中也不调视觉模型，返回 `default_fallback` 与 `agent_guidance_zh`/`next_actions`（补 Word 模板或显式 `--engine api`）。`frame` 默认空底稿模式 0 模型；写应答类命令仍须自然人四项确认。

## 7. 显式 `--engine api` 与排错红线

- `tender ingest`、`tender extract-chapter`、`tender resume` 等未列零 API 白名单的命令，在 agent 模式返回 `AGENT_COMMAND_UNSUPPORTED`（退出码 2）并附指引，绝不偷跑。仅当用户明确要求模型批跑时加 `--engine api`（如 `tw --root ./ws --json --engine api tender ingest -p PRJ-X -l LOT-01 --file ./招标文件.docx --kind procurement --wait`）。
- 条款人工纠正 `tender patch`（`--action modify` 改字段；`add` 用 `--quote` 按原文定位补漏项；`split` 用 `--req-id` + `--items-json`；`merge` 用逗号分隔 `--req-id` + `--quote`）与离线查证 `tender compare-external`（只读本地 JSON 事实包，不联网）均可在默认 agent 模式本地执行；结构动作返回 `diff`、失效下游与 `answers_written=0`，须重确认后才可写偏离应答。
- 退出码：`2` 参数/契约/漏片或过期；`3` 需自然人确认；`4` 内部/任务异常；`5`/`6` 质量门禁告警或冲突待核（查 `anomalies`、`coverage_summary`、`warnings`），不要盲目重跑。
- 红线：禁止伪造引文/锚点、改动 `01_originals/`、跨标包复用 `run`、未读页冒充已读、未确认补遗改基线。
