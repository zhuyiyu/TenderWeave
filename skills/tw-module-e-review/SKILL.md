---
name: tw-module-e-review
description: "E 投标体检与独立复审：定向审查与排除、跨文件对账与业绩核验、清上下文复审与六态处置，禁止局部通过冒充整本合格。"
---
# 模块 E：投标体检与独立复审

## 独立只读子代理盲审纪律

- 凡执行标书体检、交叉核对或复审，强烈建议宿主 Agent 派发一个全新的隔离只读子代理（fresh subagent）执行，严禁携带撰写/改稿阶段的对话历史与草稿思路。
- 仅向盲审子代理传入：招标原文/澄清、待审投标文件、上轮缺陷清单（如有）及审查范围；不得传入撰写过程稿、模型自述或既有结论。
- 盲审子代理只读不改稿，仅输出带原文定位的缺陷清单与六态处置建议。
- 若当前宿主 Agent 不支持派发子代理，须明确提示用户新开一个干净对话，再加载 `tw-module-e-review` 独立复核。

## 输入

- 招标有效版本与已有技术稿、商务稿或专项附件；可指定版本、章节、厂商、排除范围及仅查废标项。
- 复审输入：旧清单与新稿；支持对已有稿无台账起步；需明确本轮审查边界与排除对象。
- 专项核验：合同业绩材料、技术稿/商务稿/偏离表/证明材料；成稿可见图片或视觉能力状态。
- 人工处理决定：接受风险、保留、转交商务等，需与证据事实分开记录。

## 询问样例

- “本次只审哪一版、哪些章节/厂商、排除哪些范围？是否只查废标项？”
- “只有成稿没有招标依据时，我可以查稿件自身问题，但不能宣称符合招标；是否按此边界继续？”
- “是否有合同业绩原件可逐件核对主体、日期、金额口径、标的、签章和重复合同？”
- “当前是否具备视觉能力看图？未看图的图片会明确标未验，是否接受该未审范围？”
- “复审要对照旧清单输出已修/待补/转商务/决定保留/新增/未审范围；人工接受风险是否记录但不改变事实？”

## 执行命令

定向审查纪律：只查指定版本/章节/厂商/排除范围/仅废标项时，输出原文依据、稿件位置、风险、影响和修法；只有成稿时只能查自身问题，不得宣称符合招标要求。跨文件对账：技术稿、商务稿、偏离表、证明材料互相对账；合同业绩按主体、日期、金额口径、标的、签章和重复合同逐件核对；成稿实际可见图片检查缺边、重复、错框、图文不符，未看图明确标“未验”。

- 体检上传、运行与报告（上传/报告为本地限定或本地 0-LLM，运行需模型或视觉）：
```bash
tw --json review upload -p PRJ-X -l LOT-01 --role technical --file ./技术标.docx
tw --json review run -p PRJ-X -l LOT-01 --mode full --inputs-json '[{"role":"technical","source_ref":{"source_doc_id":"DOC-1","version":1,"sha256":"0000000000000000000000000000000000000000000000000000000000000000"}}]' --wait
tw --json review report -p PRJ-X -l LOT-01 --report-id RPT-1
tw --json review export-checklist -p PRJ-X -l LOT-01 --report-id RPT-1 --out ./清单.xlsx
tw --json review sanitize-docx -p PRJ-X -l LOT-01 --report-id RPT-1 --out ./脱敏.docx
```
- 续查与清上下文复审（本地限定；复审需模型或视觉）：
```bash
tw --json review resume -p PRJ-X -l LOT-01 --report-id RPT-1 --wait
tw --root ./projects --json review fresh-check -p PRJ-X -l LOT-01 --scope chapter --module M-1 --max-rounds 2
tw --json project harvest -p PRJ-X -l LOT-01 --final-bid ./终稿.docx --final-deviation ./偏离表.xlsx
```
  - 整本清上下文复审同样使用 `review fresh-check`，仅把 `--scope` 改为 `full`；第 2 轮后仍未清项转人工复核。
- 定向范围复审、跨文件对账、业绩核验与六态处置（本地 0-LLM、严格只读，支持参数投影与 `--summary` 先看未审范围）：
```bash
tw --json --summary review scoped-audit --bid-docx ./技术稿.docx --commercial-docx ./商务稿.docx --deviation-xlsx ./偏离表.xlsx --contracts-json ./业绩.json --prev-findings ./上轮清单.json --include-chapters 第1章,第2章 --exclude-vendors 厂商A --no-tender-basis
tw --json review diff --old ./旧稿.docx --new ./新稿.docx
```
  - `scoped-audit` **先摘要** `scope_boundary`/`unreviewed_scope`（未审章节、排除厂商、仅查废标、无招标依据、未做视觉核验均须列明；`whole_book_pass_allowed=false`）与 `dispositions.counts` 六态计数（`fixed` 已修、`pending` 待补、`handed_to_commercial` 转商务、`accepted_risk` 决定保留、`new` 新增、`unreviewed_scope` 未审范围），再看明细；缺来源/证据的旧项按未审范围处理，`evidence_fact_unchanged=true`，接受风险/转商务绝不改写为已满足或已修。
  - 交标取证（0-LLM，输出 `submission_forensics`/`forensic` 与 `anomalies`，逐项带部件与位置）：核对图片裁切越界 `IMAGE_CLIPPING`、OLE 嵌入 `OLE_EMBEDDING`、格式修订/批注 `TRACKED_CHANGES_OR_COMMENTS`、外链/外链图片 `EXTERNAL_LINK_OR_IMAGE`、缺视觉核验 `MISSING_VISUAL_CHECK`；`image_audit.status` 在未看图时强制 `unverified`，交标前须按部件位置清理并做 Word 实际渲染/视觉复核。`review diff` 输出增删改条款、章节与表格行差异，不存在或损坏文件返回退出码 `2`。
  - 行文白名单短语体检（0-LLM 内核规则，当前无独立 CLI 命令，禁止编造命令）：固定词最长匹配白名单豁免，仅扫描自拟正文，原文/法规/型号字样保留；按段落定位检查中文数量数字、正文多余括号、营销绝对化词与手敲假标题，输出位置供人工修订，不自动改原文。
  - 退出码按统一规则：`0` 成功、`2` 参数/文件或状态错误、`3` 人工确认或锁门禁停机、`4` 依赖/内部错误、`5` 已执行待核告警、`6` 确定性失败；`review scoped-audit` 与 `review diff` 同样遵守，不再只区分 0/2。

清上下文复审与六态处置纪律：用独立上下文复审，输入旧清单与新稿，输出已修、待补、转商务、决定保留、新增和未审范围；人工接受风险不改变证据事实。签章、保证金或必需证明未齐时依本标规则阻断正式通过，允许输出内部草稿；回读文件后再报告交付。**严禁把局部通过、局部审查或单次体检结果宣称为整本合格**；`whole_book_pass_allowed=false`、`compliance_claim_allowed=false` 时须随结论一同报告未审范围，未看图或超出指定范围的部分明确标未验。

## 恢复与续做

- 中断的体检用 `tw --json review resume -p PRJ-X -l LOT-01 --report-id RPT-1 --wait` 续查；先查 `tw --json review report -p PRJ-X -l LOT-01 --report-id RPT-1` 的状态与 revision，不重复提交同一任务。
- 复审先辨版本，再对照旧清单与新稿；保留人工处置决定，区分转交、已修、待补与风险保留。
- 结项反哺走 `project harvest` 两阶段确认，默认 dry-run 0 落库；人工确认前不落库，脱敏门禁拦截时先重新脱敏。

## 出错与禁止动作

- 退出码 `2` 修正参数或刷新 revision；`3` 转人类会话/自然人审批；`4` 查模型槽位或网络；`5`/`6` 先查告警、未验范围与 `anomalies`，不要盲目重跑；自愈重试最多 2 次。
- 禁止把局部审查/局部通过说成整本合格；禁止在只有成稿时宣称符合招标；禁止把未看图的图片说成已核验。
- 禁止伪造证据或图片结论、忽略排除范围、代替自然人确认风险/签章/结项；禁止泄露凭据或原件全文；禁止用不存在的 CLI 命令或临时脚本冒充正式流程。
