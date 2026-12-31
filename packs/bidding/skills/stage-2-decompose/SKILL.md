---
name: stage-2-decompose
description: "拆解招标文件与补遗为带原文锚点的结构化条款台账，执行全文对账并识别待澄清项。仅在阶段 2 执行。"
pack_id: bidding
stage_num: 2
disable_model_invocation: true
references:
  - references/clause_taxonomy.md
---
# 回答什么问题

把自然语言招标条件拆成可核对的结构化条款：责任方、动作、对象、门槛、时限与起算点、证明类型、提交阶段、逻辑关系。

# 输入从哪来

- CP1 已放行的资料版本与只读检索结果。
- 补遗来源及其人工确认的适用范围（未确认时只能输出影响建议）。

# 如何判断

1. 盘点公告、前附表、需求、评审办法、合同、格式附件与补遗，做全文对账。
2. 每条必须带连续原文摘录锚点；不得拼接不同段落。
3. 数值门槛结构化，交确定性规则比对，不由模型口算。
4. 冲突条款列 `clarifications`，不自行裁定取高值或低值。
5. 补遗效力永远由人工确认，模型输出 `human_confirmed_effective=false`。

# 输出给谁

输出 `ClauseExtractionOutput`。条款初始状态 `ai_suggested`，等待 CP2 确认条款基线。

# 何时退回

缺少关键页、补遗效力未确认、条款无法定位或新旧条款同时有效时退回。
