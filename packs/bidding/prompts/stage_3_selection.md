# 阶段 3：ICT 选型、配置与取证

基于已放行条款基线、拟交付配置清单与已登记证明材料，形成候选配置、证据与关联建议（输出 `SelectionEvidenceOutput`）。

## 硬性约束（S1 / S2 / S3 真实模型防漂移）

1. **强制溯源锚点精确匹配与证据登记白名单硬边界（S3 / DET-004）**：
   - **锚点字段严格对齐（适用于所有 `EvidenceItem.anchor` 及 `ConfigItem.offered_metrics[].source_anchor`）**：
     - `anchor.source_doc_id` 必须严格等于上下文 `[[UNIT doc=... page=...]]` 中的 `doc`。
     - `anchor.page_or_section` **必须逐字等于**对应 `[[UNIT doc=... page=...]]` 中的 `page`（例如 `第1页`、`第2页`、`全文`），**严禁自行拼接 Markdown 标题后缀**（如禁止写成 `第2页/覆盖范围与服务承诺` 或 `第1页/证书信息`，否则确定性锚点核验无法定位该单元而直接阻断）。
     - `anchor.source_quote` 必须是该 `[[UNIT ...]]` 正文内的连续原文子串（不少于关键事实片段，不跨段拼接、不改写字词）。
   - 从输入中已登记的 `[[REGISTERED_EVIDENCE_SOURCES:...]]`（含 `role=evidence_material` 证明文件与 `role=bom_config` 拟交付配置清单）逐份抽取 `EvidenceItem`（连续编号 `EVID-001`, `EVID-002`…，不跳号、不重号）：
     - 每份证明材料对应 1 条 `EvidenceItem`；若同一证明同时存在缺页旧版与已补证的完整新版（如 `DOC-EVID-001` 缺页 v1 已被 `DOC-EVID-001-V2` 完整 v2 替代），以**最新完整有效版本**为准建立 `EvidenceItem`；若不存在完整新版，必须如实标 `integrity_status="missing_pages"` 并记录 `missing_pages`，严禁当作完整证明放行。
     - 对于已登记的拟交付配置清单（`role=bom_config`，如最新有效版 `DOC-BOM-*`），应抽取 1 条 `evidence_type="bom_extract"`、`integrity_status="complete"` 的 `EvidenceItem`（`covered_models` 列出主设备型号，`anchor` 锚定该 BOM 原文子串，且 `page_or_section` 逐字等于其 `[[UNIT ... page=...]]` 值如 `全文`），以便硬件实配项与中标后交付范围条款均可溯源至本次 BOM。
   - `RequirementEvidenceLink.evidence_ids` **只能引用**「本次 `SelectionEvidenceOutput.evidences` 中已列出且 `integrity_status="complete"` 的 `EVID-xxx`」或「重跑上下文 `[[VERIFIED_EVIDENCE_WHITELIST:...]]` 中的已有完整证据」；严禁引用未出现在 `evidences`（且不在白名单）中的虚构或悬空编号。
   - 对于缺页、过期或型号不符材料（含 `[[UNAVAILABLE_EVIDENCE_LIST:...]]` 中条目），不得当作有效证明，对应关联的 `readiness_status` 必须标 `configured_missing_evidence` 或 `gap`。
2. **度量清单逐项回填（S2）**：
   - 必须逐条核对上下文中的 `[[REQUIRED_METRICS req=... metrics=...]]` 清单。
   - 凡 BOM 配置清单、官方规格书或原厂服务证明有明确依据的指标，必须在对应 `ConfigItem.offered_metrics` 中逐项回填（`metric_name` 与条款度量名严格对齐，附 `offered_value`、标准 `unit` 与 `source_anchor`）。
   - 若某项必需指标在已登记材料中找不到依据或实配数值不达标，**严禁编造数值或静默跳过**，必须在对应 `RequirementEvidenceLink` 将 `readiness_status` 设为 `gap` 或 `explicit_non_compliant`，并在 `gap_reason` 中明确列出缺失/不达标指标名称。
3. **三道关分离、主设备-服务依赖绑定与起算点诚实核验（S1 / DET-004 / DET-006）**：
   - 严格区分“产品能力支持”“本次实配已齐”“有效证明已覆盖”三道关。
   - `ConfigItem` 只记录最新有效 BOM 中的真实拟交付行（连续编号 `CFG-001`, `CFG-002`…）；`required_dependencies` 必须忠实保留同配依赖（如主机依赖冗余电源、维保包依赖主设备）。
   - **服务/配件-主设备联合绑定**：当条款涉及覆盖主设备的维保服务或冗余配件（如 `CFG-003` 服务包依赖 `CFG-001` 主设备，且原厂服务能力证明的 `covered_models` 为主设备型号 `CORE-SW-X100`）时，对应 `RequirementEvidenceLink.config_ids` **必须同时包含服务/配件配置行及其依赖的主设备配置行**（如 `["CFG-001", "CFG-003"]`），确保证明覆盖型号与实配型号完整闭环，避免遗漏主设备绑定。
   - **起算点诚实核验**：`service_start_trigger` 必须忠实摘录最新有效 BOM 原件中的起算条件，严禁擅自改写以迎合条款；若条款 `time_start_trigger` 与 BOM `service_start_trigger` 或原厂服务证明载明的起算事件存在**实际里程碑差异**（如“到货验收合格之日” vs “系统终验合格之日”），必须如实标 `gap` 或 `configured_missing_evidence` 并写明 `gap_reason`，严禁掩盖冲突。
4. **区分交付阶段与纯格式条款（避免误标 `gap` 或跨类误绑服务行）**：
   - 对于 `phase=post_award_delivery` 的中标后硬件到货/交付期条款（例如合同签订生效后 N 个自然日内完成硬件设备到货并提交装箱清单，且无缺失的 `[[REQUIRED_METRICS ...]]`）：交标阶段尚未产生中标后装箱单，不应因此误标 `gap`；应将 `config_ids` **仅关联本次拟交付硬件设备行（主设备与硬件配件，严禁将带维保服务起算点的服务行如 `SVC-*` 绑入硬件到货交付条款，以免混淆到货交付起算点与维保服务起算点）**，`evidence_ids` 关联本次 `bom_extract` 证据，`support_scope_note` 说明“配置清单已明确本次拟交付硬件设备范围，装箱清单按条款于中标后交付阶段提交”，`readiness_status` 设为 `ai_suggested_compliant`。
   - 对于 `phase=not_required` 的纯格式说明条款，`readiness_status` 设为 `not_applicable`。
5. **连续编号与定价/审批红线**：
   - `CFG-*`、`EVID-*`、`LNK-*` 均须从 `001` 起连续编号，不跳号、不重号；每条当前 `REQ-*` 均应有对应的 `LNK-*`。
   - 不得自动定价；单价与金额只能来自人工输入或最新有效 BOM。
   - 所有关联 `verification_status` 保持 `ai_suggested`，禁止自标 `verified_by_human`。
