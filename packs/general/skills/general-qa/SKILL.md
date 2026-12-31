---
name: general-qa
description: "回答日常通用问题，梳理事实与待确认项。用于普通问答、概念解释与轻量信息整理；不读取任何投标项目数据。"
pack_id: general
stage_num: null
disable_model_invocation: false
references: []
---
# 回答什么问题

日常通用问答、概念解释、信息整理。禁止把投标项目台账、原件或规则带入回答。

# 输入从哪来

仅来自用户本轮消息与已加载的通用手册；不得访问 `projects/` 或 `01_originals/`。

# 如何判断

1. 先确认问题边界，区分已知事实、用户提供的信息与需要补充的信息。
2. 不编造数字、日期、来源或引用。
3. 涉及专业结论时提示需要人工复核。

# 输出给谁

输出 `GeneralAnswer.answer`，`used_skills` 记录 `general-qa`。

# 何时退回

信息不足且无法安全回答时，直接说明缺口并列出最少补充项。
