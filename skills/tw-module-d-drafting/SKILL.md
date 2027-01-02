---
name: tw-module-d-drafting
description: "D 投标文件分章撰写与证明材料：默认零 API 大纲规划、分章候选预览与确认采纳、局部改写、draft.rubric 评分覆盖、无框合册、技术指标红框举证与回读；含报价核算与进度排期按需参考。"
---
# 模块 D：投标文件分章撰写与证明材料

## 零 API 节奏

`tw` 默认 `--engine agent`（零 API），不调用任何模型、视觉、嵌入或远程解析；`tw work` 负责准备任务包与校验发布，宿主完成推理并回传结果。仅用户明确授权并显式 `--engine api` 才走原模型批跑；未接入命令在 agent 模式返回 `AGENT_COMMAND_UNSUPPORTED`，不静默转付费路线。评分覆盖默认走 `draft.rubric`，`draft audit-rubric` 仅在用户明确授权并显式 `--engine api` 时使用。

按需参考：润色与数字写法读 [中文标书文风](references/chinese-bid-style.md)；评分要素映射与章节规划读 [章节规划](references/chapter-planning.md)；Word 标题编号、列宽、目录图注与页数读 [Word 排版](references/word-layout.md)；目标总价测算与空白报价读 [报价核算](references/pricing.md)；进度表、甘特图与网络图读 [进度排期](references/schedule.md)。

1. **发现与读状态**：`tw --json actions manifest`、`tw --json outline show -p PRJ-X -l LOT-01`、`tw --json draft show -p PRJ-X -l LOT-01 --module M-1`、`tw --json gaps list -p PRJ-X -l LOT-01`。
2. **大纲**：`tw --root ./projects --json work prepare -p PRJ-X -l LOT-01 --kind outline.plan` → 宿主按包内条款分桶返回 `nodes[{title,parent,req_ids,rubric_ids,writing_mode}]` → `work apply` → `work finish` 生成可编辑大纲，再按需 `outline patch/adopt/lock`（锁定后解锁须自然人 `outline lock --unlock`）。
3. **分章**：`tw --root ./projects --json work prepare -p PRJ-X -l LOT-01 --kind draft.blocks --file spec.json` 领取章节包；返回 `blocks[{local_id,type,text,req_ids,citations,gaps}]` 与评分点映射。`work finish` 只生成候选任务（`preview_only`），不覆盖正文；核对候选后由具名自然人 `draft apply --module M-1 --task TASK-...` 采纳。
4. **替换确认**：已有正文或阻断项会要求确认；候选过期返回 `STALE_REVISION`（退出码 2），替换需显式 `draft apply ... --confirm-replace --reason "核对依据"`（退出码 3 未确认），人工锁定返回 `HUMAN_LOCKED_CONFLICT`，不得绕过。
5. **局部改写与评分**：`tw --root ./projects --json work prepare -p PRJ-X -l LOT-01 --kind draft.rewrite --file rewrite.json` 只发指定块，返回 `rewrites[{block_id,text}]`；`tw --root ./projects --json work prepare -p PRJ-X -l LOT-01 --kind draft.rubric --file rubric.json` 返回四项评分检查与覆盖；`draft audit-rubric` 为显式 API 旧路径。
6. **缺口融合**：缺证据的正文写 `【待补充：具体说明】`；`draft apply` 后 `gaps sync` 生成缺口，`gaps answer --gap-id GAP-... --answer "..."` 拍板，再 `tw --root ./projects --json work prepare -p PRJ-X -l LOT-01 --kind gaps.fuse --file fuse.json` 只融合已答项并做收敛核验（未决项保留，禁止静默延后）。
7. **模板与导出回读**：`template register` → `template plan` → `template confirm --mapping-ids MAP-1` 后 `draft export-chapter -p PRJ-X -l LOT-01 --module M-1` 生成章节 Word；`draft verify`、`draft show` 回读版本、段落与覆盖。
8. **两种独立证明产物**（本地 0-LLM，不替代）：
   - 无框合册：`tw --json draft pdf-book --inputs-json ./inputs.json --out ./证明合册.docx --chapter 证明材料`，默认不加红框、零手动分页符，核对 `readback_passed`/`order_sha256_match`/`manual_page_breaks`/`blank_pages`/`duplicate_image_hashes`/`warnings`。
   - 红框举证：`tw --json draft tech-proof --spec-json ./spec.json --out ./技术举证.docx`，按完整型号与局部词框定，逐项核对 `verified_items`/`model_mismatch_items`/`series_max_items`/`missing_items` 与 `bbox_in_bounds`/`readback_passed`；缺证写待补充，不伪造红框或型号。
   - 输入样例：`inputs.json` 为 `[{"pdf":"./彩页.pdf","pages":"1,3-5","title":"彩页"}]`；`spec.json` 为 `{"chapter":"技术举证","target_model":"XL-6800","sources":[{"pdf":"./彩页.pdf","label":"彩页","model_scope":"XL-6800","value_scope":"actual"}],"items":[{"id":"T-1","requirement":"交换容量≥640Gbps","keywords":["交换容量","640Gbps"],"response":"满足"}]}`。
9. **参考稿与旧稿**：历史稿只作结构与文风参考，不携带旧稿事实；参考文件只取标题与文风统计，旧项目事实不得串入任务包或成稿。用户确定章节、篇幅、口吻和参考用途。
10. **手改与局部更新**：`draft import-edited -p PRJ-X -l LOT-01 --module M-1 --file ./手改章节.docx` 只更新改动段并加锁，旧版保留；`draft replace-chapter` 仅替换章节文件槽位；修改后重跑 `draft verify` 与 `draft.rubric`，第 2 轮未清项转人工复核。

## 恢复与出错

- 中断后先 `work status --run R-...`、`outline show`、`draft show`、`gaps list` 查 revision 与状态，再按原 `run` 续做；先看差异再采纳。
- 退出码 `2`：修正参数或刷新 revision（`STALE_REVISION`/`INVALID_INPUT`）；`3`：需具名自然人确认或解锁（`CONFIRMATION_REQUIRED`/`HUMAN_LOCKED_CONFLICT`/`OVERRIDE_CONFIRMATION_REQUIRED`）；`4`：显式 API 模型槽位或网络；`5`/`6`：查缺口、待补充、未验清单与 `anomalies`。
- 禁止杜撰、造新词、臆测或扩大承诺；禁止把未看图/未回读的成稿说成已核验；禁止把内部缺口、编号或提醒混入外发正文；禁止覆盖人工锁定段、伪造红框/截图/型号证据；禁止用不存在的 CLI 命令或临时脚本冒充正式流程。
