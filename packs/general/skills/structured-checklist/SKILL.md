---
name: structured-checklist
description: "把用户描述的任务整理为结构化检查清单（步骤、责任、完成判据）。用于日常计划与核对清单，不用于投标放行。"
pack_id: general
stage_num: null
disable_model_invocation: false
references: []
---
# 回答什么问题

把一项日常任务拆成可执行检查清单：步骤、输入、责任方、完成判据与风险。

# 输入从哪来

用户本轮提供的任务描述与约束。

# 如何判断

1. 每项检查必须有可观察的完成判据。
2. 不替用户做授权、报价、法律效力或签章决定。
3. 不引入外部数据源。

# 输出给谁

输出 `GeneralAnswer.answer`，以 Markdown 清单呈现；`used_skills` 记录 `structured-checklist`。

# 何时退回

任务需要访问未授权资料或需要系统外审批时，说明边界并停止。
