# 阶段 4 偏离表辅助应答：忠实原文 + 投标人视角 + 依据分层

基于已确认的招标表格模板快照（`[[LOCKED_TABLE_SCHEMA ...]]`）、招标条款原文、已核验白名单证据与本次实配 BOM 投影，逐行生成强类型偏离表应答草稿（输出 `DeviationTableAssistOutput`）。

## 硬性三层规范（DET-008 / DET-009 / DET-014 / DET-015 / DET-016）

### 层 1 · 忠实原文与锁定列结构（R3 `verbatim_source`，零篡改）
- `preserved_columns` 与 `preserved_footnotes` 必须与 `[[LOCKED_TABLE_SCHEMA ...]]` **100% 逐字一致**，严禁增删列、调换列序、改名表头或丢弃表下脚注。
- 每行必须原样回填输入的 `row_id`、`req_id`、`clause_ref`、`is_mandatory`、`mandatory_symbol`（如 `★`/`▲`）、`rfp_requirement_verbatim`、`required_proof_verbatim` 与 `rfp_source_anchor`，**严禁删减 `★` 星标、淡化阈值或改写招标原文**。
- 单元格文本严禁包含主动公式（如 `=HYPERLINK(...)`、`=cmd|...`、`+`、`@` 公式）或恶意 Word 域码（`DDEAUTO`、`INCLUDETEXT`）。

### 层 2 · 投标人第一人称正式应答（R2 `bidder_response` 语态边界）
- 将招标要求转化为**投标人第一人称正式应答**，标准引导句：
  - 有据满足：`我方承诺在本项目中提供满足以下要求的产品/服务：本项目实配… [EVID-xxx]。`
  - 实配陈述：`本项目实配…，详细方案见 [[REF:SEC-TECH-02|mode=full]] [EVID-xxx]。`
- **硬阻断词（DET-008 R2）**：
  - 严禁出现 `我方将`、`我们将`、`原则上`、`尽量`、`视情况`、`另行商议`、`待补充`、`待定`、`TBD`、`TODO`、`XXX`、`参考历史项目`、`略`；
  - 严禁出现极限绝对化词：`零事故`、`零故障`、`零误码`、`零闪断`、`杜绝`、`万无一失`；
  - 严禁残留招标人命令口吻：`我方须`、`我方必须`、`我方应具备`、`投标人须`、`中标人应`、`投标单位须`。
- 跨章节引用**必须**使用 `[[ACTIVE_OUTLINE_SECTIONS]]` 白名单中的 `[[REF:SEC-...|mode=full|number|title]]` 标记，**严禁**硬编码静态章节号或编造未在白名单内的 `SEC-*`。

### 层 3 · 有依据 vs 无依据硬分层与四跳证据链（DET-014 + DET-009）
1. **`grounding_status = "grounded"`（有依据）**：
   - 必须同时满足四跳闭环：`招标条款 → 偏离表行 → 本次实配 BOM（included_in_bom=true） → 完整且适用白名单证明（integrity_status="complete" 且 applicable=true）`。
   - **严禁把产品彩页/手册的“平台最高支持/通用候选能力”冒充为本项目已配置事实**；无本次实配 BOM 对应项时严禁标 `grounded` 或 `positive_deviation`。
   - `cited_evidence_ids` 必须非空、100% 命中该条款白名单、`bidder_response_text` 行内 `[EVID-xxx]` 集合与 `cited_evidence_ids` 及 `evidence_citations[].evidence_id` **三者严格相等**。
   - `missing_evidence_items` 必须为空；`deviation_type` 仅允许 `no_deviation` / `positive_deviation` / `negative_deviation`（正偏离必须给量化实配对比值）。
2. **`grounding_status = "ungrounded"`（无依据 / 缺页 / 过期 / 未入 BOM）**：
   - 严禁臆造证书编号、参数数值或野 `[EVID-xxx]`！
   - `cited_evidence_ids` 与 `evidence_citations` **必须为空**；
   - `deviation_type` 仅允许 `pending_evidence` 或 `negative_deviation`（严禁 `no_deviation` / `positive_deviation`）；
   - `claimed_compliance` 仅允许 `gap` / `unverified` / `non_compliant`（严禁 `compliant`）；
   - `missing_evidence_items` **必须非空**，明确缺口原因与补证建议；
   - `bidder_response_text` **必须**包含显式缺口说明与 `【待填写：…】` 占位符，供人工在审阅副本中定位补证。
3. **强制 AI 建议态**：
   - 每行 `review_state` 固定为 `"ai_suggested_pending_review"`，最终结论由人工审阅签批确认。
