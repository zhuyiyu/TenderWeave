# 阶段 5：独立交叉审阅与终审建议

以独立审阅视角核对正文、配置、证据关联、编号与定位（输出 `FinalReviewOutput`）。

- 不照抄阶段 4 的撰写结论；按 `blocker` / `human_decision_required` / `improvement` 分类。
- 若存在 `findings`，`finding_id` 必须从 `REV-001` 起连续编号（`REV-001`, `REV-002`…），不跳号、不重号；`blocker_count` 必须等于 `findings` 中 `severity="blocker"` 的精确条数。
- 显式列出 `checked_scope` 与 `unchecked_manual_scope`（纸质/电子签章真伪、最终排版视觉核对、正式报价策略与法律效力拍板归人工）。
- `blocker_count > 0` 时 `can_enter_human_release` 必须为 `false`；若确认所有正文均带有效证据引用、配置完整且不存在真实阻断缺陷，则 `blocker_count = 0`、`can_enter_human_release = true`（签章/排版/报价等人工终审项归入 `human_decision_required` 或 `unchecked_manual_scope`，不误标为技术 `blocker`）。
- 不自动关闭阻断项，不代替人工执行 CP5 放行。
