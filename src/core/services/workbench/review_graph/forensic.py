from __future__ import annotations

import difflib
import re
import unicodedata
from typing import Any
from .ooxml_extract import VISUAL_BID_ROLES, _COMMITMENT_HEADING_RE, _DEFAULT_VISUAL_PAGE_BUDGET, _annotate_finding_sources, _probe, _section_heading_level, _target_source, _text_section_structure, normalize_commitment
from .state import _NUMBER_PATTERNS, _OBLIGATION_MODALS, _PLACEHOLDER_RE, _REAL_NEGATIVE_RE, _TEMPLATE_WORDS, _TENSE_POLLUTION_RE, _pkg_attr
from .vision_review import _has_substantive_commitment_prose, _visual_evidence_text
from .vision_select import _env_int

def _probe_findings_dispatch(
    state: dict[str, Any], runtime: Any, visual_stats: dict[str, Any],
    visual_extracts: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Call the forensic probe entry point with the widest supported signature.

    Existing test/extension doubles implement only ``(state)``; production uses
    the full ``(state, runtime, visual_stats, visual_extracts)`` contract.
    """
    import inspect

    try:
        parameter_count = len(inspect.signature(_pkg_attr("_forensic_probe_findings")).parameters)
    except (TypeError, ValueError):
        parameter_count = 0
    if parameter_count >= 4:
        return _pkg_attr("_forensic_probe_findings")(
            state, runtime, visual_stats, visual_extracts=visual_extracts)
    if parameter_count >= 3:
        return _pkg_attr("_forensic_probe_findings")(state, runtime, visual_stats)
    return _pkg_attr("_forensic_probe_findings")(state)

_VISUAL_PASS_VERDICTS = frozenset({
    "pass", "passed", "verified", "ok", "已核验", "已核验通过", "核验通过", "通过",
})
_VISUAL_BLOCKED_VERDICTS = frozenset({
    "未核验", "unverified", "pending", "warn", "warning", "fail", "failed",
    "blocked", "error", "未通过", "不通过", "失败", "待核验",
})


def _visual_extract_passed(item: dict[str, Any]) -> bool:
    """Only an explicit pass verdict with no blocking issue counts as verified."""
    fields = [field for field in item.get("fields") or [] if isinstance(field, dict)]
    entries: list[str] = []
    for container in [item, *fields]:
        for key in ("verdict", "status"):
            if key in container:
                entries.append(str(container.get(key) or "").strip().casefold())
    if not entries or any(not value or value in _VISUAL_BLOCKED_VERDICTS for value in entries):
        return False
    if bool(item.get("blocking")) or any(bool(field.get("blocking")) for field in fields):
        return False
    if any(str(container.get("readability") or "").strip().casefold() == "unreadable"
           for container in [item, *fields]):
        return False
    return any(value in _VISUAL_PASS_VERDICTS for value in entries)


def _forensic_probe_findings(state: dict[str, Any], runtime: Any = None,
                             visual_stats: dict[str, Any] | None = None,
                             visual_extracts: list[dict[str, Any]] | None = None,
                             ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    findings: list[dict[str, Any]] = []
    summary: list[dict[str, Any]] = []
    scope: list[dict[str, Any]] = []
    scan: list[dict[str, Any]] = []
    target_files = state.get("target_files") or []
    texts: dict[str, str] = {}
    for item in target_files:
        role = str(item.get("role") or "")
        texts[role] = (texts.get(role, "") + "\n" + str(item.get("text") or "")).strip()

    tender_text = texts.get("tender", "")
    visual_text = _visual_evidence_text(visual_extracts or [], target_files)
    bid_text = "\n".join(text for role, text in texts.items() if role != "tender")
    commitment_text_layer = texts.get("commitment_letter", bid_text)
    if visual_text:
        # Verified image OCR is bid-side evidence: merge it before probes run so
        # a commitment letter that exists only as an image is not judged missing.
        bid_text = f"{bid_text}\n{visual_text}".strip()
        commitment_text = f"{commitment_text_layer}\n{visual_text}".strip()
    else:
        commitment_text = commitment_text_layer
    commitment_doc_ids = {
        str((item.get("source_ref") or {}).get("source_doc_id")
            or item.get("source_doc_id") or "")
        for item in target_files
        if isinstance(item, dict) and str(item.get("role") or "") == "commitment_letter"
    }
    bid_doc_ids = {
        str((item.get("source_ref") or {}).get("source_doc_id")
            or item.get("source_doc_id") or "")
        for item in target_files
        if isinstance(item, dict) and str(item.get("role") or "") in {
            "technical", "technical_bid", "whole_bid", "commercial", "combined"}
    }

    def _sensitive_bid_extract(item: dict[str, Any]) -> bool:
        if str(item.get("source_doc_id") or "") not in bid_doc_ids:
            return False
        section = str(item.get("section_path") or "")
        tags = {str(tag) for tag in item.get("zone_tags") or []}
        return bool(
            item.get("is_sensitive_zone")
            or tags & {"commitment_letter", "star_clause"}
            or any(token in section for token in ("承诺函", "声明函", "保证函", "实质性"))
        )

    commitment_visual_confirmed = any(
        (str(item.get("source_doc_id") or "") in commitment_doc_ids or _sensitive_bid_extract(item))
        and (str(item.get("summary_text") or "").strip()
             or any(isinstance(field, dict) and field.get("verdict")
                    for field in item.get("fields") or []))
        for item in visual_extracts or [] if isinstance(item, dict)
    )
    commitment_heading_only = (
        commitment_visual_confirmed
        and not _has_substantive_commitment_prose(commitment_text_layer)
    )

    # 1. Repair/debug comments and residual references.
    comment_count = 0
    comment_refs = 0
    for item in target_files:
        clues = item.get("clues") or {}
        comment_count += int(clues.get("comment_count", 0) or 0)
        comment_refs += int(clues.get("comment_refs", 0) or 0)
    if comment_count or comment_refs:
        findings.append({
            "kind": "disqualify", "severity": "critical", "title": "交标 Word 仍残留批注",
            "reason": f"检测到 {comment_count} 条批注、{comment_refs} 处正文批注引用；正式交标文件必须零批注。",
            "next_step": "在 Word 中接受或删除全部批注并清除批注引用后重新体检。",
            "technical_detail": {"rule": "DOCX_COMMENTS_NONZERO", "comment_count": comment_count},
        })
        summary.append(_probe("DOCX_COMMENTS_NONZERO", "fail", comment_count + comment_refs, comment_count + comment_refs))
    else:
        summary.append(_probe("DOCX_COMMENTS_NONZERO", "pass", 1, 0))

    # 2. Footer PAGE / dynamic TOC / section page restarts.
    page_failed = False
    for item in target_files:
        clues = item.get("clues") or {}
        if not clues.get("ooxml"):
            continue
        if not clues.get("footer_has_page"):
            findings.append({
                "kind": "consistency_gap", "severity": "high",
                "title": "页脚未检出动态 PAGE 页码域",
                "reason": "交标文件页脚没有 PAGE 域，打印或转换后页码可能缺失或错误。",
                "next_step": "在页脚插入 PAGE 域并更新全部域。",
                "technical_detail": {"rule": "PAGE_OR_TOC_FIELD_DEFECT"},
            })
            page_failed = True
        if "目录" in (item.get("text") or "") and not clues.get("has_toc_field"):
            findings.append({
                "kind": "consistency_gap", "severity": "medium",
                "title": "目录疑似为手写静态页码",
                "reason": "目录文本存在但未检出 TOC/PAGEREF 动态域，正文变化后页码会失真。",
                "next_step": "改用 Word 自动目录并更新域后重新交标。",
                "technical_detail": {"rule": "TOC_STATIC_PAGENO_DETECTED"},
            })
            page_failed = True
        starts = clues.get("page_starts") or []
        if len([value for value in starts if value == 1]) > 1:
            findings.append({
                "kind": "consistency_gap", "severity": "medium",
                "title": "正文页码出现多次重置",
                "reason": "检测到多个从 1 开始的页码重置，正式标书页码连续性存在风险。",
                "next_step": "仅保留封面/目录后正文起点的页码重置。",
                "technical_detail": {"rule": "UNEXPECTED_PAGE_RESTART"},
            })
            page_failed = True
    summary.append(_probe("PAGE_OR_TOC_FIELD_DEFECT", "fail" if page_failed else "pass", 1, int(page_failed)))

    # 3. Placeholders, blank pages and table breaks.
    placeholder_hits = _PLACEHOLDER_RE.findall(bid_text)
    if placeholder_hits:
        findings.append({
            "kind": "consistency_gap", "severity": "high", "title": "待检稿件仍有未补全占位",
            "reason": f"正文包含 {len(placeholder_hits)} 处占位或待填内容。",
            "next_step": "补齐占位内容并重新体检。",
            "technical_detail": {"rule": "UNRESOLVED_PLACEHOLDER", "matches": placeholder_hits[:10]},
        })
    summary.append(_probe("UNRESOLVED_PLACEHOLDER", "fail" if placeholder_hits else "pass",
                          len(placeholder_hits) or 1, len(placeholder_hits)))
    table_break = any(int((item.get("clues") or {}).get("table_rows", 0)) >= 8
                      and int((item.get("clues") or {}).get("table_header_rows", 0)) == 0
                      for item in target_files)
    if table_break:
        findings.append({
            "kind": "consistency_gap", "severity": "medium", "title": "跨页表格缺少重复表头设置",
            "reason": "检测到 8 行以上的表格未设置跨页重复表头，打印后易出现断层。",
            "next_step": "为长表格启用重复标题行和禁止行跨页。",
            "technical_detail": {"rule": "LAYOUT_OR_TABLE_BREAK_DEFECT"},
        })
    summary.append(_probe("LAYOUT_OR_TABLE_BREAK_DEFECT", "fail" if table_break else "pass", 1, int(table_break)))

    # 4. Tense pollution and true negative breaches are mutually exclusive.
    tense_hits = _TENSE_POLLUTION_RE.findall(bid_text)
    if tense_hits:
        findings.append({
            "kind": "score_risk", "severity": "medium",
            "title": "标书残留招标未来时态表述",
            "reason": "投标响应中出现『将不少于/将不低于』等招标原文时态，需改为承诺口径。",
            "next_step": "核对原条款后改为已响应承诺，不得改变硬指标。",
            "technical_detail": {"rule": "TENSE_POLLUTION_BASELINE", "matches": tense_hits[:10]},
        })
    negative_hits = _REAL_NEGATIVE_RE.findall(bid_text)
    if negative_hits:
        findings.append({
            "kind": "disqualify", "severity": "critical",
            "title": "存在真实否定或负偏离响应",
            "reason": "正文出现不提供、无法满足或负偏离等真实拒绝承诺表述，可能构成废标。",
            "next_step": "核实条款义务并补齐真实响应与证明材料。",
            "technical_detail": {"rule": "NEGATIVE_COMMITMENT_BREACH", "matches": negative_hits[:10]},
        })
    summary.append(_probe("TENSE_POLLUTION_BASELINE", "fail" if tense_hits else "pass", 1, len(tense_hits)))
    summary.append(_probe("NEGATIVE_COMMITMENT_BREACH", "fail" if negative_hits else "pass", 1, len(negative_hits)))

    # 5. ★ commitment letter normalization and literal diff.
    star_drift = 0
    star_visual_confirmed = 0
    tender_stars = [part.strip() for part in re.split(r"(?<=[。；;\n])", tender_text)
                    if "★" in part and any(modal in part for modal in _OBLIGATION_MODALS)]
    for star in tender_stars:
        normalized_star = normalize_commitment(star)
        if not normalized_star:
            continue
        if commitment_heading_only or (
                commitment_visual_confirmed
                and any(token in star for token in ("承诺函", "声明函", "保证函"))
        ):
            # The commitment letter section contains only a heading plus a
            # verified embedded image; the image OCR is the real commitment and
            # must not be re-judged as a textual omission (VIS-B01-R2).
            star_visual_confirmed += 1
            continue
        normalize_commitment(commitment_text)
        # Locate the closest commitment sentence by shared distinctive terms.
        candidates = [part.strip() for part in re.split(r"(?<=[。；;\n])", commitment_text) if part.strip()]
        best = ""
        best_ratio = 0.0
        for candidate in candidates:
            ratio = difflib.SequenceMatcher(None, normalized_star, normalize_commitment(candidate)).ratio()
            if ratio > best_ratio:
                best, best_ratio = candidate, ratio
        if not best or best_ratio < 0.35:
            continue
        if commitment_visual_confirmed and (
                len(re.sub(r"\s+", "", best)) < 30 or _COMMITMENT_HEADING_RE.match(best.strip())
        ):
            # With verified image OCR, a pure heading is not a commitment body.
            continue
        normalized_best = normalize_commitment(best)
        matcher = difflib.SequenceMatcher(None, normalized_star, normalized_best)
        changed = [opcode for opcode in matcher.get_opcodes() if opcode[0] in {"delete", "replace"}]
        removed = "".join(normalized_star[a:b] for _tag, a, b, _c, _d in changed)
        if any(modal in removed for modal in _OBLIGATION_MODALS):
            star_drift += 1
            diff_text = "".join(
                f"[-{normalized_star[a:b]}-]" if tag == "delete" else
                f"[-{normalized_star[a:b]}-][+{normalized_best[c:d]}+]"
                for tag, a, b, c, d in changed[:12]
            )
            findings.append({
                "kind": "disqualify", "severity": "critical",
                "title": "★ 承诺函存在隐性负偏离",
                "reason": "承诺函与招标 ★ 原文归一化比对后，发现硬性义务词被删除或弱化。",
                "next_step": "按招标 ★ 原文逐字恢复义务词、数值和原厂要求后重新签署。",
                "tender_anchors": [], "bid_anchors": [],
                "technical_detail": {
                    "rule": "STAR_COMMITMENT_IMPLICIT_DRIFT",
                    "tender_quote": star, "commitment_quote": best,
                    "diff": diff_text,
                },
            })
    summary.append(_probe("STAR_COMMITMENT_IMPLICIT_DRIFT", "fail" if star_drift else "pass",
                          max(1, len(tender_stars) - star_visual_confirmed), int(star_drift)))

    # 6. Cross-document numeric/SLA consistency.
    conflicts: list[dict[str, Any]] = []
    grouped_values: dict[tuple[str, str, str], dict[str, list[str]]] = {}
    numeric_unverified: set[str] = set()
    for key, pattern in _NUMBER_PATTERNS:
        for role, text in texts.items():
            for match in pattern.finditer(text or ""):
                start, end = match.span()
                context = (text or "")[max(0, start - 24):min(len(text or ""), end + 24)]
                product = next((word for word in ("核心交换机", "交换机", "防火墙", "服务器", "存储",
                                                  "数据库", "软件", "硬件", "设备", "主机")
                                if word in context), "")
                object_key = product or ("software" if any(word in context for word in ("软件", "订阅", "授权"))
                                         else "hardware" if any(word in context for word in ("硬件", "设备", "主机"))
                                         else "general")
                if object_key == "general" and key == "renewal_rate":
                    object_key = "费率"
                level = next((word for word in ("一级", "二级", "三级", "四级")
                              if word in context), "")
                value = float(match.group(1))
                if key in {"sla_minutes", "sla_hours"}:
                    metric = "sla_response"
                    normalized = value * 60 if key == "sla_hours" else value
                    unit = "minutes"
                    identity = (metric, f"{object_key}|{level}", unit)
                elif key == "warranty_years":
                    identity = ("warranty", object_key, "years")
                    normalized, unit = value, "years"
                else:
                    identity = (key, object_key, "raw")
                    normalized, unit = value, "raw"
                bucket = grouped_values.setdefault(identity, {})
                bucket.setdefault(str(normalized), []).append(role)
    for (metric, object_key, unit), values in grouped_values.items():
        if len(values) <= 1:
            continue
        numeric_values = {float(value): roles for value, roles in values.items()}
        tender_values = [value for value, roles in numeric_values.items()
                         if "tender" in roles]
        bid_values = [value for value, roles in numeric_values.items()
                      if any(role != "tender" for role in roles)]
        if tender_values and bid_values:
            if metric == "warranty" and max(bid_values) >= max(tender_values):
                if object_key.startswith("general"):
                    numeric_unverified.add(metric)
                continue
            if metric == "renewal_rate" and min(bid_values) <= min(tender_values):
                if object_key.startswith("general"):
                    numeric_unverified.add(metric)
                continue
            if metric == "sla_response" and min(bid_values) <= max(tender_values):
                if object_key.startswith("general"):
                    numeric_unverified.add(metric)
                continue
        if object_key.startswith("general"):
            numeric_unverified.add(metric)
            continue
        conflicts.append({"metric": metric, "object_key": object_key, "unit": unit,
                          "values": values})
    for metric_key in sorted(numeric_unverified):
        scope.append({"scope_key": f"numeric:{metric_key}",
                      "label": "数值指标未能识别具体设备或条款对象，需人工核对",
                      "reason_code": "NUMERIC_OBJECT_UNVERIFIED",
                      "action": "核对原件并确认数值对应的设备、等级和单位"})
    if conflicts:
        findings.append({
            "kind": "consistency_gap", "severity": "high",
            "title": "跨文档数值或 SLA 口径不一致",
            "reason": "招标、技术标、商务标或承诺函之间存在同指标不同数值/单位/起算口径。",
            "next_step": "统一质保、费率、响应时限等指标后重新体检。",
            "technical_detail": {"rule": "CROSS_DOC_NUMERIC_CONFLICT", "conflicts": conflicts},
        })
    summary.append(_probe("CROSS_DOC_NUMERIC_CONFLICT", "fail" if conflicts else "pass",
                          sum(len(item.get("values", {})) for item in conflicts) or 1,
                          len(conflicts)))

    # 7. Pure-service template residue.
    template_hits = sorted({word for word in _TEMPLATE_WORDS if word in bid_text})
    if template_hits and ("服务" in tender_text or "运营" in tender_text):
        findings.append({
            "kind": "consistency_gap", "severity": "high",
            "title": "纯服务标混入施工模板残留",
            "reason": f"项目为服务采购，但正文出现施工类模板词：{'、'.join(template_hits)}。",
            "next_step": "删除与土建施工无关的模板段落，改为安全运营服务内容。",
            "technical_detail": {"rule": "PURE_SERVICE_TEMPLATE_RESIDUE", "matches": template_hits},
        })
    summary.append(_probe("PURE_SERVICE_TEMPLATE_RESIDUE", "fail" if template_hits else "pass", 1, len(template_hits)))

    # 8. Scan evidence without a vision-capable, consented model is honestly
    #    reported as unverified rather than guessed.
    visual_remaining = _env_int(
        ("GAW_REVIEW_VISUAL_PAGE_BUDGET", "GAW_REVIEW_VISUAL_MAX_IMAGES"),
        _DEFAULT_VISUAL_PAGE_BUDGET, minimum=1, maximum=1000)
    for item in target_files:
        role = str(item.get("role") or "")
        if role not in VISUAL_BID_ROLES or role == "tender":
            continue
        # OOXML bid files are covered by the embedded-image pipeline below;
        # this page-level branch serves PDF/image uploads for every bid role.
        if bool((item.get("clues") or {}).get("ooxml")):
            continue
        if item.get("assembly") is not None:
            # Assembled modules have no registered original to rasterize.
            continue
        page_count = int(item.get("page_count", 0) or 0)
        scan_source = _target_source(item)[0]
        if runtime is not None and visual_remaining > 0:
            result, log_ids, checked, total = _pkg_attr("_visual_review_item")(runtime, item, visual_remaining)
            visual_remaining = max(0, visual_remaining - checked)
            if visual_stats is not None:
                visual_stats["visual_checked"] = int(visual_stats.get("visual_checked", 0)) + checked
                visual_stats["visual_total"] = int(visual_stats.get("visual_total", 0)) + max(total, page_count)
                visual_stats.setdefault("invocation_ids", []).extend([log for log in log_ids if log])
            if result is not None:
                if result.get("reason_code"):
                    scope.append({"scope_key": f"scan:{scan_source}",
                                  "label": str(result.get("label") or "扫描件视觉核验未完成"),
                                  "reason_code": str(result["reason_code"]),
                                  "source_ref": item.get("source_ref"), "page": 1,
                                  "unverified_pages": list(range(1, max(1, page_count) + 1)),
                                  "action": "人工核对原件或重新授权视觉核验"})
                    scan.append({"group_title": item.get("display_name", "扫描件证据"),
                                 "verdict": "pending_verify",
                                 "reason": str(result.get("message") or "视觉核验未完成"),
                                 "missing_pages_or_seals": ["关键页视觉核验未完成"]})
                else:
                    if result.get("unverified_pages"):
                        scope.append({"scope_key": f"scan:{scan_source}",
                                      "label": f"扫描件「{item.get('display_name', '扫描件')}」部分页图未绑定视觉证据",
                                      "reason_code": "VISUAL_EVIDENCE_UNBOUND",
                                      "source_ref": item.get("source_ref"),
                                      "page": int((result.get("unverified_pages") or [0])[0]),
                                      "unverified_pages": result.get("unverified_pages"),
                                      "action": "人工核对未绑定页或重新运行视觉核验"})
                        scan.append({"group_title": item.get("display_name", "扫描件证据"),
                                     "verdict": "pending_verify",
                                     "reason": "部分页图未返回可绑定视觉证据，转人工核对。",
                                     "missing_pages_or_seals": ["未绑定视觉证据页"]})
                    elif page_count > checked:
                        scope.append({"scope_key": f"scan:{scan_source}",
                                      "label": f"扫描件「{item.get('display_name', '扫描件')}」第 {checked + 1}-{page_count} 页超出单文件视觉预算",
                                      "reason_code": "VISUAL_PAGE_BUDGET",
                                      "source_ref": item.get("source_ref"), "page": checked + 1,
                                      "unverified_pages": list(range(checked + 1, page_count + 1)),
                                      "action": "拆分文件或人工核对超出预算页"})
                        scan.append({"group_title": item.get("display_name", "扫描件证据"),
                                     "verdict": "scorable",
                                     "reason": "已使用独立 d066-v3 授权完成视觉页图核验。",
                                     "missing_pages_or_seals": []})
                    else:
                        scan.append({"group_title": item.get("display_name", "扫描件证据"),
                                     "verdict": "scorable",
                                     "reason": "已使用独立 d066-v3 授权完成视觉页图核验。",
                                     "missing_pages_or_seals": []})
        else:
            if visual_stats is not None:
                visual_stats["visual_total"] = int(visual_stats.get("visual_total", 0)) + page_count
            scope.append({"scope_key": f"scan:{scan_source}",
                          "label": f"扫描件证据「{item.get('display_name', '扫描件')}」共 {page_count} 页超出视觉预算或未授权",
                          "reason_code": "VISUAL_PAGE_BUDGET" if runtime is not None else "VISION_CONSENT_REQUIRED",
                          "source_ref": item.get("source_ref"), "page": 1,
                          "unverified_pages": list(range(1, max(1, page_count) + 1)),
                          "action": "拆分文件或人工核对原件"})
            scan.append({"group_title": item.get("display_name", "扫描件证据"),
                         "verdict": "pending_verify",
                         "reason": "未配置、未授权或超出视觉页图预算。",
                         "missing_pages_or_seals": ["关键页视觉核验未完成"]})
    if scope:
        summary.append(_probe("SCAN_EVIDENCE_VISION", "unavailable", len(scope), 0))
    # 8b. Submission forensics from the shared parsing layer with part/locator evidence.
    valid_visual = [item for item in (visual_extracts or [])
                    if isinstance(item, dict) and _visual_extract_passed(item)]
    visual_ids = {str(item.get("source_doc_id") or "") for item in valid_visual if str(item.get("source_doc_id") or "")}
    unscoped_visual = any(not str(item.get("source_doc_id") or "") for item in valid_visual)
    failed_ids = {str(item.get("source_doc_id") or "") for item in (visual_extracts or []) if isinstance(item, dict) and not _visual_extract_passed(item)}
    submission_hits: list[tuple[dict[str, Any], dict[str, Any]]] = []
    missing_visual_hits: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for target in target_files:
        if not isinstance(target, dict) or str(target.get("role") or "") == "tender":
            continue
        clues = target.get("clues") or {}
        forensics = clues.get("submission_forensics") or clues.get("docx_forensics")
        if not isinstance(forensics, dict):
            raw_bytes = target.get("docx_bytes") or target.get("raw_bytes")
            if isinstance(raw_bytes, (bytes, bytearray)):
                from core.services.parsing.docx_pipeline import submission_forensics
                forensics = submission_forensics(bytes(raw_bytes))
        if not isinstance(forensics, dict):
            continue
        source_id = _target_source(target)[0]
        verified = bool((source_id and source_id in visual_ids) or unscoped_visual)
        verified = verified and (source_id or "") not in failed_ids
        for signal in forensics.get("signals") or []:
            if not isinstance(signal, dict):
                continue
            rule = str(signal.get("rule") or "")
            if rule == "MISSING_VISUAL_CHECK":
                if not verified:
                    missing_visual_hits.append((target, signal))
            elif rule in {"IMAGE_CLIPPING", "OLE_EMBEDDING",
                          "TRACKED_CHANGES_OR_COMMENTS", "EXTERNAL_LINK_OR_IMAGE"}:
                submission_hits.append((target, signal))
    submission_meta = {
        "IMAGE_CLIPPING": ("disqualify", "critical", "disqualify", "图片裁切异常或尺寸越界", "校正图片裁切范围后重新体检并回看渲染结果。"),
        "OLE_EMBEDDING": ("disqualify", "critical", "disqualify", "交标文件含 OLE 嵌入对象", "将嵌入对象转为静态附件，清除 OLE 后重新交标。"),
        "TRACKED_CHANGES_OR_COMMENTS": ("disqualify", "critical", "disqualify", "交标文件残留修订或批注", "接受或拒绝全部修订并删除全部批注后重新体检。"),
        "EXTERNAL_LINK_OR_IMAGE": ("disqualify", "critical", "disqualify", "交标文件含外部链接或外链图片", "移除外部链接/外链图片并改为内嵌资源后重新体检。"),
        "MISSING_VISUAL_CHECK": ("consistency_gap", "high", "unverified", "文档含图片或嵌入对象但缺少视觉核验", "完成视觉渲染回看核验或人工核对原件后再判定。"),
    }
    for target, signal in [*submission_hits, *missing_visual_hits]:
        rule = str(signal.get("rule") or "")
        kind, severity, group, title, next_step = submission_meta[rule]
        part, locator = str(signal.get("part") or ""), str(signal.get("locator") or "")
        detail = {key: value for key, value in signal.items() if key != "rule"}
        findings.append({
            "kind": kind, "severity": severity, "title": title, "reason": str(signal.get("detail") or title),
            "next_step": next_step, "report_group": group, "probe_code": rule, "rule": rule,
            "part": part, "locator": locator, "bid_source_doc_id": _target_source(target)[0],
            "technical_detail": {"rule": rule, "part": part, "locator": locator, **detail},
        })
    for rule in ("IMAGE_CLIPPING", "OLE_EMBEDDING", "TRACKED_CHANGES_OR_COMMENTS",
                 "EXTERNAL_LINK_OR_IMAGE", "MISSING_VISUAL_CHECK"):
        if rule == "MISSING_VISUAL_CHECK":
            checked = max(1, sum(1 for target in target_files if isinstance(target, dict)
                                 and str(target.get("role") or "") != "tender"
                                 and isinstance((target.get("clues") or {}).get("submission_forensics"), dict)))
            hits = len(missing_visual_hits)
            summary.append(_probe(rule, "unavailable" if hits else "pass", checked, hits))
        else:
            hits = sum(1 for _target, signal in submission_hits if signal.get("rule") == rule)
            summary.append(_probe(rule, "fail" if hits else "pass", max(1, hits), hits))
    # Stable A-F deterministic probe projection.  The detailed legacy probes
    # above remain available; these codes let the report group and checklist
    # point at one of the six frozen forensic families.
    clue_rows = [item.get("clues") or {} for item in target_files]
    revision_hits = sum(int(clues.get("revision_count", 0) or 0) for clues in clue_rows)
    author_hits = sum(int(clues.get("author_fields", 0) or 0) for clues in clue_rows)
    path_hits = sum(int(clues.get("local_image_paths", 0) or 0) for clues in clue_rows)
    if revision_hits:
        findings.append({
            "kind": "disqualify", "severity": "critical", "report_group": "disqualify",
            "probe_code": "A", "title": "交标 Word 含未接受修订",
            "reason": f"检测到 {revision_hits} 处未接受修订或移入移出标记。",
            "next_step": "接受或拒绝全部修订后重新体检。",
            "technical_detail": {"rule": "PROBE_A_REVISIONS", "revision_count": revision_hits},
        })
    if author_hits or path_hits:
        findings.append({
            "kind": "consistency_gap", "severity": "high", "report_group": "format_privacy",
            "probe_code": "B", "title": "文档作者或图片本机路径泄漏",
            "reason": f"检测到 {author_hits} 个作者字段、{path_hits} 个图片本机路径属性。",
            "next_step": "清空文档属性与图片描述中的本机路径后重新体检。",
            "technical_detail": {"rule": "PROBE_B_PRIVACY", "author_fields": author_hits,
                                 "local_image_paths": path_hits},
        })
    mask_hits = re.findall(r"XX(?:项目|公司)|二〇二X年|20XX年|\*{2,}", bid_text)
    typo_hits = re.findall(r"(客户|服务|支持|系统|工作|采购)\1|提供\s*\d+\s*\.", bid_text)
    if mask_hits or typo_hits:
        findings.append({
            "kind": "consistency_gap", "severity": "high", "report_group": "format_privacy",
            "probe_code": "F", "title": "封面或正文仍有模板掩码",
            "reason": f"检测到 {len(mask_hits) + len(typo_hits)} 处模板掩码、同段叠词或内嵌序号。",
            "next_step": "替换模板占位为真实项目主体、日期和名称，并修正叠词/序号后重新体检。",
            "technical_detail": {"rule": "PROBE_F_TYPO_COVER",
                                 "matches": [*mask_hits[:10], *typo_hits[:10]]},
        })
    # C/D/E structural checks (kept deliberately conservative to avoid guessing).
    c_hits = 0
    c_compared = 0
    c_inconclusive = False
    c_details: dict[str, Any] = {}
    bid_text_join = "\n".join(text for role, text in texts.items() if role != "tender")

    aliases = {"招标项目名称": "项目名称", "采购项目名称": "项目名称", "本项目名称": "项目名称",
               "拟投标项目名称": "项目名称", "项目名称": "项目名称", "本项目编号": "项目编号",
               "拟投标项目编号": "项目编号", "项目编号": "项目编号", "招标编号": "项目编号", "采购编号": "项目编号",
               "标段编号": "标段编号", "投标人名称": "投标人", "供应商名称": "投标人",
               "投标人": "投标人", "供应商": "投标人", "被授权人": "被授权人",
               "授权代表": "授权代表", "授权接收人": "授权接收人"}
    label_pattern = "|".join(re.escape(label) for label in sorted(aliases, key=len, reverse=True))
    field_pattern = re.compile(rf"(?:^|[|│\t])[ \t]*({label_pattern})[ \t]*[：:][ \t]*([^\n，。；;|│]{{2,100}})")

    def normalized_values(value: str) -> set[str]:
        value = unicodedata.normalize("NFKC", value).strip()
        declared = re.match(r"^(.*?)[（(]以下简称[“\"']?([^”\"'）)]+)[”\"']?[）)]$", value)
        values = (declared.group(1), declared.group(2)) if declared else (value,)
        return {re.sub(r"\s+", "", item).casefold() for item in values if item.strip()}

    def fields_for(target: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
        fields: dict[str, list[dict[str, Any]]] = {}
        historical = False
        for line in str(target.get("text") or "").splitlines():
            stripped = line.strip()
            if re.fullmatch(r"(?:原|历史|既有)(?:项目|合同)(?:信息|情况|资料|经历)?[：:]?", stripped):
                historical = True
                continue
            if (re.fullmatch(r"(?:本|拟投标|本次招标|本次采购)(?:项目|合同)?(?:信息|情况|资料)?[：:]?", stripped)
                    or re.match(r"^(?:本项目|拟投标项目)(?:名称|编号)[：:]", stripped)
                    or _section_heading_level(stripped) is not None):
                historical = False
            if not historical:
                for match in field_pattern.finditer(line):
                    label, value = match.group(1), match.group(2).strip(" ：:，。；;")
                    if (not value or re.fullmatch(r"[_＿—\s*]+|待填写|待确定|不适用|无|X{2,}", value, re.IGNORECASE)):
                        continue
                    fields.setdefault(aliases[label], []).append({
                        "value": value, "normalized": normalized_values(value),
                        "source_doc_id": _target_source(target)[0], "role": str(target.get("role") or ""),
                    })
        return fields

    tender_fields: dict[str, list[dict[str, Any]]] = {}
    bid_fields: dict[str, list[dict[str, Any]]] = {}
    for target in target_files:
        destination = tender_fields if target.get("role") == "tender" else bid_fields
        for key, values in fields_for(target).items():
            destination.setdefault(key, []).extend(values)

    def add_field_conflict(key: str, expected: dict[str, Any], actual: dict[str, Any]) -> None:
        nonlocal c_hits
        if expected["normalized"] & actual["normalized"]:
            return
        c_hits += 1
        c_details[f"{key}:{c_hits}"] = {
            "tender": expected["value"], "bid": actual["value"],
            "expected_role": expected["role"], "expected_source_doc_id": expected["source_doc_id"],
            "bid_source_doc_id": actual["source_doc_id"],
        }

    for key in ("项目名称", "项目编号", "标段编号", "被授权人", "授权接收人"):
        expected = tender_fields.get(key) or []
        actual = bid_fields.get(key) or []
        if not expected or not actual:
            continue
        canonical = expected[0]
        if any(not (canonical["normalized"] & item["normalized"]) for item in expected[1:]):
            c_inconclusive = True
            continue
        for item in actual:
            c_compared += 1
            add_field_conflict(key, canonical, item)
    bidders = bid_fields.get("投标人") or []
    if bidders:
        for item in bidders[1:]:
            c_compared += 1
            add_field_conflict("投标人", bidders[0], item)
    if c_hits:
        findings.append({
            "kind": "disqualify", "severity": "critical", "report_group": "disqualify",
            "probe_code": "C", "title": "投标主体或项目名称不一致",
            "reason": "项目名称、编号或投标主体字段存在不一致。",
            "next_step": "核对封面、授权书和落款中的项目名称、编号与授权主体。",
            "technical_detail": {"rule": "PROBE_C_SUBJECT_PROJECT", "fields": c_details},
        })

    d_hits = 0
    d_inconclusive = 0
    d_details: list[dict[str, Any]] = []
    for target in target_files:
        if target.get("role") == "tender":
            continue
        clues = target.get("clues") or {}
        structure = clues.get("section_structure")
        sections = (structure if clues.get("ooxml") and isinstance(structure, list)
                    else _text_section_structure(str(target.get("text") or "")))
        for section_index, section in enumerate(sections):
            if not isinstance(section, dict) or section.get("has_content"):
                continue
            if section.get("unverified_image"):
                d_inconclusive += 1
                source_id = _target_source(target)[0]
                scope.append({"scope_key": f"probe-d:{source_id}:{section_index}",
                              "label": f"章节「{section.get('heading') or '未命名'}」的图片未能读取",
                              "reason_code": "SECTION_IMAGE_UNREADABLE",
                              "source_ref": target.get("source_ref"),
                              "action": "人工核对章节图片或重新上传原件"})
                continue
            d_hits += 1
            if len(d_details) < 20:
                d_details.append({"heading": str(section.get("heading") or ""),
                                  "source_doc_id": _target_source(target)[0]})
    if d_hits:
        findings.append({
            "kind": "consistency_gap", "severity": "high", "report_group": "format_privacy",
            "probe_code": "D", "title": "存在空章或连续标题",
            "reason": "检测到标题后直接进入下一标题，章内没有有效正文；纯图章节不按空章处理。",
            "next_step": "补齐空章正文或删除空标题。",
            "technical_detail": {"rule": "PROBE_D_EMPTY_CHAPTER", "sections": d_details},
        })

    e_hits = 0
    e_inconclusive = 0
    e_details: dict[str, Any] = {}
    mandatory_markers = re.compile(r"必须|应当|须|应提供|应填写|需|要求|必填|强制|不得|规定")
    required_lines: list[tuple[dict[str, Any], str]] = []
    if state.get("mode") != "technical":
        for target in target_files:
            if target.get("role") != "tender":
                continue
            for line in str(target.get("text") or "").splitlines():
                if (mandatory_markers.search(line) and re.search(
                        r"姓名|职称|人员表|人员配置|简历|履历|签章|盖章|加盖.{0,8}章|法定代表人|授权代表", line)):
                    required_lines.append((target, line.strip()))
    anchored_lines = [(target, line) for target, line in required_lines
                      if _target_source(target)[0] and _target_source(target)[1]]
    mandatory_text = "\n".join(line for _target, line in anchored_lines)
    mandatory_people = bool(re.search(r"姓名|职称|人员表|人员配置|简历|履历", mandatory_text))
    if mandatory_people:
        if ("职称" in mandatory_text and ("姓名" in bid_text_join or "人员表" in bid_text_join)
                and "职称" not in bid_text_join):
            e_hits += 1
            e_details["missing_title"] = "人员表缺少职称列"
        person_starts: list[tuple[int, str]] = []
        for index, line in enumerate(bid_text_join.splitlines()):
            match = re.search(r"(?:姓名|人员)\s*[：:]?\s*([\u4e00-\u9fff]{2,4})", line)
            if match:
                person_starts.append((index, match.group(1)))
            elif "姓名" not in line and "人员" not in line:
                cells = [part.strip() for part in re.split(r"\s{2,}|\t|\|", line) if part.strip()]
                if len(cells) >= 2 and re.fullmatch(r"[\u4e00-\u9fff]{2,4}", cells[1] or ""):
                    person_starts.append((index, cells[1]))
        experiences: dict[tuple[str, str], list[tuple[int, ...]]] = {}
        uncertain_people: set[str] = set()
        for order, (line_index, name) in enumerate(person_starts):
            end_index = person_starts[order + 1][0] if order + 1 < len(person_starts) else len(
                bid_text_join.splitlines())
            block = "\n".join(bid_text_join.splitlines()[line_index:end_index])
            for line in block.splitlines():
                if not re.search(r"项目经历|项目名称|工程名称|工作经历|任职经历", line):
                    continue
                years = tuple(int(value) for value in re.findall(r"(?<!\d)(20\d{2})(?!\d)", line))
                identity = re.sub(r"(?<!\d)20\d{2}(?!\d)|项目经历|项目名称|工程名称|工作经历|任职经历", "", line)
                identity = re.sub(r"年份|时间|日期|开始|结束|起止|至今|现在|目前|present|ongoing|年|月|日|至", "", identity,
                                  flags=re.IGNORECASE)
                identity = re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", identity).casefold())
                if (len(identity) < 2 or not 1 <= len(years) <= 2
                        or re.search(r"至今|现在|目前|present|ongoing", line, re.IGNORECASE)):
                    uncertain_people.add(name)
                    continue
                experiences.setdefault((name, identity), []).append(years)
            if "职称" in mandatory_text and "姓名" in block and "职称" not in block:
                e_hits += 1
                e_details.setdefault("missing_title_rows", []).append(name)
        for (name, experience), year_sets in experiences.items():
            if len(year_sets) < 2 or len({len(years) for years in year_sets}) != 1:
                continue
            if len(set(year_sets)) > 1:
                e_hits += 1
                e_details.setdefault("resume_date_conflicts", []).append(
                    {"name": name, "experience": experience,
                     "years": sorted({year for years in year_sets for year in years})})
        if uncertain_people:
            e_inconclusive = len(uncertain_people)
            scope.append({"scope_key": "probe-e:unverified-experience",
                          "label": "部分人员经历的项目或日期无法准确比对",
                          "reason_code": "PERSONNEL_EXPERIENCE_UNVERIFIED",
                          "action": "人工核对人员履历原件与相关项目经历"})
    signature_terms = [term for term in ("签章", "盖章", "法定代表人", "授权代表") if term in mandatory_text]
    if re.search(r"加盖.{0,8}章", mandatory_text) and "盖章" not in signature_terms:
        signature_terms.append("盖章")
    missing_signature = [term for term in signature_terms if term not in bid_text_join
                         and not (term in {"签章", "盖章"} and re.search(r"签章|盖章|加盖.{0,8}章", bid_text_join))]
    if signature_terms and missing_signature:
        e_hits += 1
        e_details.setdefault("missing_signature", []).extend(missing_signature)
    if e_hits:
        tender_target, tender_quote = anchored_lines[0]
        findings.append({"kind": "score_risk", "severity": "high",
                         "report_group": "format_privacy", "probe_code": "E",
                         "title": "强制人员/格式项存在缺失或不一致",
                         "reason": "招标强制格式要求的人员姓名、职称、履历日期或签章授权项未满足。",
                         "next_step": "按招标格式补齐人员姓名、职称、履历和签章授权项。",
                         "tender_source_doc_id": _target_source(tender_target)[0],
                         "tender_quote": tender_quote,
                         "technical_detail": {"rule": "PROBE_E_PEOPLE_FORMAT", **e_details}})
    summary.extend([
        _probe("A", "fail" if revision_hits or comment_count else "pass",
               max(1, revision_hits + comment_count), revision_hits + comment_count),
        _probe("B", "fail" if author_hits or path_hits else "pass",
               max(1, author_hits + path_hits), author_hits + path_hits),
        _probe("C", "fail" if c_hits else "unavailable" if not tender_text or c_inconclusive or not c_compared else "pass",
               max(1, len(tender_text)), c_hits),
        _probe("D", "fail" if d_hits else "unavailable" if d_inconclusive else "pass",
               max(1, len(bid_text_join.splitlines())), d_hits),
        _probe("E", "fail" if e_hits else "unavailable" if e_inconclusive or not anchored_lines else "pass",
               max(1, len(target_files)), e_hits),
        _probe("F", "fail" if mask_hits or typo_hits else "pass",
               max(1, len(mask_hits) + len(typo_hits)), len(mask_hits) + len(typo_hits)),
    ])
    group_for_kind = {"disqualify": "disqualify", "score_risk": "score_risk",
                      "verified": "verified"}
    rule_probe = {
        "DOCX_COMMENTS_NONZERO": "A", "PROBE_A_REVISIONS": "A", "PROBE_B_PRIVACY": "B",
        "PAGE_OR_TOC_FIELD_DEFECT": "E", "UNRESOLVED_PLACEHOLDER": "F",
        "LAYOUT_OR_TABLE_BREAK_DEFECT": "E", "PROBE_F_TYPO_COVER": "F",
    }
    for item in findings:
        technical = item.setdefault("technical_detail", {})
        item.setdefault("report_group", group_for_kind.get(str(item.get("kind")), "format_privacy"))
        item.setdefault("probe_code", rule_probe.get(str(technical.get("rule")), "E"))
        item.setdefault("evidence_refs", list(item.get("tender_anchors") or []) +
                        list(item.get("bid_anchors") or []))
    _annotate_finding_sources(findings, target_files)
    return findings, summary, scope, scan

def forensic_probes(target_files: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Public deterministic probe entry used by evals and unit tests."""
    return _pkg_attr("_forensic_probe_findings")({"target_files": target_files})

