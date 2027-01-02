---
name: tw-module-b-vendors
description: "B 厂商、选型与原厂备料：九维查漏、选型证据、要求—来料—入稿三方对照、材料批次分层与换厂/函件边界。"
---
# 模块 B：厂商、选型与原厂备料

## 输入与执行节奏

- 输入：招标要求、已有催料单、已收厂商材料与可选投标稿；厂商与目标条款；批次新材料；两个及以上项目信息与函件母版；明确只查不改还是生成/更新/导出。
- 默认零 API（`--engine agent`，零外网、零模型、不写 `llm_invocation_logs`）：九维选型 `work prepare --kind vendors.match` → 人工确认后 `vendors create`/`vendors assign --confirm` → `vendors register-return` 登记来料（sha256 去重，查主体/品牌/项目/标段）→ `work prepare --kind vendors.verify` 核验 → `vendors verify-report` 回读证据与失效台账；仅用户显式要求批跑才传 `--engine api`。
- 方法纪律：按九维查漏——产品资料、资质能力、配置清单、偏离表及原文、授权、服务维保、实施方案、人员业绩、报价配合；另列出具/素材/签章/入稿责任。做“要求—来料—入稿”三方对照，状态分未收到、收到未入稿、已入稿不符、已满足、无法判断；用户必留项不删，**已收未入稿归编标人漏插、不催厂**，只对需厂商处理事项建议催料；**对外催料/发函前须用户确认**。选型与官网证据读 [选型与证据](references/selection-and-evidence.md)；配单、来料、催料与接入表读 [配单与来料](references/bom-and-materials.md)。

- 厂商与备料单（本地限定）：
```bash
tw --json vendors list -p PRJ-X -l LOT-01
tw --json vendors create -p PRJ-X -l LOT-01 --name "原厂A"
tw --json vendors assign -p PRJ-X -l LOT-01 --vendor V-1 --req-ids R1,R2 --confirm
tw --json vendors export-pack -p PRJ-X -l LOT-01 --mode request --out ./备料单.docx
tw --json vendors export-tracker -p PRJ-X -l LOT-01 --out ./核对表.xlsx
```
- 零 API 选型与回稿证据闭环（宿主完成推理后 `--input` 提交，绝不自动建厂或覆写既有清单）：
```bash
tw --json work prepare -p PRJ-X -l LOT-01 --kind vendors.match
tw --json work apply -p PRJ-X -l LOT-01 --input ./match_result.json
tw --json work finish -p PRJ-X -l LOT-01 --run R-XXXX
tw --json vendors register-return -p PRJ-X -l LOT-01 --vendor V-1 --file ./回稿.docx --bidder-name "投标人甲" --brand "品牌甲"
tw --json work prepare -p PRJ-X -l LOT-01 --kind vendors.verify --source-doc-id DOC-XXXX
tw --json work apply -p PRJ-X -l LOT-01 --input ./verify_result.json
tw --json work finish -p PRJ-X -l LOT-01 --run R-YYYY
tw --json vendors verify-report -p PRJ-X -l LOT-01 --vendor V-1
tw --json vendors verify -p PRJ-X -l LOT-01 --pack-file ./备料单.docx --tracker-file ./核对表.xlsx
```
  - `vendors.match` 需先 `tender confirm-scope`；返回 `candidates`（`VMC-xxx`）、`nine_dim_checklist`、`missing_items`、`prep_suggestions`，不改既有厂商与分配，自拟清单只读保留 `kept_user_checklist`。校验九维 `dimension` 与 `model`/`vendor_name`/`reason`/`material_kind`/`owner`/`missing`；伪造 `candidate_id`、越界条款、漏片退出 `2`。
  - `register-return` 零 LLM 登记并落受管原件，`duplicate_files` 去重不推进 `intake_revision`；主体/品牌/项目编号/标段冲突进 `pending_review_files`（`must_reissue`）。`vendors.verify` 前须先登记（`--file`/`--source-doc-id`），按厂商×版本×页段×条款发包；扫描无字页只准放 `unread`；`quote` 逐字出自当页，`satisfied` 严核型号、数值单位与达标、有效期（不早于投标截止）、`issuer` 与原厂主体一致、项目编号/标段/投标主体一致、检测报告不被承诺函替代、实配不被系列上限冒替——任一适用性错误整片拒收退出 `2`。合格证据落 `evidences`（`EVD-`），冲突/待核单列 `conflicts_pending_human`，换厂作废旧证据并在 `verify-report`/`reconcile` 回读 `invalidated_evidence`。
- 三方对照标准命令（本地 0-LLM，仅 `--root`，只读不改；先看 `counts` 与 `summary_zh`）：
```bash
tw --root ./projects --json --fields counts,summary_zh,quality_gate vendors reconcile -p PRJ-X -l LOT-01 --vendor-dir ./厂商来料 --bid-docx ./在编投标稿.docx --user-checklist ./自拟催料单.md --out ./三方对照.md
```
  - 不传 `--vendor-dir` 时自动对照库内已登记可读来料并附证据台账/失效证据/未读文件（仅扫描无字件标 `undetermined`）。五态：`not_received`（未收到，唯一进入 `vendor_request_list`，催料前须用户确认）、`received_not_in_bid`（收到未入稿，编标人漏插不催厂）、`in_bid_evidence_mismatch`（已入稿不符）、`satisfied`（已满足）、`undetermined`（无法判断，不误催）；每项含 `req_id`/`clause_path`/`status`/`owner`/`next_action`。
  - 自拟催料单（md/txt/docx）原文全保留在 `user_must_keep`（绝不删除），另列 `ownership_disputes`/`missing_from_checklist`/`duplicate_in_checklist`；默认零落盘，`--out` 不覆盖输入/数据库（冲突、路径穿越、空 `--vendor-dir` 退出 `2`）。
- 材料批次与函件批填（本地 0-LLM）：
```bash
tw --json vendors audit-batch --incoming-dir ./新批次 --existing-dir ./已有材料 --bid-docx ./投标稿.docx --current-bidder 投标人甲 --current-brand 品牌甲 --current-project-code PRJ-X --current-lot LOT-01
tw --json vendors fill-letters --templates ./授权母版.docx,./售后母版.docx --projects-json ./项目资料.json --out-dir ./函件输出
```
  - `audit-batch` 只读：`renamed_duplicate`、`exact_duplicate`、`replaced_version`、`new_item`；分层 `reusable_generic`/`bidder_bound`/`brand_bound`/`project_bound`/`lot_bound`，他主体/旧品牌/跨项目标段冲突进 `must_reissue` 且 `forbidden_cross_use: true`；OLE2（含改后缀件）、损坏件与无文本层扫描 PDF 不标可复用，单列 `pending_review`/`unreadable_files`/`warnings`。
  - `fill-letters` 要求至少 2 个项目配置；正例（未知字段留空由回执列 `missing_fields`）：
```json
{
  "projects": [
    {"project_code": "PRJ-A", "project_name": "项目甲", "bidder_name": "投标人甲", "tenderer_name": "招标人甲"},
    {"project_code": "PRJ-B", "project_name": "项目乙", "bidder_name": "投标人乙", "tenderer_name": "招标人乙"}]
}
```
  - 反例：仅 1 个项目必报错；严禁把一项目的名称/编号/日期串入另一项目，未知字段不得臆造。批函先写独立暂存目录并逐份回读（非空、防串名、占位符、签章留空），确认目标不存在后无覆盖原子发布；任一份失败整批回滚，目标已存在拒绝覆盖退出 `2`；缺字段落盘 `<待填：字段名>` 并告警退出 `5`，签章留空列 `signature_placeholders`。
- 材料复用与换厂（资产池列表/登记为本地限定，审计为本地 0-LLM）：
```bash
tw --json assets list --vendor 原厂A
tw --json assets add --vendor 原厂A --model XL-6200 --type brochure --title 彩页 --file ./彩页.pdf
tw --json assets bind -p PRJ-X -l LOT-01 --asset A-1
tw --json assets audit-reuse -p PRJ-X -l LOT-01
```
换厂前列出可沿用、待重开与受影响章节，旧授权不能证明新品牌；通用资料可跨标段复用，专用授权/售后函/人员业绩/签章函件不可串用。

## 恢复与出错

- 先查 `vendors list` 与资产池状态；中断批次带原 `task_id`/`intake_revision` 续查，避免重复建项或行。新材料只更新受影响指标与章节；手改与人工锁优先，保留待核状态。补料后重导备料单/跟踪表并跑 `vendors verify` 回读；批填后核 `missing_fields` 并人工补签章。
- 退出码 `2` 修正参数或刷新 revision；`3` 转人类会话/自然人审批；`4` 查模型槽位或网络；`5/6` 看告警与待核项；自愈重试最多 2 次。禁止把产品上限、系列能力或近似型号当实配；缺证不得标满足；禁止删除必留项、漏插误催或跨投标人复用专用材料；禁止未经确认外发、催料、签章、报价或代签；禁止只查对照时用 `--out` 覆盖输入或数据库；禁止用不存在的命令或脚本冒充流程。
