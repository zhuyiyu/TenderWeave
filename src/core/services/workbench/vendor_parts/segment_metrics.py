"""Persist vendor file segment and structured metric projections."""

from __future__ import annotations

from typing import Any

from core.services.workbench.repository import iso, json_dump


def _persist_vendor_segments_metrics(
    conn,
    scope,
    *,
    vendor_id: str,
    file_id: str,
    file_revision: int,
    source_sha256: str,
    material_kind: str,
    page_count: int,
    visual_state: dict[str, Any] | None = None,
    verified_facts: list[dict[str, Any]] | None = None,
) -> int:
    """Persist vendor_file_segments/vendor_structured_metrics for parsed vendor material."""
    org = str(getattr(scope, "org_id", "default") or "default")
    now = iso()
    kind_map = {
        "brochure": "official_brochure_whitepaper",
        "test_report": "cnas_cma_report",
        "qualification_cert": "qualification_cert",
        "authorization": "stamped_authorization",
        "vendor_service_commitment": "vendor_service_commitment",
        "bom_config": "bom_config",
    }
    seg_kind = kind_map.get(material_kind, "other")
    rank_map = {
        "cnas_cma_report": 1,
        "bom_config": 2,
        "official_brochure_whitepaper": 3,
        "vendor_service_commitment": 4,
        "stamped_authorization": 4,
        "other": 5,
    }
    visual = (visual_state or {}).get("visual") or {}
    observations = visual.get("observations") or []
    written = 0
    pages_seen = set()
    for idx, obs in enumerate(observations):
        if not isinstance(obs, dict):
            continue
        page_no = int(obs.get("page_ref") or obs.get("page_no") or idx + 1)
        pages_seen.add(page_no)
        raw_text = str(obs.get("summary") or obs.get("text") or obs.get("description") or "")
        segment_id = f"SEG-{file_id}-{page_no}"
        conn.execute(
            "DELETE FROM vendor_file_segments WHERE org_id=? AND project_id=? AND lot_id=? AND file_id=? AND file_revision=? AND segment_id=?",
            (org, scope.project_id, scope.lot_id, file_id, max(1, int(file_revision)), segment_id),
        )
        conn.execute(
            """INSERT INTO vendor_file_segments(
                   org_id,project_id,lot_id,file_id,file_revision,segment_id,vendor_id,start_page,end_page,
                   segment_kind,addressee_entity,cert_no,valid_until,eligibility_status,authority_rank,
                   parser_engine,raw_text,table_html_json,issuer_org,seal_detected,source_sha256,created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                org,
                scope.project_id,
                scope.lot_id,
                file_id,
                max(1, int(file_revision)),
                segment_id,
                vendor_id,
                max(1, page_no),
                max(1, page_no),
                seg_kind,
                str(obs.get("addressee_entity") or ""),
                str(obs.get("cert_no") or ""),
                str(obs.get("valid_until") or "") or None,
                "eligible",
                rank_map.get(seg_kind, 5),
                "deepseek_v4_1_vision",
                raw_text,
                json_dump(obs.get("tables") or []),
                str(obs.get("issuer_org") or ""),
                1 if obs.get("seal_detected") else 0,
                source_sha256,
                now,
            ),
        )
        written += 1
    for fact in verified_facts or []:
        if not isinstance(fact, dict):
            continue
        value = str(fact.get("observed_value") or fact.get("source_excerpt") or "").strip()
        if not value:
            continue
        metric_key = str(fact.get("metric_key") or fact.get("requirement_id") or "metric")
        metric_id = f"MET-{file_id}-{abs(hash((metric_key, value))) % 10**12}"
        page = fact.get("page_ref") if isinstance(fact.get("page_ref"), int) else None
        conn.execute(
            "DELETE FROM vendor_structured_metrics WHERE org_id=? AND project_id=? AND lot_id=? AND metric_id=?",
            (org, scope.project_id, scope.lot_id, metric_id),
        )
        conn.execute(
            """INSERT INTO vendor_structured_metrics(
                   org_id,project_id,lot_id,metric_id,vendor_id,file_id,file_revision,segment_id,
                   product_model,metric_key,value_scope,raw_value,canonical_value,canonical_unit,
                   unit_family,comparator,valid_until,authority_rank,source_page,bbox_json,element_id,created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                org,
                scope.project_id,
                scope.lot_id,
                metric_id,
                vendor_id,
                file_id,
                max(1, int(file_revision)),
                f"SEG-{file_id}-{page or 1}",
                str(fact.get("product_model") or ""),
                metric_key,
                str(fact.get("value_scope") or "actual_configured"),
                value,
                None,
                "",
                "",
                "",
                None,
                rank_map.get(seg_kind, 5),
                page,
                "null",
                str(fact.get("element_id") or ""),
                now,
            ),
        )
        written += 1
    if not observations and page_count > 0:
        for page_no in range(1, int(page_count) + 1):
            seg_id = f"SEG-{file_id}-{page_no}"
            conn.execute(
                "DELETE FROM vendor_file_segments WHERE org_id=? AND project_id=? AND lot_id=? AND file_id=? AND file_revision=? AND segment_id=?",
                (org, scope.project_id, scope.lot_id, file_id, max(1, int(file_revision)), seg_id),
            )
            conn.execute(
                """INSERT INTO vendor_file_segments(
                       org_id,project_id,lot_id,file_id,file_revision,segment_id,vendor_id,start_page,end_page,
                       segment_kind,addressee_entity,cert_no,valid_until,eligibility_status,authority_rank,
                       parser_engine,raw_text,table_html_json,issuer_org,seal_detected,source_sha256,created_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    org,
                    scope.project_id,
                    scope.lot_id,
                    file_id,
                    max(1, int(file_revision)),
                    seg_id,
                    vendor_id,
                    page_no,
                    page_no,
                    seg_kind,
                    "",
                    "",
                    None,
                    "eligible",
                    rank_map.get(seg_kind, 5),
                    "source_parser",
                    "",
                    "[]",
                    "",
                    0,
                    source_sha256,
                    now,
                ),
            )
            written += 1
    return written
