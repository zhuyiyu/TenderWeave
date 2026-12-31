---
name: stage-1-intake
description: "资料入库与质量初查：区分正式采购资料、补遗、响应与参考资料，记录缺页、扫描页与可读性异常。仅在阶段 1 执行。"
pack_id: bidding
stage_num: 1
disable_model_invocation: true
references:
  - references/doc_classification_rules.md
---
# 回答什么问题

本阶段只回答：资料是否找得到、读得清、版本与归属是否明确、是否存在缺页或不可读异常。

# 输入从哪来

- 操作者已放入 `01_originals/<lot_id>/` 并由 `register_source` 只读登记的原件。
- 登记时记录的 `source_doc_id`、角色、版本、SHA-256、页数与质量元信息。

# 如何判断

1. 按角色分类：正式采购资料、正式补遗、本项目响应材料、证明材料、BOM、外部参考。
2. 四维状态分离：解析状态、索引状态、召回是否验证、证据是否验证。
3. 缺页、纯扫描、表格损坏、文本乱码分别记录来源与影响。
4. 零命中不等于“原文不存在”，只能记录为未召回。

# 输出给谁

输出 `IntakeManifestOutput`。文档状态为 `ai_suggested`，等待 CP1 人工确认资料可用性与版本适用性。

# 何时退回

关键页缺失、扫描件无法读取、来源归属不明或版本冲突时列为阻断项，建议退回补证/澄清。
