---
name: tw-module-c-deviation
description: "C 技术、商务偏离表与点对点应答：四项合并确认、红黑底稿与缺证纪律、最小改字逐条/表末汇答、补料回灌与手改锁。"
---
# 模块 C：技术、商务偏离表与点对点应答

## 执行节奏

- 默认零 API（`--engine agent`：宿主推理、零外网、不写调用日志）。闭环：**四项合问并具名确认 → `deviation.rows` 分批行包 → 手改/补料 → `export-xlsx`/`verify` 回读**；原厂差异用 `deviation.vendor_diff`，选章改字用 `deviation.p2p`/`draft p2p`。仅用户明确要求才加 `--engine api`；应答写法读 [应答模式](references/response-modes.md)。

## 1. 四项合问与具名确认

- 起草前一次合问缺项：原格式 `--template-mode`（`reuse_original`/`supply_template`/`rebuild`）、表种 `--table-kind`（`technical`/`commercial`/`both`/`unified`）、范围 `--scope`（`all` 或列表）、口径 `--caliber`（`zero_deviation_draft` 底稿 / `actual_fill` 实际填写）；`reuse_original` 须先 `template-show` 确认原表，否则用 `supply_template`/`rebuild`；空基线不可 `scope=all`。
- 未完成四项确认、过期、空依据或超范围时，`deviation.rows` 的 `work prepare`/`apply`/`finish` 报 `CONFIRMATION_REQUIRED`（**退出码 3**，含 `four_items`/重开范围）且**零写答**；禁止绕过或伪造确认人。
- **确认人纪律**：只有真人已在当前对话确认四项并提供确认人时，才执行 `deviation confirm --confirmed-by "<真实确认人>"`；缺确认人先简短追问，严禁模型冒充具名自然人签批或写“用户确认（待正式签批）”充当确认人（拒绝空确认人/`agent/llm/auto`）。
- **工作稿顺滑路径**：用户已确认范围与口径并要求看工作稿时，不卡模板或确认人：无专用模板直接用 `supply_template`/`rebuild`；可先 `deviation frame`（不写答）展示表样，并一句追问确认人，确认后写答导出 `--profile working`。`--profile formal` 才强卡具名确认且无红字。

确认绑定项目、标段、基线、`req_revs`、表种、范围口径；补遗或拆标变化后旧确认变 `stale`，只重开受影响条款。

## 2. 分批行包 `deviation.rows`（★→▲→评分→普通）

```bash
tw --root ./projects --json work prepare -p PRJ-X -l LOT-01 --kind deviation.rows --units-per-part 12
tw --root ./projects --json work apply -p PRJ-X -l LOT-01 --input ./part_p1.json
tw --root ./projects --json work finish -p PRJ-X -l LOT-01 --run R-XXXX
```

- **批次**：按 ★、▲、评分、普通排序（默认每片 12 行，`--units-per-part`/`--parts` 可调）；已有行用 `row_id` 作 `target.id`，未建框条款用 `NEW-<req_id>` 发布时建行。包内 `sources` 含原文、约束、本行证据与 `human_locked`；续领 `work prepare --run`，进度 `work status`。
- **提交**：`result.items` 逐行覆盖全部 `targets`，**禁止 `skipped`/`unread`**（缺证交 `pending_evidence` 写 `gap`）。每项 `{target,flag,response,evidence_ids,gap}`；`flag` 仅 `none`/`positive`/`negative`/`pending_evidence`。
- **红黑核对**：`evidence_ids` 只可引本行有效 `EVD-`（自造/跨条款/失效/被取代拒收，**退出码 2**）；无证据填 `none`/`positive` 时，`actual_fill` 拒收退出 2，`zero_deviation_draft` 且无 `actual_fill` 自动降 `pending_evidence` 标红。实证且数值/单位/比较符/型号满足才 `black_ready`；`negative` 与证据冲突写入 `conflicts_pending_human`，不用“完全符合”掩盖。`response` 须具体实质（≥4 字，非纯判定/占位词），禁内部编号、占位符、承诺腔及未清洗 `≥/≤`。
- **发布**：`work finish` 短事务内二次核对确认、基线、`req_revision` 与未锁行 `row_revision`（过期拒发、零半批写入）；回执给 `updated_count`、红黑行 ID、`conflicts_pending_human`、`locked_suggestions`、`gaps_pending_evidence`。

## 3. 补料、手改锁与导出回读

- **`human_locked` 优先**：真人 `tw deviation update`（自动上锁）或 `import-edited` 回灌的行，后续 `deviation.rows` 与 `sync-vendors` 不覆盖；锁行进 `locked_suggestions`，`sync-vendors` 列 `skipped(reason=human_locked)`。**严禁逐行 `deviation update` 模拟批量草拟**；批量起草只走 `deviation.rows`，`update` 仅限真人单点改/解锁/改判/上锁。
- **补料回灌**：原厂回稿先按模块 B 完成 `vendors register-return` 与 `vendors.verify`（取得有效 `EVD-`），再 `sync-vendors` 把未锁红行按核验事实转黑，或证据补齐后重跑 `deviation.rows`；表种为 `technical`/`commercial` 时自动匹配门禁。
- `export-xlsx` 支持 `--domain technical|commercial|both|all`（默认 `technical`；`--profile formal` 遇红行/未填结论拦截）。工作稿含主表与佐证清单，黑字实证、红字缺证，导出后回读行数与颜色。`import-edited` 只上锁变动行，按变动条款 `req_ids` 校验范围（越界/未确认退出 3）。彩页/规格书先文字层再转图，参数分已载明/部分支持/待补/未读成功。

```bash
tw --root ./projects --json deviation sync-vendors -p PRJ-X -l LOT-01 --all
tw --root ./projects --json deviation export-xlsx -p PRJ-X -l LOT-01 --profile working --domain technical --out ./偏离表.xlsx
```

## 4. 原厂偏离表差异 `deviation.vendor_diff`

```bash
tw --root ./projects --json work prepare -p PRJ-X -l LOT-01 --kind deviation.vendor_diff --file ./原厂偏离表.xlsx --units-per-part 15
```

- 需先有效范围确认（未确认/过期退出 3）；`--file` 支持 `.xlsx`/表格 `.docx` 或 `--source-doc-id`。返回 `items[{target,row_id,relation,proposed_response,deviation_flag,reason}]`，`relation` 取 `match`/`partial`/`conflict`/`new`/`unmatched`；前三者须选候选池 `row_id` 且 `req_id` 一致；不适用放 `skipped`，禁 `unread`。发布只给 `requires_import_edited=true` 等建议，**零改主表**；真人确认后编辑主表并 `import-edited` 回灌。

## 5. 点对点最小必要改字 `deviation.p2p` 与 `draft p2p`

```bash
tw --root ./projects --json work prepare -p PRJ-X -l LOT-01 --kind deviation.p2p --file ./第三章原稿.docx --units-per-part 25
```

- **原章照录、最小改字**：段落保留原序号、条件、例外、比较符和数字，只改必要主语与语气，不加固定承诺尾句；匹配段落后插入应答段（`响应：…`），表格逐行在末列追加应答（或允许时表末汇答）。应答主体默认 `bidder`，有歧义先示范 1 条请用户确认 `bidder`/`tenderer`；直接导出可用 `draft p2p --bidder-role bidder --table-mode row_by_row`。
- **消歧与覆盖**：`targets` 给 `paragraph_index`/`occurrence_of_text` 或表序 `table_index`/`row_index`/`row_label`；段落用 `occurrence`/`paragraph_index`/`context`/`match` 消歧；重复原句无消歧信息不盲配首处，列入 `unmatched(reason=ambiguous)`；表格用 `row_coverage`/`table_responses` 校验，越界进 `invalid_row_tokens`/`unmatched`；非法参数、漏片或越界在 `apply` 退出 2。
- **强制逐行与未覆盖**：条款含“强制逐行/不得表末汇答”或传 `force_row_by_row=true` 时，`table_mode=table_end` 报 `P2PConflictError`（`TABLE_MODE_CONFLICT`，**退出码 6**）且不产出。未覆盖仍生成独立 Word 供补料，回执列 `unmatched`/`uncovered_rows`/`row_mapping`，`quality_gate=warn`（`work finish` **退出码 5**）；全命中 `quality_gate=pass` 退出 0。`out_name` 仅纯 `.docx`（禁穿越）。

## 恢复与出错

- 中断后先 `work status --run <RUN>` 核对片状态与确认有效性（基线/`req_revs` 未变）；同结果重交返回 `idempotent_replay=true`；未完成运行 `work prepare --run` 续领后 `finish`。已 `published` 运行封存，补料/手改新起 run 或 `sync-vendors`/`import-edited`。确认过期/基线变化（退出 3）展示差异与 `reopened_scope` 重确认。
- 退出码：`2` 参数/JSON/证据引用/数值型号核对/`row_id` 候选/`input_digest` 失败——修正重交，不写入偏离行；`3` 转具名自然人完成或刷新四项/范围确认；`5` 未定位/未覆盖或导出告警（读 `unmatched`/`uncovered_rows`/`quality_gate`）；`6` 强制逐行冲突或裁判阻断。自愈重试最多 2 次。
- 禁止未确认四项就写答或导出绕过确认；禁止把要求值/无证据值当实配输出黑字；禁止伪造 `EVD-` 或跨条款引证；禁止篡改、绕过 `human_locked` 或逐行 `deviation update` 模拟批量草拟；禁止 `vendor_diff` 直接改主表；禁止外发文本泄露内部编号或管道符；显式 `--engine api` 以外绝不发起模型 API 调用。
