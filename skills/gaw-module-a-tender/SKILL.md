---
name: gaw-module-a-tender
description: "A 招标拆解与澄清：接件识别、全面拆标、审阅纠正、范围确认、外部查证对照与补遗；先交摘要与覆盖清单，人工确认范围后才应答。"
---
# 模块 A：招标拆解与澄清

## 输入

- 用户可只给一个项目目录或单份招标文件；也可补充附件、补遗、更正、扫描件或参考样式。
- 已有项目与标段：先读取现有项目/标段、文件角色、版本和澄清，能可靠推断的先列明，已明确的不再重复问。
- 审阅意见：支持自然语言改分类、补漏、拆分、合并、修正父标题、指定标段或排除范围；招标原文保留，用户意见单列。
- 深度控制：“查一下/看一下”只回答并附出处；“列清单”返回结构化清单；“拆标/填写/更新/生成”才进入对应动作；只要求拆标时交完整清单即止。

## 询问样例

- 缺项目/标段：“请确认项目编号、标段，以及这份文件是招标正文、补遗还是附件？”
- 同名不同稿：“发现同名但内容哈希不同的两份文件，请确认哪份是有效依据，哪份只作参考？”
- 扫描件或缺页：“这份扫描件第 N 页无法识别/缺附件，是否补充可读版本或按缺页标记继续？”
- 补遗冲突：“补遗把某项要求从旧值改为新值，是否只重开受影响条款并保留旧证据回查？”
- 确认范围：“拆解结果已列出，请确认要处理哪些章节/行段；只确认部分就只处理该部分。”

## 执行命令

流程纪律：先 `intake` 只读识别接件角色与同名/多版歧义（待审投标稿/BID 不作招标依据；0 字节空文件 `cannot_use_as_tender_basis=true`、`quality_gate=warn` 且不进 `unambiguous_tender_files`，`tender ingest` 遇 0 字节文件报 `EMPTY_TENDER_FILE` 退出码 2）。拆标后先看 `--summary` 概览与 `coverage_summary` 逐章覆盖（已解析、无应答要求、未读或待解析、缺附件；未读单列不算无要求），再按需展开全文。
拆标范围确认与偏离表四项确认分开：拆标后由自然人确认本次要处理的章节/行段（只确认部分就只处理该部分），未确认不得写应答；偏离表的原格式/表种/范围/口径四项确认另由自然人在 `--root` 本地用 `deviation confirm` 落盘（须具名 `--confirmed-by`，未确认时 `deviation draft` 报 `CONFIRMATION_REQUIRED` 退出码 `3`）。空有效条款基线不可确认 `scope=all`（报 `EMPTY_TENDER_BASIS` 退出码 2）；未识别原表不可确认 `reuse_original`（报 `DEVIATION_TEMPLATE_UNSUPPORTED`，改用 `supply_template` 或 `rebuild`）。
泛化查找经验：先查技术需求、招标需求、采购需求及配置附表，再反查公告、投标人须知前附表、合同专用条款、评标办法/评分细则、报价表、投标文件格式脚注与跨页续表；按本标符号说明理解 ★▲，绝不写死章节号、品牌、客户或阈值。轻重分级只以原文为准：原文出现 ★ 或明确废标/否决投标/无效投标/实质性不响应等否决措辞才可判 `star_disqualify`；无 ★ 且无废标否决措辞的普通“须/应/必须/实质性要求”条款不得推断为 `star_disqualify`（含 ▲ 归 `triangle_key`，其余按评分或 `normal`），确保星标精确率且绝不误降真实 ★ 召回。

- 建项与登记（本地限定）：
```bash
tw --json project create "项目名" --project-id PRJ-X --lot LOT-01
tw --json lot create -p PRJ-X --lot-id LOT-02 --name "标包二"
tw --json project show -p PRJ-X -l LOT-01
tw --json source register --project PRJ-X --lot LOT-01 --path 01_originals/LOT-01/招标文件.docx --doc-id DOC-1 --source-key rfp --operation-key REG-1
```
- 拆标、摘要视图与核验（需模型或视觉；`--summary` 视图与 verify 为本地 0-LLM / 本地限定）：
```bash
tw --json tender intake --dir ./招标资料目录
tw --json tender ingest -p PRJ-X -l LOT-01 --file ./招标文件.docx --kind procurement --wait
tw --json --summary tender view -p PRJ-X -l LOT-01
tw --json tender timeline -p PRJ-X -l LOT-01
tw --json tender warnings -p PRJ-X -l LOT-01 --state open --level star_disqualify
tw --json tender warning-resolve -p PRJ-X -l LOT-01 --id W-1 --action include --note "补入条款"
tw --json tender extract-chapter -p PRJ-X -l LOT-01 --chapter-id CH-1 --wait
tw --json tender resume -p PRJ-X -l LOT-01 --wait
tw --json --summary tender verify -p PRJ-X -l LOT-01
```
- 人工审阅纠正（本地限定；需持久化 `--reason`，`--root` 支持全部字段；`--server` 仅支持 `--field domain` 且其余字段报 `FIELD_PATCH_ROOT_ONLY` 退出码 `2`）：
```bash
tw --json tender patch -p PRJ-X -l LOT-01 --req-id REQ-001 --field domain --value commercial --reason "人工核对分类"
tw --json tender patch -p PRJ-X -l LOT-01 --req-id REQ-002 --field scope_excluded --value true --reason "核对范围"
```
- 偏离四项确认记录（本地限定，仅 `--root` 写入；与拆标范围确认分开）：
```bash
tw --root ./projects --json deviation confirm -p PRJ-X -l LOT-01 --template-mode reuse_original --table-kind both --scope all --caliber zero_deviation_draft --confirmed-by 张工
```
- 外部查证对照（本地 0-LLM、仅 `--root`、绝不联网）：织标工作台（TenderWeave）不联网；由宿主 Agent 用自身联网能力按项目编号/标段/发文单位检索官方公告与原厂全型号页码，记录来源 URL、发布/取证时间与原文 `quote`、`locator`（页码/条目）形成外部事实 JSON。先 `--dry-run` 预演核对匹配/冲突/待核计数，确认后才正式比对入账；任何 conflict、待核 `pending_verify>0`、基线过期（退出码 2）或试图改基线（退出码 3）均停机列出差异请自然人确认，绝不自动改基线/时间线；正式比对存在冲突/待核返回退出码 `5`。
```bash
tw --root ./projects --json --dry-run tender compare-external -p PRJ-X -l LOT-01 --input ./外部查证.json --operation-key EXT-1
tw --root ./projects --json tender compare-external -p PRJ-X -l LOT-01 --input ./外部查证.json --operation-key EXT-1
```
```json
{"baseline_revision": "0", "publisher": "招标代理机构", "url": "https://example.gov.cn/notice", "published_at": "2026-04-01T10:00:00+08:00", "retrieved_at": "2026-04-02T08:30:00+08:00", "facts": [{"field": "bid_deadline", "value": "2026-05-01T09:00:00+00:00", "locator": "第1页", "quote": "投标截止时间为2026年5月1日17时整", "lot_id": "LOT-01"}]}
```
- 澄清、更正与补发附件（补遗抽取需模型或视觉；对照为本地 0-LLM，局部应用为本地限定）：
```bash
tw --json tender ingest -p PRJ-X -l LOT-01 --file ./补遗.docx --kind addendum --wait
tw --json tender addendum-show -p PRJ-X -l LOT-01 --addendum ADD-1
tw --json tender addendum-apply -p PRJ-X -l LOT-01 --addendum ADD-1
```

## 恢复与续做

- 长任务带 `--wait`；中断后先用摘要视图查状态与 `revision`，再 `tw --json tender resume -p PRJ-X -l LOT-01 --wait` 续拆。
- 确认绑定项目、标段、依据版本及条款范围；补遗变化时先用 `addendum-show` 看新旧差异与受影响条款，再只重开受影响部分并保留旧证据回查。
- 人工纠正意见与原因记录在 `manual_corrections`，原文 `source_quote` 不变；排除星标/强制项会返回废标风险告警；重复相同修改幂等不增版本，绝不自动写应答。

## 出错与禁止动作

- 退出码 `2` 修正参数或刷新 revision；`3` 转人类会话或请自然人审批；`4` 查服务/模型槽位/网络并带 `task_id` 续查；`5`/`6` 先查告警与 `anomalies`，不要盲目重跑；自愈重试最多 2 次。
- 禁止把未读页当作没有要求；禁止未确认范围就写入应答；禁止伪造原文锚点、修改 `01_originals/` 或覆盖原件。
- 禁止在 Skill 中写死章节号、品牌、客户、阈值或文件名；禁止用不存在的 CLI 命令或临时脚本冒充正式流程。
