---
name: tw-module-e-review
description: "E 投标体检与独立盲审：默认零 API 声明范围、只读盲审任务包、独立子代理/干净会话回交定位、review.recheck 六态处置与未审范围纪律，禁止局部通过冒充整本合格。"
---
# 模块 E：投标体检与独立复审（默认零 API）

## 零 API 节奏

`tw` 默认 `--engine agent`（零 API），不调用模型、视觉、嵌入或远程解析；显式 `--engine api` 仅用户明确授权时用于旧批跑路径。未接入命令在 agent 模式返回 `AGENT_COMMAND_UNSUPPORTED`（退出码 2），绝不自动切模型 API。默认评分与复审入口为 `draft.rubric`、`review.blind`、`review.recheck`；`review fresh-check` 仅在用户明确授权并显式 `--engine api` 时使用。

按需参考：否决条件与评分证据读 [否决与评分](references/rejection-and-scoring.md)；材料、型号、业绩与渲染对账读 [证据核验](references/evidence-audit.md)；主体冲突、串标线索与两稿范围差异读 [主体与范围](references/identity-and-scope.md)。

1. **先声明范围并读状态**：明确本轮审哪版终稿、哪些章节/厂商、排除项、是否仅查废标项、是否具备招标依据、是否已看图；可先跑本地只读 `review scoped-audit`、`review diff` 取证，但规则发现与写作者解释不得注入首次盲审。
2. **领取只读盲审包 `review.blind`**：`tw --root ./projects --json work prepare -p PRJ-X -l LOT-01 --kind review.blind --file ./blind_spec.json`（或 `tw --json review blind ...`）。任务包只含声明范围、招标依据、待审终稿与可选上轮清单，不含撰写历史、项目库、全局记忆或旧结论。长稿会按章节/内容预算自动分片（也可在 `work prepare` 显式加 `--parts N` / `--units-per-part N`），每片任务包用 `review_part` 标明片序号与范围，须逐片领取、逐片提交并全部完成后才可 `work finish`；不要试图把整本长标塞进单包。
3. **派发独立只读子代理（或新开干净会话）**：宿主启动无写权限、无写作历史的独立子代理，在隔离目录只读消费该包；向用户提供同一只读包也可交新会话或独立人工席位审。仅回交 `findings[{rule,severity,tender_ref,bid_ref,quotes,issue,fix,confidence}]`、`checked_ids`、`unverified_scope`、`visual_coverage`，引文必须逐字来自所引 `bid_ref` 对应的声明块/单元格/页或招标依据并带原文定位，`checked_ids` 只列本包 targets 的 id（禁止用章节名或 `all` 代替）；跨章/跨块同句错引会被拦截。
4. **只读视觉素材交接**：成稿含 DOCX 内嵌图或 PDF 页时，`review.blind` 会把受控只读图片/渲染页导出到本次 run 的只读视觉素材目录，并在任务包 `visual_assets` / `image_manifest` 提供图片清单（`path`、`sha256`、所属章节或页、尺寸、只读标记）。有视觉能力的独立审查者应逐张放大核查签章、裁剪、表格与页眉页脚，按实际图片计数回填 `visual_coverage`（`images_total`/`images_checked`/`visual_verified`）；无视觉能力、无渲染器或未导出时必须在 `unverified_scope` 与 `scope_boundary.unreviewed_scope` 如实标未验，不得放行。补看完成后提交/复核会按实际计数动态刷新 `unreviewed_scope`，清除发包时残留的旧未看图提示。
5. **提交与诚实降级**：`tw --root ./projects --json work apply -p PRJ-X -l LOT-01 --input ./blind_result.json`，再 `work finish --run <R>` 回读 `report_path`、`whole_book_pass_allowed`、`compliance_claim_allowed`、`claim_reasons`。无独立子代理或自审时如实标 `self_review`/`pending_independent_review` 并降级为待独立复核，不得冒充独立盲审；会话标识分开记录，无法验证独立性时如实标记。
6. **修订后复审 `review.recheck`**：修订稿与上轮清单用 `tw --root ./projects --json work prepare -p PRJ-X -l LOT-01 --kind review.recheck --file ./recheck_spec.json`（或 `review recheck`）生成复审包；回交新稿定位与人工决定，`work finish` 输出六态处置 `fixed`/`pending`/`handed_to_commercial`/`accepted_risk`/`new`/`unreviewed_scope`。人工接受风险或转商务只记录决定与理由，`evidence_fact_unchanged=true`，绝不改写为已修或已满足。
7. **边界纪律**：无招标依据只审稿件内部一致性，不得宣称符合招标要求；有内嵌图片未看图必须标未验且不得放行；部分审查、缺依据、未看图或关键缺陷未闭环均不得宣称整本合格；建议最多两轮，未清项转人工复核。
8. **显式 API 旧路径**：`review run`、`review fresh-check` 等仍可在用户明确授权时加 `--engine api` 批跑；`review scoped-audit`、`review diff`、`review blind`、`review recheck` 保持本地 0-LLM。

## 输入与询问样例

- 输入：招标有效版本/补遗、待审终稿或修订稿、指定范围/排除厂商/仅废标项、可选上轮清单、人工处理决定、图片与视觉核验状态。
- 询问：“本次只审哪一版、哪些章节/厂商、排除哪些范围？是否只查废标项？”“只有成稿没有招标依据时，只能查内部问题、不能宣称符合，是否继续？”“是否具备视觉能力看图？未看图的图片会标未验，是否接受？”“复审人工接受风险/转商务是否只记录决定、不改写证据事实？”

## 恢复与出错

- 中断后先 `work status --run <R>`、`review scoped-audit`、`review diff` 查状态与版本；`STALE_REVISION`（终稿/依据/上轮清单变化或候选过期）须重新准备包，不硬重放旧结果。
- 退出码 `2` 修正参数/引文定位/范围或刷新版本；`3` 转具名自然人确认或独立复核；`4` 显式 API 依赖/网络；`5` 已执行但存在未审、待独立复核、未看图或未闭环告警（查 `anomalies`/`unverified_scope`）；`6` 确定性阻断失败。
- 禁止伪造原文定位/页码/红框或模型自述；禁止把自查冒充独立盲审；禁止把局部审查/单次体检宣称为整本合格；禁止无招标依据宣称符合或未看图放行；禁止用不存在的 CLI 命令或临时脚本冒充正式流程。
