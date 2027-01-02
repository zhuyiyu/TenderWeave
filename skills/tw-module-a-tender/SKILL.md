---
name: tw-module-a-tender
description: "A 招标拆解与澄清：默认零 API 拆标、unread 补读、多源合并、补遗差异、自然人范围确认与依据回读；显式 --engine api 仅作可选批跑。"
---
# 模块 A：招标拆解与澄清（默认零 API）

## 核心原则

- 默认 `--engine agent`（零 API）：拆标与补遗由宿主完成 `tw work` 任务包，仅本机 `--root` 运行，不调外网模型、不写 `llm_invocation_logs`；`--engine api` 仅用户明确要求批跑时用。
- 正式 ID 归系统：宿主只交本片 `unit_id` 与逐字 `quote`，`REQ-xxx`、章节、时间线与锚点由后端生成，自填 `req_id` 拒收。
- 分级忠于原文：仅原文 ★ 或明确否决/废标措辞判 `star_disqualify`；▲/# 判 `triangle_key`；普通“须/应”不臆造星标；`must_extract=true` 禁止 `skipped`。
- 多源合并、有效版本与补遗覆盖、标准核验与澄清清单读 [依据与澄清](references/basis-and-clarification.md)。

## 1. 建项、识别与拆标

```bash
tw --root ./ws --json --engine agent tender intake --dir ./招标资料目录
tw --root ./ws --json --engine agent work prepare -p PRJ-X -l LOT-01 --kind tender.extract --file ./招标文件.docx --parts 6
tw --root ./ws --json --engine agent work apply -p PRJ-X -l LOT-01 --input ./result-P1.json
tw --root ./ws --json --dry-run --engine agent work finish -p PRJ-X -l LOT-01 --run <run>
tw --root ./ws --json --engine agent work finish -p PRJ-X -l LOT-01 --run <run>
```

- `tender intake` 剔除投标稿/BID、0 字节空文件与同名多稿歧义（先问用户）；也可先 `work prepare --kind tender.map` 做章节分类。逐片读 `packet` 与 `instructions_zh`，续领用 `work prepare --run`，`work status` 查进度。
- 结果顶层按 `result_template` 平铺 `schema=tw.result/1`、`kind/run/part/epoch/input_digest` 及 `requirements[{local_id,unit_ids,quote,domain,importance_level,owner,material_kind,product_group}]`、`skipped[{unit_id,reason}]`、`unread[unit_id]`、`timeline[{field,value,source,quote}]`（`field` 取五个时间字段，见任务包）。`unit_ids` 取本片 `sources.id`，`quote` 须原文子串，`req_id` 后端生成。
- 三类 `unit_id` 互斥并覆盖 `targets`；`work apply --input -` 支持 stdin，勿再套 `packet` 键。`material_kind` 仅取 `brochure`/`test_report`/`qualification_cert`/`manufacturer_auth`/`service_commitment`/`bom_config`/`case_study`/`staff_cert`/`solution_doc`/`commercial_quote`/`other`/`none`（或留空，禁中文词）。
- 漏片、错引 `unit_id`、伪造 `quote`、跳过 `must_extract` 均拒收；`finish`/`status` 回读 `chapters` 与 `next_actions`。
- **多源附件防覆盖**：主件拆解后，分立新增附件须用 `tw --root ./ws --json --engine agent work prepare -p PRJ-X -l LOT-01 --kind tender.extract --file ./附件.docx --merge-mode merge`（默认 `replace` 整版替换主文）；整版替换或补遗另走对应流程。全局选项写在子命令之前。

## 2. 扫描不可读页 `unread` 与补读恢复

- 无文字层扫描页作为 `unread_expected=true` 目标单列，其 `unit_id` 放 `unread`（不得假装已读，文字块也不得冒充扫描）。
- 彩页/规格书兜底：先本地文字层提取（`pdftotext`/PyMuPDF），仍为空再转图逐页看图；参数分 **已载明 / 部分支持 / 待补 / 未读成功**，未读成功不得当已证或缺证。
- `finish` 发布已读条款并单列 `unread_gaps` 与 `coverage_state="partial_unread"`；`tender view` 的 `coverage_summary.unread_pages` 与 `tender warnings --state open` 同列缺口。
- 补可读副本后生成补读包（`targets` 为补读文本片，`prior_unread` 为原缺口；`unread` 仅填补读后仍未读到的原缺口 id）：

```bash
tw --root ./ws --json --engine agent work prepare -p PRJ-X -l LOT-01 --kind tender.extract --supplement-run <原run> --file ./可读副本.docx
tw --root ./ws --json --engine agent work finish -p PRJ-X -l LOT-01 --run <补读run>   # 先逐片 work apply
```

补读 `finish` 只追加新条款（不覆盖现行），已恢复警告闭环为 `included`，`open_unread_count` 与 `unread_pages` 归零。

## 3. 依据回读与自然人范围确认

```bash
tw --root ./ws --json --engine agent tender view -p PRJ-X -l LOT-01
tw --root ./ws --json --engine agent tender confirm-scope -p PRJ-X -l LOT-01 --scope all --table-kind both --confirmed-by "<真实确认人>"
tw --root ./ws --json --engine agent tender confirm-scope -p PRJ-X -l LOT-01 --status --confirmation-id <SCF-xxx>
```

`confirm-scope` 绑定 `baseline_revision`、`requirement_digest`/`req_revs`，返回 `scope_credential` 与 `basis`；`--status` 回读 `valid/status/reopened_scope`。缺 `--confirmed-by` 或填 `local_user` 报 `CONFIRMATION_REQUIRED`（退出码 3）；禁代签，确认人由用户提供。空基线报 `EMPTY_TENDER_BASIS`（2）；基线变化后旧凭证变 `stale` 须重确认。

## 4. 补遗 `tender.addendum`

```bash
tw --root ./ws --json --engine agent work prepare -p PRJ-X -l LOT-01 --kind tender.addendum --file ./补遗01.docx
tw --root ./ws --json --engine agent work finish -p PRJ-X -l LOT-01 --run <addendum_run>
tw --root ./ws --json --engine agent tender addendum-apply -p PRJ-X -l LOT-01 --addendum <ADD-xxx> --confirmed-by "<真实确认人>"
```

- 逐片 apply 后 finish；未受影响片自动写复用收据（`reused_part_ids`），只派发 `rework_part_ids`。`diff` 项为 `{unit_id,old_req,change_kind,quote,affected_ids}`：`change_kind` 取 `add/modify/revoke/clarify/conflict`，`old_req` 须为现行 `REQ-xxx`（`add` 为 `null`），`quote` 为补遗原文；非 diff 放 `skipped`，全集覆盖 `targets`；错引或伪造拒收。
- `finish` 只产 `candidate`，不改现行条款、不推基线；`addendum-apply` 在 agent 模式要求 `--confirmed-by` 自然人（未确认退出码 3 零写入），确认后应用差异/时间线、推基线并重开受影响范围；`addendum-show` 回读候选，可用 `--target` 或 `--timeline-field` 局部生效。

## 5. 显式 `--engine api` 与排错红线

- `tender ingest`、`tender extract-chapter`、`tender resume` 等未列白名单命令在 agent 模式返回 `AGENT_COMMAND_UNSUPPORTED`（退出码 2）；仅用户明确要求批跑时加 `--engine api`（详见 `tender ingest --help`）。
- 条款纠正 `tender patch`（`modify`/`add`/`split`/`merge`）与离线查证 `tender compare-external`（只读本地 JSON）在 agent 模式可本地执行；结构动作返回 `diff`、失效下游与 `answers_written=0`，须重确认后才可写偏离应答；偏离表 `template-show`/`frame`/`export-xlsx` 不隐式调视觉模型。
- 退出码：`2` 参数/契约/漏片或过期；`3` 需自然人确认；`4` 内部/任务异常；`5/6` 质量告警或冲突待核（查 `anomalies`/`coverage_summary`/`warnings`），不盲目重跑。
- 红线：禁止伪造引文/锚点、改动 `01_originals/`、跨标包复用 `run`、未读页冒充已读、未确认补遗改基线。
