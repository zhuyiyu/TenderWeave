---
name: gaw-module-d-drafting
description: "D 投标文件分章撰写与证明材料：大纲分章、模板与事实分离、无框图片合册、技术指标红框举证与局部修订。"
---
# 模块 D：投标文件分章撰写与证明材料

## 输入

- 从目录与评分点选择一个或多个部分，确定字数/页数、文法口吻、参考文件用途；风格与篇幅可逐章覆盖。
- 招标强制表样、公司母版、历史成品、当前配置与关键事实；旧项目事实不自动带入。
- 证明图片合册：章节、PDF 文件顺序、页段、标题和分页偏好；技术指标举证：目标章节、选定指标、拟投型号/实配、白皮书或彩页、来源限制。
- 局部修订：章节稿、替换材料或新事实；需说明要改哪些段落及是否已确认。

## 询问样例

- “这次只写哪些章节？每章字数/页数、口吻和参考文件用途是什么？参考稿是学结构还是学措辞？”
- “模板与事实分开确认：法定表样/公司母版/历史成品各自怎么用？技术方案是否默认按模板重排、法定表样和彩页保持原样？”
- “这批 PDF 按什么章节顺序合册？哪些页段？厚手册是否先摘页？默认不加框是否确认？”
- “哪几项指标要做红框举证？拟投型号/实配是什么？来源 PDF 和页码在哪？找不到证据的项写待补充可以吗？”

## 执行命令

分章先交付：按项目、标段、部分和版本输出独立可编辑 Word，附评分覆盖与内部缺口；**整本组装与交叉引用增强延至二期**，本 Skill 不调用整本组装或合稿导出，内部提醒不得混入外发正文。模板与事实分离：格式规则和写作风格分开确认，技术方案默认按模板重排，法定表样和彩页默认原样可切换，旧项目事实不自动带入。

- 大纲与分章撰写（需模型或视觉）：
```bash
tw --json outline generate -p PRJ-X -l LOT-01 --wait
tw --json draft chapter -p PRJ-X -l LOT-01 --module M-1 --mode standard_prose --apply --wait
tw --json draft commercial -p PRJ-X -l LOT-01 --module M-1 --apply --wait
tw --json draft rewrite -p PRJ-X -l LOT-01 --module M-1 --block-id B-1 --mode de_fluff --apply
```
- 大纲、模板、分章导出与核验（本地限定 / 本地 0-LLM）：
```bash
tw --json outline show -p PRJ-X -l LOT-01
tw --json outline patch -p PRJ-X -l LOT-01 --file patch.json
tw --json outline lock -p PRJ-X -l LOT-01
tw --json template register -p PRJ-X -l LOT-01 --kind company_layout --name 公司母版 --file ./母版.docx
tw --json template plan -p PRJ-X -l LOT-01
tw --json template confirm -p PRJ-X -l LOT-01 --mapping-ids MAP-1
tw --json draft show -p PRJ-X -l LOT-01 --module M-1
tw --json draft verify -p PRJ-X -l LOT-01 --module M-1
tw --json draft audit-rubric -p PRJ-X -l LOT-01 --module M-1 --max-rounds 2
tw --json draft export-chapter -p PRJ-X -l LOT-01 --module M-1
tw --json draft replace-chapter -p PRJ-X -l LOT-01 --module M-1 --file ./手改章节.docx
```
- 风格与局部修订（本地限定）：
```bash
tw --json style list --layer industry_pack --status pending_confirm
tw --json style show --profile STY-1
tw --json style confirm --profile STY-1 --rule-ids RUL-1
tw --json style bind -p PRJ-X -l LOT-01 --profile STY-1
tw --json draft import-edited -p PRJ-X -l LOT-01 --module M-1 --file ./手改章节.docx
```
- 两种独立分章产物（本地 0-LLM，无需项目/标段，纯本地不落业务库；`pdf-book` 无框合册 vs `tech-proof` 红框举证，不得互相替代）：
```bash
tw --json draft pdf-book --inputs-json ./inputs.json --out ./证明合册.docx --chapter 证明材料
tw --json draft tech-proof --spec-json ./spec.json --out ./技术举证.docx
```
  - 可解析输入正例：`inputs.json` 为 `[{"pdf": "./彩页.pdf", "pages": "1,3-5", "title": "彩页"}]`（`pages` 如 `1,3-5`，省略全页）；`spec.json` 为 `{"chapter": "技术举证", "target_model": "S6730", "sources": [{"pdf": "./彩页.pdf", "label": "彩页", "model_scope": "S6730", "value_scope": "actual"}], "items": [{"id": "T-1", "requirement": "交换容量≥2Tbps", "keywords": ["交换容量", "2Tbps"], "response": "满足"}]}`。
  - `pdf-book` 回执与回查：默认 `--dpi 200`（300 为验收档）、默认不加红框、零手动分页符并附来源页码索引；核对 `readback_passed`/`order_sha256_match`/`manual_page_breaks`/`blank_pages`/`duplicate_image_hashes`/`warnings`，厚手册超 `--max-pages-warn 20` 先摘页；必须打开 Word 实际渲染核对页数、方向、空页、裁剪、重复与印章完整性。
  - `tech-proof` 回执与处置：逐项核对 `verified_items`、`model_mismatch_items`（型号不符不作直接证明，不得改写成满足）、`series_max_items`（`value_scope: series_max` 仅作系列上限说明、非本次实配承诺，不得冒充实配）、`missing_items`（缺项写“待补充”）；核对 `bbox_in_bounds`/`readback_passed`，必须回看 Word 实际渲染框位，回读成功不代表证据成立，不重画不伪造证据；页码越界或 `--out` 撞输入退出码 `2`。

## 恢复与续做

- 大纲/章节中断后用 `tw --json outline show -p PRJ-X -l LOT-01`、`tw --json draft show -p PRJ-X -l LOT-01 --module M-1` 查 revision 与状态，再按原任务续做；先看修改差异再采纳。
- 局部修订用 `draft import-edited`/`draft replace-chapter` 只更新受影响章节，输出受影响段落、旧件位置与新版章节；稳定版本追踪用递增版本路径，未经确认不改锁定段，人工锁单列。
- 修改后重跑 `draft verify` 与 `draft audit-rubric`；第 2 轮仍有未清项转人工复核，不把局部通过当整本通过。

## 出错与禁止动作

- 退出码 `2` 修正参数或刷新 revision；`3` 转人类会话/自然人审批；`4` 查模型槽位或网络；`5`/`6` 先查缺口、待补充与 `anomalies`；自愈重试最多 2 次。
- 禁止杜撰、造新词、臆测或擅自扩大承诺；禁止把未看图/未回读的成稿说成已核验；禁止把内部缺口或提醒混入外发正文。
- 禁止把旧项目事实自动带入、覆盖锁定段或伪造红框/截图/型号证据；禁止用不存在的 CLI 命令或临时脚本冒充正式流程。
