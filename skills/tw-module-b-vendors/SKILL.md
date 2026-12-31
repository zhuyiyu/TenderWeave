---
name: tw-module-b-vendors
description: "B 厂商、选型与原厂备料：九维查漏、要求—来料—入稿三方对照、材料批次分层与换厂/函件边界。"
---
# 模块 B：厂商、选型与原厂备料

## 输入

- 招标要求、已有催料单、已收厂商材料与可选投标稿；厂商名称/编号与目标条款范围。
- 材料批次：新报告、彩页、函件、截图等；需识别来源页段、主体、有效期与版本。
- 两个及以上项目基础信息与两类函件母版（多项目批填）；新批次与已有材料目录（批次核验）。
- 明确用户只查不改、只列清单，或要求生成/更新/导出。

## 询问样例

- “要催哪些厂商、哪些条款？你已有催料单里哪些项必须保留、不能删？”
- “目前只做对照清单，还是要把回稿解析并更新到投标稿？”
- “换厂后旧授权/售后函是否作废、哪些通用资料可沿用、哪些需要重开？”
- “函件批填要用哪两个项目的基础信息和哪两类母版？未知字段如何处理？”

## 执行命令

默认零 API（`--engine agent` 默认开启，全程零外网、零模型调用；宿主 Agent 自身推理，不使用模型槽位，不写 `llm_invocation_logs`）：先跑九维选型 `work prepare --kind vendors.match` → 人工确认后 `vendors create`/`vendors assign --confirm` → `vendors register-return` 零 API 来料登记（sha256 去重、查主体/品牌/项目/标段）→ `work prepare --kind vendors.verify` 发包核验 → `vendors verify-report` 回读证据 ID 与失效台账。仅当用户显式要求模型批跑时才传 `--engine api` 走旧路径（如 `upload-return` 默认 agent 模式拒绝并提示 `--engine api`）。

方法纪律：按九维查漏——产品资料、资质能力、配置清单、偏离表及原文、授权、服务维保、实施方案、人员业绩、报价配合；内部另列由谁出具、谁供素材、谁签章、是否已入稿。做“要求—来料—入稿”三方对照，状态分未收到、收到未入稿、已入稿不符、已满足、无法判断；用户指定必留项不删，**已收未入稿归编标人漏插、不催厂**，只对确实需厂商处理的事项建议催料；**对外催料/发函前必须先获用户确认**。产品上限、可选配置与本次实配分开，系列上限不能证明实配。

- 厂商与备料单（本地限定）：
```bash
tw --json vendors list -p PRJ-X -l LOT-01
tw --json vendors create -p PRJ-X -l LOT-01 --name "原厂A"
tw --json vendors assign -p PRJ-X -l LOT-01 --vendor V-1 --req-ids R1,R2 --confirm
tw --json vendors export-pack -p PRJ-X -l LOT-01 --mode request --out ./备料单.docx
tw --json vendors export-tracker -p PRJ-X -l LOT-01 --out ./核对表.xlsx
```
- 零 API 选型与回稿证据闭环（默认 `tw work` 节奏，宿主完成推理后 `--input` 提交，绝不自动建厂或覆写既有清单）：
```bash
tw --json work prepare -p PRJ-X -l LOT-01 --kind vendors.match
tw --json work apply -p PRJ-X -l LOT-01 --input ./match_result.json
tw --json work finish -p PRJ-X -l LOT-01 --run R-XXXX
tw --json vendors create -p PRJ-X -l LOT-01 --name "原厂A"
tw --json vendors assign -p PRJ-X -l LOT-01 --vendor V-1 --req-ids R1,R2 --confirm
tw --json vendors register-return -p PRJ-X -l LOT-01 --vendor V-1 --file ./回稿.docx --bidder-name "甲公司" --brand H3C
tw --json work prepare -p PRJ-X -l LOT-01 --kind vendors.verify --source-doc-id DOC-XXXX
tw --json work apply -p PRJ-X -l LOT-01 --input ./verify_result.json
tw --json work finish -p PRJ-X -l LOT-01 --run R-YYYY
tw --json vendors verify-report -p PRJ-X -l LOT-01 --vendor V-1
tw --json vendors verify -p PRJ-X -l LOT-01 --pack-file ./备料单.docx --tracker-file ./核对表.xlsx
```
  - `vendors.match` 需先 `tender confirm-scope` 确认招标范围；返回 `candidates`（系统编号 `VMC-xxx`）、`nine_dim_checklist` 九维清单、`missing_items`、`prep_suggestions`（待人确认），不改 `vendor_parties`/`vendor_assignments_v11`；用户自拟清单仅只读保留在 `kept_user_checklist`。严格校验 `dimension` 九维、`model`/`vendor_name`/`reason`/`material_kind`/`owner`/`missing`；伪造 `candidate_id`、越界条款、漏片退出 `2`。
  - `register-return` 零 LLM 登记并落受管原件，`duplicate_files` 去重不推进 `intake_revision`；主体/品牌/项目编号/标段冲突件进 `pending_review_files`（`must_reissue`）。`vendors.verify` 前须先 `register-return`（`--file` 或 `--source-doc-id` 指向已登记回稿），按厂商×版本×页段×关联条款发包；扫描无字页（`unread_expected=true`）只准放 `unread`；`quote` 逐字出自当页，`satisfied` 严格核型号、数值单位与达标、有效期（不早于投标截止）、`issuer` 与原厂主体一致、项目编号/标段/投标主体一致、检测报告不被承诺函替代、实配不被系列上限冒替——任一适用性错误整片拒收退出 `2`。合格证据落 `evidences`（稳定 `EVD-...` ID）与 `coverage_refs`/`verified_facts`，冲突/待核单列 `conflicts_pending_human`，换厂自动作废旧证据并在 `verify-report`/`work status`/`reconcile` 回读 `invalidated_evidence`。
- 三方对照标准命令（本地 0-LLM，仅 `--root`，只读不改；先看 `counts` 五态计数与 `summary_zh`）：
```bash
tw --root ./projects --json --fields counts,summary_zh,quality_gate vendors reconcile -p PRJ-X -l LOT-01 --vendor-dir ./厂商来料 --bid-docx ./在编投标稿.docx --user-checklist ./自拟催料单.md --out ./三方对照.md
```
  - 不传 `--vendor-dir` 时自动物化库内已登记可读来料对照并附 `evidence_ledger`/`evidence_ids`/`stale_evidence_ids`/`registered_unread_files`（只有扫描无字件时标 `undetermined` 不误催）。五态：`not_received`（未收到，唯一进入 `vendor_request_list` 催料，对外催料前须用户确认）、`received_not_in_bid`（收到未入稿，归编标人漏插不催厂）、`in_bid_evidence_mismatch`（已入稿不符）、`satisfied`（已满足）、`undetermined`（无法判断；未传 `--vendor-dir` 不误判未收到、不误催）；每项含 `req_id/clause_path/status/vendor_source/bid_location/owner/next_action`。
  - 自拟催料单（md/txt/docx）全部原文保留在 `user_must_keep`（绝不删除），另列 `ownership_disputes`/`missing_from_checklist`/`duplicate_in_checklist`；默认零落盘，`--out` 不覆盖输入/数据库（冲突、路径穿越、空 `--vendor-dir` 均退出码 `2`）。
- 材料批次与函件批填（本地 0-LLM）：
```bash
tw --json vendors audit-batch --incoming-dir ./新批次 --existing-dir ./已有材料 --bid-docx ./投标稿.docx --current-bidder 甲公司 --current-brand H3C --current-project-code PRJ-X --current-lot LOT-01
tw --json vendors fill-letters --templates ./授权母版.docx,./售后母版.docx --projects-json ./项目资料.json --out-dir ./函件输出
```
  - `audit-batch` 严格只读：`renamed_duplicate`（记 `old_name`/`new_name`）、`exact_duplicate`、`replaced_version`、`new_item`；分层 `reusable_generic`/`bidder_bound`/`brand_bound`/`project_bound`/`lot_bound`，他主体/旧品牌/跨项目标段冲突进 `must_reissue` 且 `forbidden_cross_use: true`；OLE2（含 `.doc`/`.xls` 及改后缀 `.docx`）、损坏件与无文本层扫描 PDF 不标可复用，单列 `pending_review`/`unreadable_files`/`warnings`（`quality_gate=warn`），提示 OCR 或重传。
  - `fill-letters` 要求至少 2 个项目配置；极简正例（5 行 JSON，未知字段留空由回执列 `missing_fields`）：
```json
{
  "projects": [
    {"project_code": "PRJ-A", "project_name": "项目甲", "bidder_name": "甲公司", "tenderer_name": "招标甲"},
    {"project_code": "PRJ-B", "project_name": "项目乙", "bidder_name": "乙公司", "tenderer_name": "招标乙"}]
}
```
  - 禁忌反例：`{"projects":[{"project_code":"PRJ-A","project_name":"项目甲"}]}`（仅 1 个项目必报错；严禁把一个项目的名称/编号/日期串入另一项目，未知字段不得臆造）。
  - 批函先写独立暂存目录并逐份回读（非空、防串名、占位符状态、签章留空），确认目标不存在后无覆盖原子发布；任一份失败整批回滚零残留，目标已存在拒绝覆盖退出 `2`；缺字段仍落盘 `<待填：字段名>` 并告警退出 `5`，签章始终留空列 `signature_placeholders`。
- 材料复用与换厂（资产池列表/登记为本地限定，审计为本地 0-LLM）：
```bash
tw --json assets list --vendor 原厂A
tw --json assets add --vendor 原厂A --model S6730 --type brochure --title 彩页 --file ./彩页.pdf
tw --json assets bind -p PRJ-X -l LOT-01 --asset A-1
tw --json assets audit-reuse -p PRJ-X -l LOT-01
```
换厂前列出可沿用、待重开与受影响章节，旧授权不能证明新品牌；通用资料可跨标段复用，专用授权/售后函/人员业绩/签章函件不可串用。

## 恢复与续做

- 先查 `tw --json vendors list -p PRJ-X -l LOT-01` 与资产池状态；中断的批次带原 `task_id`/`intake_revision` 续查，避免重复建项或重复行。
- 新材料只更新受影响指标与关联章节；手改和人工锁优先，保留待核状态。
- 补料后重新导出备料单/跟踪表并跑 `vendors verify` 回读；批填后核 `missing_fields` 并人工补签章。

## 出错与禁止动作

- 退出码 `2` 修正参数或刷新 revision；`3` 转人类会话/自然人审批；`4` 查模型槽位或网络；`5`/`6` 先看告警与待核项；自愈重试最多 2 次。
- 禁止把产品上限、系列能力或近似型号当作本次实配；缺证不得标满足；禁止删除用户指定必留项、漏插误催或跨投标人复用专用材料。
- 禁止未经用户确认自动外发、催料、签章、报价或代签；禁止只查对照时用 `--out` 覆盖输入文件或数据库；禁止用不存在的 CLI 命令或临时脚本冒充正式流程。
