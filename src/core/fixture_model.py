"""Deterministic offline FunctionModel for the teaching fixtures.

Used only by offline demos.  Production workflow calls use the real
PydanticAI `OpenAIChatModel` through core.model_router.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")

from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

_SOURCE_RE = re.compile(
    r"\[\[SOURCE doc=(?P<doc>\S+) role=(?P<role>\S*) version=(?P<version>\S*) "
    r"sha=(?P<sha>\S+) expected=(?P<expected>\S*) missing=(?P<missing>\S*) kind=(?P<kind>\S*)\]\]"
)
_UNIT_RE = re.compile(r"\[\[UNIT doc=(?P<doc>\S+) page=(?P<page>[^\]]+)\]\](?P<body>.*?)(?=\n\[\[|\Z)", re.DOTALL)
_STAGE_RE = re.compile(r"\[\[STAGE:(\d+)\]\]")
_RERUN_RE = re.compile(r"\[\[RERUN_IDS:([^\]]*)\]\]")
_REQ_RE = re.compile(
    r"\[\[REQ id=(?P<id>\S+) mandatory=(?P<mandatory>\d+) phase=(?P<phase>\S+) "
    r"trigger=(?P<trigger>.*?) numeric=(?P<numeric>\d+)\]\]"
)
_DRAFT_RE = re.compile(r"\[\[DRAFT id=(?P<id>\S+) req=(?P<req>\S+) claim=(?P<claim>\S+) path=(?P<path>\S+)")


def _message_text(messages: list[Any]) -> str:
    chunks: list[str] = []
    for message in messages:
        if isinstance(message, ModelRequest):
            for part in message.parts:
                if isinstance(part, UserPromptPart):
                    content = part.content
                    if isinstance(content, str):
                        chunks.append(content)
                    elif isinstance(content, list):
                        chunks.extend(str(item) for item in content)
    return "\n".join(chunks)


def _sources(text: str) -> dict[str, dict[str, str]]:
    sources: dict[str, dict[str, str]] = {}
    for match in _SOURCE_RE.finditer(text):
        sources[match.group("doc")] = match.groupdict()
    return sources


def _units(text: str) -> dict[str, list[tuple[str, str]]]:
    units: dict[str, list[tuple[str, str]]] = {}
    for match in _UNIT_RE.finditer(text):
        units.setdefault(match.group("doc"), []).append(
            (match.group("page").strip(), match.group("body").strip())
        )
    return units


def _header(text: str) -> tuple[str, str]:
    match = re.search(r"project_id=(\S+) lot_id=(\S+)", text)
    if not match:
        return "PRJ-DEMO-ICT-2026", "LOT-01"
    return match.group(1), match.group(2)


def _rerun_ids(text: str) -> set[str]:
    match = _RERUN_RE.search(text)
    if not match or not match.group(1).strip():
        return set()
    return {item for item in match.group(1).split(",") if item}


def _intake(payload_text: str) -> dict[str, Any]:
    project_id, lot_id = _header(payload_text)
    sources = _sources(payload_text)
    documents = []
    has_blocking = False
    for doc_id, source in sources.items():
        missing = [int(value) for value in source["missing"].split(",") if value.strip().isdigit()]
        expected = source["expected"].strip()
        if expected.isdigit():
            expected_int: int | None = int(expected)
        else:
            expected_int = None
        quality: list[dict[str, Any]] = []
        if missing:
            blocking = source["role"] in {"official_rfp", "official_addendum"}
            has_blocking = has_blocking or blocking
            quality.append(
                {
                    "issue_code": "MISSING_PAGES",
                    "page_or_section": ",".join(str(page) for page in missing),
                    "detail": f"总页数 {expected_int}，缺失第 {missing} 页",
                    "blocking": blocking,
                }
            )
        parse_status = "partial" if missing else "parsed"
        documents.append(
            {
                "doc_id": doc_id,
                "project_id": project_id,
                "lot_id": lot_id,
                "filename": f"{doc_id}.md",
                "role": source["role"] or "reference",
                "version": source["version"],
                "effective_scope": lot_id,
                "supersedes_doc_id": None,
                "sha256": source["sha"],
                "parse_status": parse_status,
                "index_status": "indexed",
                "recall_verified": False,
                "evidence_verified": False,
                "quality_issues": quality,
            }
        )
    return {
        "documents": documents,
        "has_blocking_quality_issues": has_blocking,
        "summary_for_cp1": f"登记 {len(documents)} 份资料，阻断性质量问题 {sum(1 for doc in documents if doc['quality_issues'])} 份",
    }


def _requirement(
    req_id: str,
    project_id: str,
    lot_id: str,
    *,
    categories: list[str],
    mandatory: bool,
    title: str,
    action: str,
    target: str,
    anchor_doc: str,
    anchor_page: str,
    anchor_quote: str,
    trigger: str,
    duration: str | None,
    duration_unit: str | None,
    phase: str,
    numeric: list[dict[str, Any]] | None = None,
    evidence_type: str | None = None,
    symbol: str | None = None,
) -> dict[str, Any]:
    return {
        "req_id": req_id,
        "project_id": project_id,
        "lot_id": lot_id,
        "categories": categories,
        "mandatory": mandatory,
        "symbol_marker": symbol,
        "title": title,
        "responsible_party": "投标人",
        "action": action,
        "target_object": target,
        "logic_operator": "single",
        "numeric_constraints": numeric or [],
        "time_start_trigger": trigger or None,
        "duration_value": duration or None,
        "duration_unit": duration_unit or None,
        "required_evidence_type": evidence_type,
        "submission_phase": phase,
        "anchor": {
            "source_doc_id": anchor_doc,
            "page_or_section": anchor_page,
            "source_quote": anchor_quote,
            "anchor_kind": "paragraph",
            "doc_version": None,
            "char_start": None,
            "char_end": None,
        },
        "verification_status": "ai_suggested",
    }


def _clauses(payload_text: str) -> dict[str, Any]:
    project_id, lot_id = _header(payload_text)
    sources = _sources(payload_text)
    rerun = _rerun_ids(payload_text)
    rfp = next((doc for doc in sources if doc.startswith("DOC-RFP-")), "DOC-RFP-001")
    addendum = next((doc for doc in sources if doc.startswith("DOC-ADD-")), None)
    if rerun and addendum and "REQ-001" in rerun:
        requirements = [
            _requirement(
                "REQ-001",
                project_id,
                lot_id,
                categories=["mandatory_star", "technical", "commercial"],
                mandatory=True,
                title="维保支持服务（补遗修订后）",
                action="提供原厂级维保服务",
                target="核心交换系统",
                anchor_doc=addendum,
                anchor_page="第1节/变更项1",
                anchor_quote="将原招标文件第3章3.1.2条中的维保起算点由自到货验收合格之日起不少于36个月修订为自系统终验合格之日起不少于36个月",
                trigger="系统终验合格之日",
                duration="36",
                duration_unit="月",
                phase="at_bid_submission",
                evidence_type="service_commitment",
                symbol="★",
            )
        ]
        return {
            "requirements": requirements,
            "addendum_impacts": [],
            "clarifications": [],
            "reconciliation_counts": {"补遗修订": 1},
            "prompt_injection_alerts": [],
        }
    requirements = [
        _requirement(
            "REQ-001",
            project_id,
            lot_id,
            categories=["mandatory_star", "technical", "commercial"],
            mandatory=True,
            title="维保支持服务",
            action="提供原厂级维保服务",
            target="核心交换系统",
            anchor_doc=rfp,
            anchor_page="第3章/3.1.2",
            anchor_quote="所投核心交换系统方案须包含自到货验收合格之日起不少于36个月的7×24小时原厂级支持与维保服务",
            trigger="到货验收合格之日",
            duration="36",
            duration_unit="月",
            phase="at_bid_submission",
            evidence_type="service_commitment",
            symbol="★",
        ),
        _requirement(
            "REQ-002",
            project_id,
            lot_id,
            categories=["qualification", "disqualifying"],
            mandatory=True,
            title="投标人运维资质",
            action="提供资质证书",
            target="投标人",
            anchor_doc=rfp,
            anchor_page="第2章/2.1.1",
            anchor_quote="投标人须具备有效期内的信息系统运行维护服务能力二级（及以上）认证证书",
            trigger="",
            duration="",
            duration_unit="",
            phase="at_bid_submission",
            evidence_type="enterprise_cert",
        ),
        _requirement(
            "REQ-003",
            project_id,
            lot_id,
            categories=["scoring", "technical"],
            mandatory=False,
            title="核心交换节点硬件规格",
            action="提供符合规格的实配",
            target="核心网络交换节点",
            anchor_doc=rfp,
            anchor_page="第4章/4.2.1",
            anchor_quote="所投核心网络交换节点单机须提供不少于48个万兆光口，系统内存不低于64GB，且必须实际配置双电源热备冗余模块",
            trigger="",
            duration="",
            duration_unit="",
            phase="at_bid_submission",
            numeric=[
                {"metric_name": "port_10g_count", "operator": ">=", "threshold_value": "48", "max_value": None, "unit": "个", "condition_note": None},
                {"metric_name": "memory_gb", "operator": ">=", "threshold_value": "64", "max_value": None, "unit": "GB", "condition_note": None},
                {"metric_name": "psu_count", "operator": ">=", "threshold_value": "2", "max_value": None, "unit": "个", "condition_note": None},
            ],
        ),
        _requirement(
            "REQ-004",
            project_id,
            lot_id,
            categories=["delivery", "commercial"],
            mandatory=True,
            title="到货交付期限",
            action="完成硬件到货并提交装箱清单",
            target="全部硬件设备",
            anchor_doc=rfp,
            anchor_page="第3章/3.3.1",
            anchor_quote="合同签订生效后30个自然日内完成全部硬件设备到货并提交装箱清单",
            trigger="",
            duration="30",
            duration_unit="日",
            phase="post_award_delivery",
        ),
    ]
    return {
        "requirements": requirements,
        "addendum_impacts": [],
        "clarifications": [],
        "reconciliation_counts": {"公告": 1, "前附表": 1, "需求": 2, "评审办法": 1},
        "prompt_injection_alerts": [],
    }


def _extract_bom(payload_text: str) -> dict[str, Any]:
    units = _units(payload_text)
    for doc_id in sorted(units, reverse=True):
        if not doc_id.startswith("DOC-BOM-"):
            continue
        for _, body in units[doc_id]:
            start = body.find("{")
            end = body.rfind("}")
            if start >= 0 and end > start:
                try:
                    data = json.loads(body[start : end + 1])
                except json.JSONDecodeError:
                    continue
                if isinstance(data, dict) and "items" in data:
                    return data
    return {}


def _selection(payload_text: str) -> dict[str, Any]:
    project_id, lot_id = _header(payload_text)
    sources = _sources(payload_text)
    rerun = _rerun_ids(payload_text)
    bom = _extract_bom(payload_text)
    bom_doc = bom.get("doc_id", "DOC-BOM-001")
    trigger = "到货验收合格之日"
    for item in bom.get("items", []):
        if item.get("service_start_trigger"):
            trigger = item["service_start_trigger"]
    configs = []
    for item in bom.get("items", []):
        configs.append(
            {
                "config_id": item["config_id"],
                "project_id": project_id,
                "lot_id": lot_id,
                "item_name": item["item_name"],
                "category": item["category"],
                "model_spec": item["model_spec"],
                "quantity": item["quantity"],
                "unit": item["unit"],
                "unit_price": item.get("unit_price"),
                "line_total": item.get("line_total"),
                "offered_metrics": item.get("offered_metrics", []),
                "required_dependencies": item.get("required_dependencies", []),
                "included_in_bom": item.get("included_in_bom", True),
                "service_start_trigger": item.get("service_start_trigger"),
                "service_duration_months": item.get("service_duration_months"),
            }
        )
    complete_evidence = "DOC-EVID-001-V2" in sources
    evidence_doc = "DOC-EVID-001-V2" if complete_evidence else "DOC-EVID-001"
    if complete_evidence:
        evidence_anchor = {
            "source_doc_id": evidence_doc,
            "page_or_section": "第2页",
            "source_quote": "覆盖虚构主设备CORE-SW-X100，提供自系统终验合格之日起36个月7×24小时原厂级维保服务",
            "anchor_kind": "paragraph",
        }
        integrity = "complete"
        missing_pages: list[int] = []
        covered_models = ["CORE-SW-X100"]
        expected_pages = 3
        actual_pages = 3
    else:
        evidence_anchor = {
            "source_doc_id": evidence_doc,
            "page_or_section": "第1页",
            "source_quote": "原厂级维保服务能力证明",
            "anchor_kind": "paragraph",
        }
        integrity = "missing_pages"
        missing_pages = [2]
        covered_models = []
        expected_pages = 3
        actual_pages = 2
    evidences = [
        {
            "evidence_id": "EVID-001",
            "project_id": project_id,
            "lot_id": lot_id,
            "source_doc_id": evidence_doc,
            "evidence_type": "service_commitment",
            "covered_entity": "核心交换系统原厂维保服务",
            "covered_models": covered_models,
            "valid_from": "2026-01-01",
            "valid_until": "2030-12-31",
            "page_count_expected": expected_pages,
            "page_count_actual": actual_pages,
            "missing_pages": missing_pages,
            "integrity_status": integrity,
            "anchor": evidence_anchor,
        },
        {
            "evidence_id": "EVID-002",
            "project_id": project_id,
            "lot_id": lot_id,
            "source_doc_id": "DOC-EVID-002",
            "evidence_type": "enterprise_cert",
            "covered_entity": "投标人信息系统运维服务能力",
            "covered_models": [],
            "valid_from": "2025-06-01",
            "valid_until": "2028-05-31",
            "page_count_expected": 1,
            "page_count_actual": 1,
            "missing_pages": [],
            "integrity_status": "complete",
            "anchor": {
                "source_doc_id": "DOC-EVID-002",
                "page_or_section": "第1页",
                "source_quote": "信息系统运行维护服务能力二级资质",
                "anchor_kind": "paragraph",
            },
        },
        {
            "evidence_id": "EVID-003",
            "project_id": project_id,
            "lot_id": lot_id,
            "source_doc_id": "DOC-EVID-003",
            "evidence_type": "official_spec",
            "covered_entity": "核心网络交换节点 CORE-SW-X100",
            "covered_models": ["CORE-SW-X100"],
            "valid_from": None,
            "valid_until": None,
            "page_count_expected": 1,
            "page_count_actual": 1,
            "missing_pages": [],
            "integrity_status": "complete",
            "anchor": {
                "source_doc_id": "DOC-EVID-003",
                "page_or_section": "第1页",
                "source_quote": "支持48×10G光口、64GB内存，可选双冗余电源模块",
                "anchor_kind": "paragraph",
            },
        },
        {
            "evidence_id": "EVID-004",
            "project_id": project_id,
            "lot_id": lot_id,
            "source_doc_id": bom_doc,
            "evidence_type": "bom_extract",
            "covered_entity": "本次拟交付配置清单",
            "covered_models": ["CORE-SW-X100"],
            "valid_from": None,
            "valid_until": None,
            "page_count_expected": None,
            "page_count_actual": None,
            "missing_pages": [],
            "integrity_status": "complete",
            "anchor": {
                "source_doc_id": bom_doc,
                "page_or_section": "全文",
                "source_quote": '"model_spec": "CORE-SW-X100"',
                "anchor_kind": "paragraph",
            },
        },
    ]
    links = [
        {
            "link_id": "LNK-001",
            "req_id": "REQ-001",
            "config_ids": ["CFG-001", "CFG-003"],
            "evidence_ids": ["EVID-001"],
            "support_scope_note": "原厂服务能力证明覆盖主设备型号、36 个月服务期限与起算口径",
            "readiness_status": "ai_suggested_compliant" if complete_evidence else "configured_missing_evidence",
            "missing_dependencies": [],
            "gap_reason": None if complete_evidence else "证明缺第 2 页，无法核验覆盖型号与服务起算口径",
            "verification_status": "ai_suggested",
        },
        {
            "link_id": "LNK-002",
            "req_id": "REQ-002",
            "config_ids": [],
            "evidence_ids": ["EVID-002"],
            "support_scope_note": "资质证书覆盖投标人主体且有效期覆盖投标截止日",
            "readiness_status": "ai_suggested_compliant",
            "missing_dependencies": [],
            "gap_reason": None,
            "verification_status": "ai_suggested",
        },
        {
            "link_id": "LNK-003",
            "req_id": "REQ-003",
            "config_ids": ["CFG-001", "CFG-002"],
            "evidence_ids": ["EVID-003", "EVID-004"],
            "support_scope_note": "规格书证明产品能力，BOM 证明本次实配已含主机与冗余电源",
            "readiness_status": "ai_suggested_compliant",
            "missing_dependencies": [],
            "gap_reason": None,
            "verification_status": "ai_suggested",
        },
        {
            "link_id": "LNK-004",
            "req_id": "REQ-004",
            "config_ids": ["CFG-001", "CFG-002", "CFG-003"],
            "evidence_ids": ["EVID-004"],
            "support_scope_note": "配置清单覆盖本次交付设备范围",
            "readiness_status": "ai_suggested_compliant",
            "missing_dependencies": [],
            "gap_reason": None,
            "verification_status": "ai_suggested",
        },
    ]
    if rerun:
        configs = [config for config in configs if config["config_id"] in rerun]
        links = [link for link in links if link["link_id"] in rerun]
        evidences = [evidence for evidence in evidences if evidence["evidence_id"] in rerun]
    return {
        "configs": configs,
        "evidences": evidences,
        "links": links,
        "prompt_injection_alerts": [],
    }


_DRAFT_META = {
    "REQ-001": (
        "DRF-001",
        "第3章/3.2技术偏离表/第1行",
        ["CFG-003"],
        ["EVID-001"],
    ),
    "REQ-002": (
        "DRF-002",
        "第2章/2.1资格证明/第1行",
        [],
        ["EVID-002"],
    ),
    "REQ-003": (
        "DRF-003",
        "第4章/4.2技术方案/第1行",
        ["CFG-001", "CFG-002"],
        ["EVID-003", "EVID-004"],
    ),
    "REQ-004": (
        "DRF-004",
        "第3章/3.3交付计划/第1行",
        ["CFG-001", "CFG-002", "CFG-003"],
        ["EVID-004"],
    ),
}


def _drafting(payload_text: str) -> dict[str, Any]:
    project_id, lot_id = _header(payload_text)
    allowed_match = re.search(r"\[\[ALLOWED_REQ:([^\]]*)\]\]", payload_text)
    allowed = set(allowed_match.group(1).split(",")) if allowed_match and allowed_match.group(1) else set()
    triggers = {match.group("id"): match.group("trigger") for match in _REQ_RE.finditer(payload_text)}
    items = []
    for req_id in sorted(allowed):
        if req_id not in _DRAFT_META:
            continue
        draft_id, section_path, configs, evidences = _DRAFT_META[req_id]
        trigger = triggers.get(req_id) or "系统终验合格之日"
        if req_id == "REQ-001":
            text = (
                f"本项目实配SVC-CARE-36M维保包（CFG-003），自{trigger}起提供36个月7×24小时原厂级服务，"
                "详见原厂服务能力证明 [EVID-001]。"
            )
        elif req_id == "REQ-002":
            text = "本单位具备信息系统运行维护服务能力二级资质，证书有效期覆盖投标截止日，证明见 [EVID-002]。"
        elif req_id == "REQ-003":
            text = (
                "本次实配CORE-SW-X100提供48个万兆光口、64GB内存，并配置双冗余电源模块，"
                "详见规格书与配置清单 [EVID-003] [EVID-004]。"
            )
        else:
            text = "合同签订生效后30个自然日内完成全部硬件设备到货并提交装箱清单，交付范围见配置清单 [EVID-004]。"
        items.append(
            {
                "draft_id": draft_id,
                "project_id": project_id,
                "lot_id": lot_id,
                "req_id": req_id,
                "section_path": section_path,
                "draft_kind": "clause_by_clause_response",
                "response_text": text,
                "cited_evidence_ids": evidences,
                "cited_config_ids": configs,
                "claimed_compliance": "compliant",
                "internal_review_notes": [],
                "verification_status": "ai_suggested",
            }
        )
    return {"draft_items": items, "short_circuited_req_ids": [], "prompt_injection_alerts": []}


def _review(payload_text: str) -> dict[str, Any]:
    rerun = _rerun_ids(payload_text)
    findings = []
    for match in _DRAFT_RE.finditer(payload_text):
        draft_id = match.group("id")
        req_id = match.group("req")
        claim = match.group("claim")
        finding_id = "REV-" + draft_id.split("-")[-1]
        if rerun and finding_id not in rerun:
            continue
        blocker = claim != "compliant"
        findings.append(
            {
                "finding_id": finding_id,
                "severity": "blocker" if blocker else "improvement",
                "source_layer": "ai_independent_review",
                "rule_code": "AI_REVIEW",
                "related_ids": [draft_id, req_id],
                "basis_anchor": None,
                "issue_summary": f"{draft_id} 与条款 {req_id} 的表述已核对" if not blocker else f"{draft_id} 未达 compliant",
                "impact": "阻断放行" if blocker else "无阻断，建议终审时人工复核措辞",
                "suggested_remediation": "人工确认" if blocker else "保持现有表述",
                "owner_role": "bid_owner",
                "resolution_status": "open",
            }
        )
    blockers = sum(1 for finding in findings if finding["severity"] == "blocker")
    return {
        "reviewed_baseline_version": "fixture-v1",
        "checked_scope": [finding["related_ids"][0] for finding in findings],
        "unchecked_manual_scope": [
            "纸质或电子签章真伪验证（N05）",
            "Word/PDF 最终渲染排版视觉核对（N05）",
            "正式报价策略与法律条款效力拍板（N01/NFR-007）",
        ],
        "findings": findings,
        "blocker_count": blockers,
        "can_enter_human_release": blockers == 0,
        "residual_risks": [],
    }


def _general(payload_text: str) -> dict[str, Any]:
    return {
        "answer": f"[free 模式 · 离线演示] 已收到：{payload_text.strip()[:200]}。当前未加载任何投标项目台账或投标规则。",
        "used_skills": [],
        "notes": ["离线确定性回答，仅用于演示自由模式与项目隔离"],
    }


def _function(messages: list[Any], info: AgentInfo) -> ModelResponse:
    text = _message_text(messages)
    tool = info.output_tools[0]
    title = str(tool.parameters_json_schema.get("title", ""))
    if title == "IntakeManifestOutput":
        payload = _intake(text)
    elif title == "ClauseExtractionOutput":
        payload = _clauses(text)
    elif title == "SelectionEvidenceOutput":
        payload = _selection(text)
    elif title == "DraftingOutput":
        payload = _drafting(text)
    elif title == "FinalReviewOutput":
        payload = _review(text)
    elif title == "GeneralAnswer":
        payload = _general(text)
    else:
        payload = {}
    return ModelResponse(parts=[ToolCallPart(tool_name=tool.name, args=payload)])


def build_fixture_model(model_name: str = "fixture:demo") -> FunctionModel:
    return FunctionModel(_function, model_name=model_name)
