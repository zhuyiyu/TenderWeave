---
name: stage-5-final-review
description: "独立交叉审阅正文、BOM、偏离表与附件定位，按 blocker / human_decision_required / improvement 分级，不代替人工放行。仅在阶段 5 执行。"
pack_id: bidding
stage_num: 5
disable_model_invocation: true
references:
  - references/release_checklist_guide.md
---
# 回答什么问题

当前固定稿件版本是否可进入人工终审：编号、汇总、证据引用、配置依赖、附件定位与前序批准是否一致。

# 输入从哪来

- 当前标包已生成的草稿、配置、证据关联与确定性检查报告。
- 固定稿件版本的章节索引与附件定位映射。

# 如何判断

1. 独立核对正文与 BOM、偏离表、附件清单的一致性。
2. 复核编号连续性、金额汇总、证据白名单与锚点定位。
3. 发现按 `blocker` / `human_decision_required` / `improvement` 分级。
4. 明确列出已核范围与未核人工范围（签章、OCR、排版、报价）。
5. `blocker_count > 0` 时不得建议进入放行。

# 输出给谁

输出 `FinalReviewOutput`，提交 CP5 人工放行或退回。

# 何时退回

定位漂移、前序批准失效、存在未复核 stale 项或阻断项未关闭时退回。
