---
name: gaw-module-c-deviation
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

开始填写前必须完成四项合并确认（原格式/表种/范围/口径），先只读提取并给一次汇总预览；用户一次回答可覆盖全部选项，未答全只追问缺项。确认前不得写入偏离表；由自然人落盘四项确认（拒绝空确认人或 agent/llm/auto，同版本同参数幂等返回同一 `confirmation_id`）。空有效条款基线不可确认 `scope=all`（报 `EMPTY_TENDER_BASIS` 退出码 2）；`reuse_original` 仅限已识别原表模板时确认（未识别原表报 `DEVIATION_TEMPLATE_UNSUPPORTED`，改用 `supply_template`/`rebuild` 后正常导出）。`deviation frame` 在 0 行基线时返回 `quality_gate=warn` 与重拆指引，不视为通过。未确认或基线版本已变更时 `deviation draft` 阻断返回 `CONFIRMATION_REQUIRED`（**退出码 3**，含 `next_actions` 与 `reopened_scope`，绝不写入应答）；必须补做确认，禁止绕过确认或伪造确认人。
偏离标记纪律：统一只用 `--deviation-flag` 一个入口——`none` 无偏离（应答须写有依据的“满足：…”）、`positive` 仅用于确有正偏离事实并附依据、`negative` 负偏离、`pending_evidence` 待核证据；禁止把 `positive` 配“满足”当无偏离用，禁止空口写“满足”，也不要与 `--status` 混传或混用冲突组合。

- 原表预览与底稿（模板预览为本地 0-LLM，建框/确认/更新/导出为本地限定，草拟需模型或视觉）：
```bash
tw --json deviation template-show -p PRJ-X -l LOT-01
tw --json deviation frame -p PRJ-X -l LOT-01 --kind all
tw --root ./projects --json deviation confirm -p PRJ-X -l LOT-01 --template-mode reuse_original --table-kind both --scope all --caliber zero_deviation_draft --confirmed-by 张工
tw --json deviation draft -p PRJ-X -l LOT-01 --kind all --wait
tw --json deviation list -p PRJ-X -l LOT-01
tw --json deviation update -p PRJ-X -l LOT-01 --row-id R-1 --deviation-flag none --response "满足：实配型号与参数见投标文件第3章及原厂彩页第12页"
tw --json deviation export-xlsx -p PRJ-X -l LOT-01 --profile working --out ./偏离表.xlsx
```
- 补料回灌与核验（本地限定回灌，核验为本地 0-LLM）：
```bash
tw --json deviation sync-vendors -p PRJ-X -l LOT-01 --all
tw --json deviation import-edited -p PRJ-X -l LOT-01 --file ./手改偏离表.xlsx
tw --json deviation verify -p PRJ-X -l LOT-01 --file ./偏离表.xlsx --domain all
tw --json gaps sync -p PRJ-X -l LOT-01
tw --json gaps export -p PRJ-X -l LOT-01 --format xlsx --out ./决策单.xlsx
```
- 选章点对点原章照录 Word 导出（本地 0-LLM；原句原序号原数字保留，匹配段落后插应答段，表末汇答段或逐行单元格末段追加；未匹配与未覆盖不静默丢弃）：
```bash
tw --json draft p2p -p PRJ-X -l LOT-01 --source-docx ./第三章原稿.docx --responses ./responses.json --out ./点对点应答.docx --bidder-role bidder --table-mode row_by_row
```
- `responses.json` 重复原句正例（5 行 JSON，必须带 `occurrence` 出现次序；`tables[].index` 为章内表格 0 起序号）：
```json
{"paragraphs": [
  {"match": "支持热插拔。", "occurrence": 1, "response": "满足（第1处实配）"},
  {"match": "支持热插拔。", "occurrence": 2, "response": "满足（第2处为扩展模块）"}
 ],
 "tables": [{"index": 0, "response": "满足", "row_coverage": [1]}]}
```
  - 反例：重复原句只写裸字符串 `"支持热插拔。"` 或 `{"paragraphs":[{"match":"支持热插拔。","response":"满足"}]}` 不带 `occurrence`，会进 `unmatched`（`reason=ambiguous`），严禁盲配首处；也可用 `context`/`paragraph_index` 消歧。表末未覆盖行入 `uncovered_rows`；主体歧义先示范 1 条确认后传 `--bidder-role`；强制逐行与 `table_end` 冲突退出码 6。

红黑与缺证纪律：工作底稿中无依据的招标值按片段标红，已核实部分标黑；实际冲突单列，实配未知写待补充。不得用“完全符合”、前缀照抄或改写消除缺证状态；数值、单位、指标和产品须同时对应；技术星标不得误判为商务域；分别校验台账与实际交付主表，空表或只有表头、仅佐证清单不得通过。草拟纪律：草拟行按 ★/▲/评分/普通优先级排批并优先覆盖关键条款；单批超时仅降级该批拆半重试与记录失败，不中止其余批次。草拟结束须核对回执 `checkpoint_status` 与 `failed_codes`：仅 `completed` 且无未完成/失败行才算通过；为 `paused_timeout`/`paused_error` 或行未完成时，回执 `quality_gate` 必为 `warn`（0 行完成则 `fail`），按 `next_actions` 带 `--resume` 继续草拟，绝不把未完成当 `pass`。

点对点应答纪律：逐条保留原序号、条件、例外、比较符和数字，只改必要主语与语气，默认不加说明、承诺或固定尾句；支持正文逐条，表格逐行或在招标允许时表末汇答，强制逐行而用户要求汇答时先提示冲突；表末汇答仍逐行建立内部对应、未覆盖行单列；独立 Word 与内部改动对照分开交付，主体不清先示范一条并确认。

## 恢复与续做

- 中断后续做先确认四项确认仍有效（`baseline_revision` 未变）再用 `tw --json deviation draft -p PRJ-X -l LOT-01 --resume --wait`；单批超时已拆半重试并继续其余批次，先查回执 `checkpoint_status`、`failed_codes` 与 `next_actions`，再查 `deviation list` 与状态，不重复建行。
- 确认绑定项目、标段、依据版本与条款范围；补遗变化只重开受影响条款并显示差异，旧“已满足”不得直接沿用。
- 追加证明或手改表用 `import-edited`/`sync-vendors` 只重算关联项，列出红转黑证据与未解决冲突；手改锁优先，重复运行不产生重复行，重写后不丢待核状态。

## 出错与禁止动作

- 退出码 `2` 修正参数或刷新 revision；`3` 转人类会话/自然人审批或补确认；`4` 查模型槽位或网络；`5`/`6` 先查告警、空表/缺证/冲突项，不要盲目重跑；自愈重试最多 2 次。
- 禁止未确认就写入；禁止把招标要求值当作实配输出；禁止用“完全符合”或照抄前缀掩盖缺证；禁止伪造证据、篡改手改锁或绕过 `human_locked`。
- 禁止在未获允许时把表末汇答当作逐行满足；禁止泄露内部编号/草稿对照到外发稿；禁止用不存在的 CLI 命令或临时脚本冒充正式流程。
