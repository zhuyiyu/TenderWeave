---
name: tw-module-c-deviation
description: "C 技术、商务偏离表与点对点应答：四项合并确认、红黑底稿与缺证纪律、最小改字逐条/表末汇答、补料回灌与手改锁。"
---
# 模块 C：技术、商务偏离表与点对点应答

## 输入

- 招标有效版本、原件偏离表位置/表样、技术或商务范围、应答口径；已有确认记录（绑定项目、标段、依据版本与条款范围）。
- 新增证明、厂商回稿、手改偏离表或人工答案；需明确只查不改还是生成/更新/导出。
- 点对点应答：选定条款/行段、应答主体、已确认口径；正文逐条或允许的表末汇答方式。

## 询问样例

- “填写前请一次确认四项：原格式（沿用原表/补模板/重建样式）、表种（技术/商务/两份/统一表）、范围（全选或指定章节/行）、口径（按无偏离起草或按实际填写）——未答的只追问缺项。”
- “原表有合并单元格/样行，能还原的部分是这些，不可还原的部分是否确认重建样式？”
- “你排除了某项硬性要求，存在废标风险；确认排除还是保留？”
- “正文逐条还是表末汇答？若招标强制逐行而你要汇答，存在冲突，是否改为逐行？”
- “应答主体用投标方还是招标方有歧义，我先示范一条，请确认后再批量替换。”

## 执行命令

默认零 API（`--engine agent` 默认开启：宿主 Agent 自身推理、全程零外网请求、不读模型槽位、不写 `llm_invocation_logs`）。标准闭环：**四项合问并具名确认 → `deviation.rows` 分批行包起草 → 手改/补料（`import-edited`/`sync-vendors`）→ `export-xlsx`/`verify` 回读主表；原厂表差异用 `deviation.vendor_diff`；选章逐字改字用 `deviation.p2p` 或 `draft p2p`**。仅当用户明确要求模型批跑时才在子命令前显式加 `--engine api`（默认 agent 模式下 `deviation draft` 被拦截报 `AGENT_COMMAND_UNSUPPORTED` 退出 2，绝不自动切模型 API）。

### 1. 四项合问与具名确认（防未确认写入）

- 开始起草前一次合问缺项（已答项不重复追问）：原格式 `--template-mode`（`reuse_original`/`supply_template`/`rebuild`）、表种 `--table-kind`（`technical`/`commercial`/`both`/`unified`）、范围 `--scope`（`all` 或逗号分隔条款/章节范围）、口径 `--caliber`（`zero_deviation_draft` 按无偏离底稿起草 / `actual_fill` 按实际填写）。
- `reuse_original` 仅限已识别原表模板（先 `template-show`）；未识别用 `supply_template`/`rebuild`。空有效条款基线不可确认 `scope=all`。；未完成四项确认、确认过期（基线/条款版本变化）、空依据或请求超出确认范围时，`deviation.rows` 的 `work prepare`/`apply`/`finish` 一律报 `CONFIRMATION_REQUIRED`（**退出码 3**，含 `four_items`/`confirmation_preview` 与重开范围）且**零写答**；必须补做确认，禁止绕过或伪造确认人（拒绝空确认人或 `agent/llm/auto`，确认显示名可写“张工”，绑定受信 `operator`）。
- 可选预建空底稿框：`tw --root ./projects --json deviation frame -p PRJ-X -l LOT-01 --kind all`（0 行返回 `quality_gate=warn`）；`deviation.rows` 也能直接为未建框的在范围条款建行，不强制先 `frame`。
- **工作稿不因模板/具名卡住**：当用户已确认条款清单与应答口径并要求生成偏离表工作稿（`--profile working`）时，若招标文件未提供专用偏离表模板或用户未提供具名确认人，应**直接按内置标准工作稿格式写入应答并导出工作稿**（`--template-mode rebuild`；确认人可记为“用户确认（待正式签批）”，在交付回复中顺带提示如需套用专用模板可后续补传），严禁为了追问模板格式或具名确认人而卡住不交付工作稿；仅正式交标稿（`--profile formal`）才必须要求具名签批且全项核验无红字。

```bash
tw --root ./projects --json deviation template-show -p PRJ-X -l LOT-01 --domain technical
tw --root ./projects --json deviation confirm -p PRJ-X -l LOT-01 --template-mode supply_template --table-kind both --scope all --caliber zero_deviation_draft --confirmed-by 张工
tw --root ./projects --json deviation list -p PRJ-X -l LOT-01 --kind technical
```

确认绑定项目、标段、`baseline_revision`、条款 `req_revs`、表种、范围与口径；补遗或拆标变化后旧确认变 `stale`（`deviation confirm` 的 `next_actions` 指向 `tw work prepare --kind deviation.rows`），只重开受影响条款重新确认。

### 2. 默认零 API 分批行包 `deviation.rows`（★→▲→评分→普通）

```bash
tw --root ./projects --json work prepare -p PRJ-X -l LOT-01 --kind deviation.rows --units-per-part 12
tw --root ./projects --json work apply -p PRJ-X -l LOT-01 --input ./part_p1.json
tw --root ./projects --json work prepare -p PRJ-X -l LOT-01 --run R-XXXX
# …逐片 prepare/apply 直至 remaining_part_ids 为空…
tw --root ./projects --json work finish -p PRJ-X -l LOT-01 --run R-XXXX
tw --root ./projects --json work status -p PRJ-X -l LOT-01 --run R-XXXX
```

- **批次与目标**：按 ★、▲、评分、普通优先级排序分包（默认每片 12 行，`--units-per-part`/`--parts` 可调）。已有偏离行用真实 `row_id` 作 `target.id`（一项多行各自独立 `row_id` 不互相覆盖），未建框条款用 `NEW-<req_id>` 在发布时创建新行；包内 `sources` 含原文 `text`、约束 `constraints`（型号/数值单位比较项）、本条款可用 `evidence_ids` 与 `vendor_evidence`（EVD 摘要）、`current_response`/`current_flag`、四项确认参数和 `human_locked` 状态。
- **提交契约**：`result.items` 必须逐行覆盖本片全部 `targets`，**禁止 `skipped`/`unread`**（缺证就交 `pending_evidence` 并写 `gap`，不能漏行）。每项为 `{target, flag, response, evidence_ids, gap}`（可选 `caliber`、`actual_fill`）。`flag` 只用 `none`/`positive`/`negative`/`pending_evidence`（正偏离不冒充无偏离，不与 `--status` 混传）。
- **红黑与交叉核对**：核对 `target/flag/response/evidence_ids/gap` 与条款数字、单位、比较符、型号的交叉一致性：
  - `evidence_ids` 只能引用本行允许证据池内、当前仍有效的本条款 `EVD-`（自造、跨条款、跨标包、已失效或被取代证据一律拒收，**退出码 2**）。；无证据填 `none`/`positive`：在 `actual_fill` 口径（或传 `actual_fill=true`）下拒收退出 `2`；在 `zero_deviation_draft` 底稿口径且无 `actual_fill` 声明时自动降为 `pending_evidence` 标红，不把缺证值认定成实配。
  - 有本行有效实证且数值/单位/比较符/型号满足条款才 `black_ready` 标黑；`negative` 及证据冲突行写入 `conflicts_pending_human` 单列待人工裁定，不用“完全符合”或照抄前缀掩盖冲突。；`response` 须为具体实质应答（≥4 字，不能是纯“满足/无偏离/待核”或占位词），禁止内部编号（`REQ-`/`ROW-`/`EVD-`）、模板占位符、承诺腔（`我方将`/`我们将`）及未清洗的 `≥/≤` 比较符。
- **发布保障**：`work finish` 在短事务内二次核对确认、`baseline_revision`、条款 `req_revision` 与未锁行 `row_revision`（过期拒发，零半批写入），按 `req_id`+`row_id` 映射实际行；回执给出 `updated_count`、`red_row_ids`、`black_row_ids`、`conflicts_pending_human`、`locked_suggestions`、`gaps_pending_evidence` 与 `deviation_revision`（不改 `baseline_revision`）。

### 3. 补料、手改锁与 `sync-vendors` 节奏（严禁逐行模拟批量草拟）

- **`human_locked` 优先**：真人手改 `tw deviation update`（自动置 `human_locked=1`）或 `import-edited` 回灌上锁的行，后续 `deviation.rows` 与 `sync-vendors` 都不覆盖，行内容与锁状态保持不变；`deviation.rows` 对这些行仅在 `locked_suggestions` 给出建议（不写入主表），`sync-vendors` 将其列入 `skipped(reason=human_locked)`。；**严禁把人工更新当批量草拟器**：禁止在宿主循环里逐行调用 `tw deviation update` 来模拟模型批量写入应答。批量起草只走 `deviation.rows` 任务包；`deviation update` 仅限真人单点修改、解锁/改判与上锁，且统一用 `--deviation-flag`（不与 `--status` 混传冲突值）。
- **补料回灌**：原厂回稿先按模块 B 完成 `vendors register-return` 与 `vendors.verify` 证据核验（取得合格事实与有效 `EVD-`），再执行 `sync-vendors` 把未锁定红行按核验事实同步转黑，也可在证据补齐后重跑 `deviation.rows` 行包复核未锁行。确认表种为 `technical`/`commercial` 时 `sync-vendors` 自动匹配该表种门禁，不会误报 `table_kind_mismatch`。

```bash
tw --root ./projects --json deviation sync-vendors -p PRJ-X -l LOT-01 --all
tw --root ./projects --json deviation sync-vendors -p PRJ-X -l LOT-01 --vendor VID-1
tw --root ./projects --json deviation update -p PRJ-X -l LOT-01 --row-id ROW-1 --deviation-flag none --response "满足：实配 650Gbps，详见原厂报告第2页"
tw --root ./projects --json deviation export-xlsx -p PRJ-X -l LOT-01 --profile working --domain technical --out ./偏离表.xlsx
# 人工在 Excel 手改若干行后回灌（仅变动行上锁，未变动行保持原状；按实际变动条款校验四项范围）：
tw --root ./projects --json deviation import-edited -p PRJ-X -l LOT-01 --file ./偏离表手改版.xlsx
tw --root ./projects --json deviation verify -p PRJ-X -l LOT-01 --file ./偏离表.xlsx --domain all
```

- `export-xlsx` 支持 `--domain technical|commercial|both|all`（默认 `technical`；`both`/`all` 导双 Sheet 工作稿；`profile=formal` 遇红行/未填结论被拦截）。工作稿含偏离主表与佐证核对清单，实证黑字、缺证红字与 `readiness_color` 对应，导出后回读核对行数与颜色。
- **彩页与规格书核验兜底**：核验 PDF 彩页/规格书若遇 OCR 提示或常规读取失败，必须先尝试本地文字层提取（`pdftotext` / PyMuPDF）或转图片逐页看图，严禁把有文字层的彩页当成无法读取的扫描件；每项参数须分清 **已载明 / 部分支持 / 待补 / 未读成功**，只有已载明或已核实的参数才可标黑，未读成功不得当作缺证或已证。
- `import-edited` 只上锁本次变动行（保留 `evidence_ids` 与原文匹配，容忍导出格式标记/空白差异），按变动条款 `req_ids` 校验四项确认范围（越界/未确认退出 3），不清锁或覆盖无关行。

### 4. 原厂偏离表差异 `deviation.vendor_diff`（只出建议，不替代手改导入）

```bash
tw --root ./projects --json work prepare -p PRJ-X -l LOT-01 --kind deviation.vendor_diff --file ./原厂偏离表.xlsx --units-per-part 15
tw --root ./projects --json work apply -p PRJ-X -l LOT-01 --input ./vd_p1.json
tw --root ./projects --json work finish -p PRJ-X -l LOT-01 --run R-VD1
```

- 需先完成有效范围确认（`tender confirm-scope` 或 `deviation confirm`，未确认/过期退出 3）；`--file` 支持 `.xlsx` 或含表格 `.docx`，也可用 `--source-doc-id` 指向已登记原件。
- 包内 `sources[].candidates` 给出按原文相似度召回的主表候选行（含 `row_id`、`req_id`、当前应答与得分）。宿主按 target 返回 `items[{target,row_id,relation,proposed_response,deviation_flag,reason}]`：`relation` 取 `match`/`partial`/`conflict`/`new`/`unmatched`；`match`/`partial`/`conflict` 必须选候选池内 `row_id`，`req_id` 须与候选行一致（自造或跨包 `row_id`/`req_id`、伪造 `req_id` 退出 2）；不适用行可放 `skipped({unit_id,reason})`（reason≥2 字），不支持 `unread`。；发布结果只返回 `diff_suggestions`、`by_relation` 计数和 `requires_import_edited=true`（`applied=false`），**零修改 `deviation_rows` 主表**。真人确认差异并编辑导出的主表后，用 `deviation import-edited` 回灌上锁，绝不把 `vendor_diff` 当作 `import-edited` 的自动替代品。

### 5. 点对点最小必要改字 `deviation.p2p` 与 `draft p2p`

```bash
tw --root ./projects --json work prepare -p PRJ-X -l LOT-01 --kind deviation.p2p --file ./第三章原稿.docx --units-per-part 25
tw --root ./projects --json work apply -p PRJ-X -l LOT-01 --input ./p2p_p1.json
tw --root ./projects --json work finish -p PRJ-X -l LOT-01 --run R-P2P1
# 直接给定 responses JSON 的零 API 本地导出（原章严格只读，不覆盖原文件）：
tw --root ./projects --json draft p2p -p PRJ-X -l LOT-01 --source-docx ./第三章原稿.docx --responses ./responses.json --out ./点对点应答.docx --bidder-role bidder --table-mode row_by_row
```

- **原章照录、最小改字**：段落保留原序号、条件、例外、比较符和数字，只改必要主语与语气，不加固定承诺尾句；匹配段落后插入应答段（`响应：…`），表格逐行在末列追加应答（或允许时表末汇答段）。应答主体默认 `bidder`，有角色歧义先示范 1 条由自然人确认 `bidder`/`tenderer`（可用 `bidder_role` 指定）。；**目标与重复原句消歧**：包内 `targets` 给出 `paragraph_index`（非空段落 0 起序号）、`occurrence_of_text`（同一原句第几次出现）或表序 `table_index`（0 起）、`row_index`/`row_label`。宿主 `items` 对段落可传 `occurrence`（≥1 整数）或 `paragraph_index`/`context`/`match` 消歧；重复原句不带 `occurrence`/`paragraph_index` 时不盲配首处，而列入 `unmatched`（`reason=ambiguous` 并附候选位置）。表行按 `row_index` 或显式 `row` 令牌映射，亦可在结果顶层传 `row_coverage`（`{表序:[行令牌...]}`）与 `table_responses`（`{表序:表末应答}`）校验覆盖，越界 `row_coverage` 令牌进 `invalid_row_tokens`/`unmatched` 明列。`occurrence` 非 ≥1 整数、`table_mode`/`bidder_role` 非法、漏片或 target 越界在 `apply` 退出 2。
- **强制逐行与未覆盖**：`force_row_by_row` 由招标条款“强制逐行/逐行应答/不得表末汇答”等自动识别，宿主也可在结果传 `force_row_by_row=true`；一旦为真，`table_mode=table_end` 立即报 `P2PConflictError`（`TABLE_MODE_CONFLICT`，**退出码 6**）且不产出文件。有未定位/未覆盖段落或表行时，独立 Word 仍正常生成以便补料，回执明列 `unmatched`、`uncovered_rows`、`uncovered_tables`、`row_mapping`，`quality_gate=warn`（`work finish` **退出码 5**）；全部命中时 `quality_gate=pass` 退出 0。产物写入受管目录 `02_work/<LOT>/agent_work/<RUN>/<out_name>` 并返回 `out_path`、`relative_path`、`sha256`、`size_bytes`；`out_name` 仅允许纯 `.docx` 文件名（禁路径穿越，原稿哈希与摘要全程校验）。

`responses.json`（供 `draft p2p` 使用）重复原句正例（必须带 `occurrence` 或 `paragraph_index`/`context`；`tables[].index` 为章内表格 0 起序号）：

```json
{"paragraphs": [
  {"match": "支持热插拔。", "occurrence": 1, "response": "满足，第1处实配支持热插拔"},
  {"match": "支持热插拔。", "occurrence": 2, "response": "满足，第2处扩展模块实配支持热插拔"}
 ], "tables": [{"index": 0, "row_coverage": [1, 2], "rows": [{"row": 1, "response": "满足，参数1实配"}, {"row": 2, "response": "满足，参数2实配"}]}]}
```

## 恢复与续做

- 中断后先 `work status --run <RUN>` 核对片状态与确认有效性（`baseline_revision`/`req_revs` 未变）；相同结果重交已 accepted 片幂等返回 `idempotent_replay=true`；未完成运行用 `work prepare --run <RUN>` 取下一片续交 `apply` 后 `finish`。已 `published` 运行封存，补料/手改新起 run 或直接 `sync-vendors`/`import-edited`。
- 确认过期/基线变化（退出 3，`reason` 为 `baseline_changed`/`requirements_changed`/`superseded`/`scope_out_of_bounds`）时，展示差异与 `reopened_scope` 重新 `deviation confirm`，不改旧确认号硬重试。

## 出错与禁止动作

- 退出码 `2`：参数、JSON、证据引用、数值/型号交叉核对、`row_id` 候选或任务包 `input_digest` 校验失败——按错误详情修正本片结果后重交，不写入任何偏离行；退出码 `3`：转具名自然人完成或刷新四项/范围确认（含确认过期、表种不符、范围越界、空依据）；退出码 `5`：存在未定位/未覆盖或导出告警（读 `unmatched`/`uncovered_rows`/`quality_gate`）；退出码 `6`：强制逐行与表末汇答冲突或裁判阻断（`TABLE_MODE_CONFLICT`）。自愈重试最多 2 次，同一问题两次不收敛先停下核对确认与依据版本。
- 禁止未确认四项就写答或导出绕过确认；禁止把招标要求值/无证据值当实配输出黑字；禁止伪造 `EVD-` 或跨条款引证；禁止篡改、绕过 `human_locked` 或逐行调用 `deviation update` 模拟批量草拟；禁止 `vendor_diff` 直接改主表；禁止在外发文本泄露内部编号或管道符；显式 `--engine api` 以外绝不发起模型 API 调用。
