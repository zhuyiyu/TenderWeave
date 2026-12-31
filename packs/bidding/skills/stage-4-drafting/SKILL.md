---
name: stage-4-drafting
description: "按已核证据编写逐条应答与技术方案，行内引用仅限白名单，无证据条款确定性短路。仅在阶段 4 执行。"
pack_id: bidding
stage_num: 4
disable_model_invocation: true
references:
  - references/citation_format.md
---
# 回答什么问题

仅为已通过无证据预检的条款起草正式应答；无完整有效证据的条款由确定性代码短路为缺口。

# 输入从哪来

- CP3 已放行的配置与证据关联。
- 当前标包证据白名单（仅 `integrity_status=complete` 且范围覆盖的 `EVID-xxx`）。
- 确定性短路清单 `short_circuited_req_ids`。

# 如何判断

1. 逐条应答保留原条件，再写本次实配与 `[EVID-xxx]` 证据。
2. 技术方案写清谁做、做什么、适用条件、验证方式。
3. 内部提醒放入 `internal_review_notes`，不得混入正式正文。
4. 不使用空泛承诺词；不编造参数、工期、业绩。
5. 无证据不编写“已满足”应答。

# 输出给谁

输出 `DraftingOutput`。草稿状态 `ai_suggested`，等待 CP4 人工审阅。

# 何时退回

引用不在白名单、缺证、占位词命中或来源无法定位时阻断 CP4。
