from __future__ import annotations

import re
from typing import Any, cast
from core.errors import InvalidInputError
from core.models import ActorContext, Scope
from core.services.workbench.repository import StaleRevisionError, iso, json_dump, json_load, new_id, next_source_version, source_key
from .risk import _DeviationBase, _FLAG_VERDICT, _build_rich_spans, _match_status, _norm, _risk_status, _sanitize_pipe_artifacts, _strip_response_style

_IMPORT_PENDING_MARK_RE = re.compile(r"待补|待核实|待提供|缺证|暂缺|未提供|未体现")
_QTY_UNIT_RE = re.compile(
    r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(Tbps|Gbps|Mbps|IOPS|Mpps|TB|GB|MB|PB|GE|ms|μs|us|KW|MW|kW|GHz|MHz|Hz|W|V|A|核|路|口|端口|台|套|年|个月|天|小时|%|s)(?![A-Za-z])",
    re.I,
)
_UNIT_DIM_FACTOR: dict[str, tuple[str, float]] = {
    "mb": ("cap", 1.0), "gb": ("cap", 1024.0), "tb": ("cap", 1024.0 ** 2), "pb": ("cap", 1024.0 ** 3),
    "mbps": ("rate", 1.0), "gbps": ("rate", 1000.0), "tbps": ("rate", 1000.0 ** 2),
    "μs": ("time", 0.001), "us": ("time", 0.001), "ms": ("time", 1.0), "s": ("time", 1000.0),
    "w": ("power", 1.0), "kw": ("power", 1000.0), "mw": ("power", 1000.0 ** 2),
    "hz": ("freq", 1.0), "mhz": ("freq", 1000.0 ** 2), "ghz": ("freq", 1000.0 ** 3),
}
_BARE_MODEL_RE = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z]{2,6}[-_]?\d{3,}[A-Za-z0-9]*)(?![A-Za-z0-9_])")
_LABEL_MODEL_RE = re.compile(r"(?:产品型号|设备型号|规格型号|型号|model)\s*[:：为]?\s*([A-Za-z0-9][A-Za-z0-9._\-]{1,30})", re.I)
_STD_PREFIXES = frozenset({"gb", "gbt", "iso", "iec", "ieee", "itu", "rfc", "ansi"})


def _canon_quantities(text: str) -> list[tuple[float, str, str]]:
    out: list[tuple[float, str, str]] = []
    for val, unit, op in _quantities(text):
        dim, factor = _UNIT_DIM_FACTOR.get(unit.casefold(), (unit.casefold(), 1.0))
        out.append((val * factor, dim, op))
    return out


def _model_codes(text: str) -> set[str]:
    codes: set[str] = set()
    raw_tokens = [m.group(1) for m in _LABEL_MODEL_RE.finditer(str(text or ""))]
    raw_tokens += [m.group(1) for m in _BARE_MODEL_RE.finditer(str(text or ""))]
    for tok in raw_tokens:
        letters = re.match(r"[A-Za-z]+", tok)
        if letters and letters.group(0).casefold() in _STD_PREFIXES:
            continue
        code = re.sub(r"[\s_\-]", "", tok).casefold()
        if code:
            codes.add(code)
    return codes
_STD_IMPORT_HEADERS = frozenset({
    "序号", "项次", "招标条款路径与标记", "招标要求", "我方应答", "投标响应", "投标规格", "招标规格",
    "偏离情况", "偏离说明", "投标文件章节及条款号",
})


def _font_is_red(font: Any) -> bool:
    color = getattr(font, "color", None)
    rgb = str(getattr(color, "rgb", "") or "").upper()
    return bool(rgb) and rgb.endswith("FF0000")


def _cell_parts_and_text(cell: Any) -> tuple[str, list[tuple[str, bool]]]:
    val = getattr(cell, "value", cell)
    if val is None:
        return "", []
    if isinstance(val, (list, tuple)) or (hasattr(val, "__iter__") and not isinstance(val, (str, bytes, int, float))):
        parts: list[tuple[str, bool]] = []
        for part in val:
            ptxt = str(getattr(part, "text", part) or "")
            if ptxt:
                parts.append((ptxt, _font_is_red(getattr(part, "font", None))))
        if parts:
            return "".join(t for t, _ in parts), parts
    txt = val if isinstance(val, str) else str(val)
    return txt, [(txt, _font_is_red(getattr(cell, "font", None)))]


def _align_import_spans(parts: list[tuple[str, bool]], target: str) -> list[dict[str, Any]]:
    """Map original cell rich-text red/black runs onto trimmed cell text without losing partial red marks."""
    if not parts or not target:
        return []
    raw = "".join(t for t, _ in parts)
    lead, trail = len(raw) - len(raw.lstrip()), len(raw.rstrip())
    out: list[dict[str, Any]] = []
    pos = 0
    for ptxt, is_red in parts:
        a, b = max(pos, lead), min(pos + len(ptxt), trail)
        if b > a:
            piece = ptxt[a - pos:b - pos]
            color = "red" if is_red else "black"
            if out and out[-1]["color"] == color:
                out[-1]["text"] += piece
            else:
                out.append({"text": piece, "color": color, "source": "human_edit_import", "asset_id": None, "vendor_id": None})
        pos += len(ptxt)
    return out if "".join(str(s["text"]) for s in out) == target else []


def _quantities(text: str) -> list[tuple[float, str, str]]:
    out: list[tuple[float, str, str]] = []
    for m in _QTY_UNIT_RE.finditer(str(text or "")):
        prefix = text[max(0, m.start() - 5):m.start()]
        op = "min" if re.search(r"[≥>]|至少|不低于|不少于|以上", prefix) else (
            "max" if re.search(r"[≤<]|至多|不超过|不高于|以内|最高", prefix) else "eq"
        )
        out.append((float(m.group(1)), m.group(2).casefold(), op))
    return out


def _response_evidence_conflict(new_text: str, evidence_texts: list[str], evidence_models: list[str]) -> bool:
    ev_by_dim: dict[str, list[tuple[float, str]]] = {}
    for text in evidence_texts:
        for val, dim, op in _canon_quantities(text):
            ev_by_dim.setdefault(dim, []).append((val, op))
    for val, dim, _op in _canon_quantities(new_text):
        evs = ev_by_dim.get(dim)
        if not evs:
            continue
        ok = any(
            (ev_op == "min" and val >= ev_val - 1e-9)
            or (ev_op == "max" and val <= ev_val + 1e-9)
            or abs(val - ev_val) < 1e-9
            for ev_val, ev_op in evs
        )
        if not ok:
            return True
    ev_model_codes = {re.sub(r"[\s_\-]", "", str(em)).casefold() for em in evidence_models if str(em or "").strip()}
    return bool(ev_model_codes and (_model_codes(new_text) - ev_model_codes))


def col_fallback(headers: list[str], *tokens: str, exclude: tuple[str, ...] = (), avoid: Any = ()) -> int | None:
    avoid_set = set(avoid or ())
    for cidx, name in enumerate(headers):
        if cidx in avoid_set:
            continue
        low = name.casefold()
        if any(t.casefold() in low for t in tokens) and not any(ex in name for ex in exclude):
            return cidx
    return None


def _quote_conflict(imported: str, original: str) -> bool:
    from difflib import SequenceMatcher
    a = re.sub(r"[\s★▲#＃|｜]", "", str(imported or "")).casefold()
    b = re.sub(r"[\s★▲#＃|｜]", "", str(original or "")).casefold()
    if not a or not b or a in b or b in a:
        return False
    return SequenceMatcher(None, a[:300], b[:300]).ratio() < 0.45


class _DeviationImportEditedMixin(_DeviationBase):
    def _import_batch_impl(
        self,
        scope: Scope,
        actor: ActorContext,
        *,
        filename: str,
        data: bytes,
        expected_deviation_revision: int,
        operation_key: str,
        allow_rule_fallback: bool,
        domain: str,
        staged: list[tuple[Any, str]],
    ) -> dict[str, Any]:
        import hashlib

        if allow_rule_fallback:
            raise InvalidInputError("原厂偏离表必须使用真语义比对，不支持规则兜底", field="allow_rule_fallback")
        request = {
            "filename": filename,
            "sha256": hashlib.sha256(data).hexdigest(),
            "expected": expected_deviation_revision,
            "domain": domain,
        }
        with self.repo.transaction(scope, actor) as (paths, conn, _repo):
            previous = self.repo.idempotent(conn, scope, actor, "deviation.import", operation_key, request)
            if previous:
                return previous
            self._check_revision(conn, scope, expected_deviation_revision)
            snapshot_baseline = int(self.repo.state(conn, scope)["baseline_revision"])
            from core.storage.business import commit_transaction

            commit_transaction(conn)  # parsing and LLM run outside the SQLite write lock
            parsed_rows, sheet_name = self._import_rows(filename, data)
            if not parsed_rows:
                raise InvalidInputError("偏离表没有可识别的数据行", field="file")
            if any(len(cell) > 4000 for row in parsed_rows for cell in row["cells"]):
                raise InvalidInputError("导入表格单元格文本超过 4000 字安全上限", field="file")
            if len(parsed_rows) > 600:
                raise InvalidInputError("单次导入最多 600 行，请拆分文件后重试", field="file")
            current_rows = []
            for current in conn.execute(
                "SELECT * FROM deviation_current WHERE project_id=? AND lot_id=? AND is_deleted=0 "
                "AND domain=? ORDER BY display_order,row_id",
                (scope.project_id, scope.lot_id, domain),
            ):
                row = self._row(conn, scope, current["row_id"])
                if row is not None:
                    current_rows.append(row)
            candidates = [
                {
                    "row_id": row["row_id"],
                    "revision": row["revision"],
                    "req_id": row["requirement"]["req_id"] if row["requirement"] else None,
                    "section_path": row["section_path"],
                    "requirement_text": row["requirement_text"],
                    "concise_item_name": row["concise_item_name"],
                    "response_text": row["response_text"],
                }
                for row in current_rows
                if len(str(row["requirement_text"] or "")) <= 4000
            ]
            from core.services.workbench.llm_client import CallContext, ChatMessage
            from pydantic import BaseModel, Field

            class VendorDiff(BaseModel):
                vendor_row_index: int
                matched_requirement_id: str | None = None
                match_status: str = "unmatched"
                risk_summary: str | None = None
                shrinkage_details: list[str] | None = None
                suggested_response: str | None = None
                response_col: int | None = Field(default=None, strict=True)

            class Envelope(BaseModel):
                vendor_diff_rows: list[VendorDiff] = Field(default_factory=list)

            batch_size = 25
            batches = [parsed_rows[index : index + batch_size] for index in range(0, len(parsed_rows), batch_size)]
            batch_results: list[tuple[list[VendorDiff], list[str]]] = [([], []) for _ in batches]

            def _compare_batch(batch_index: int, batch: list[dict[str, Any]]) -> None:
                selected_candidates: dict[str, dict[str, Any]] = {}
                for source_row in batch:
                    column = source_row.get("requirement_col")
                    quote = (
                        source_row["cells"][column - 1]
                        if type(column) is int and 1 <= column <= len(source_row["cells"])
                        else ""
                    )
                    exact = [row for row in candidates if quote and _norm(quote) == _norm(row["requirement_text"])]
                    if len(exact) == 1:
                        ranked = exact
                    else:
                        source_text = source_row["text"]
                        ranked = sorted(
                            candidates,
                            key=lambda row: len(
                                set(source_text) & set(row["requirement_text"] + row["concise_item_name"])
                            ),
                            reverse=True,
                        )[:3]
                    for candidate in ranked:
                        selected_candidates[candidate["row_id"]] = candidate
                current_context = "\n".join(
                    f"CURRENT:{row['row_id']}|REQ:{row['req_id']}|{row['requirement_text'][:4000]}"
                    for row in sorted(
                        selected_candidates.values(), key=lambda item: (str(item["req_id"]), str(item["row_id"]))
                    )
                )
                context = "\n".join(
                    f"ROW:{row['vendor_row_index']}|requirement_col:{row.get('requirement_col')}|"
                    f"response_col:{row.get('response_col')}|{json_dump(row['cells'])}"
                    for row in batch
                )
                batch_result = self.core.workbench.llm.chat_json_sync(
                    "deviation",
                    [
                        ChatMessage("system", "只输出严格 JSON；对原厂数据行逐行比对，不编造 ID。"),
                        ChatMessage(
                            "user",
                            "逐行返回 vendor_row_index、matched_requirement_id、match_status、"
                            "risk_summary、shrinkage_details、response_col；response_col 为应答的"
                            "1-based 物理列号（A=1），无法确认时为 null。"
                            "当已标明的招标要求列与唯一目标要求全文一致、应答非空且没有缩水或负偏离时，"
                            "明确返回 match_status='exact_match'、risk_summary='无风险'、"
                            "shrinkage_details=[]；不能确认时返回 partial 或 unmatched，不得猜测。\n当前偏离表：\n"
                            + current_context
                            + "\n本批原厂数据：\n"
                            + context,
                        ),
                    ],
                    Envelope,
                    context=CallContext(
                        scope,
                        actor,
                        f"{operation_key}:batch:{batch_index}",
                        purpose="regular",
                        thinking="none",
                        task_call_kind="deviation_import",
                    ),
                    max_output_tokens=None,
                )
                batch_diffs = list(batch_result.value.vendor_diff_rows)
                if not batch_diffs:
                    converted = []
                    for item in getattr(batch_result.value, "draft_rows", []) or []:
                        if isinstance(item, dict) and "vendor_row_index" in item:
                            try:
                                converted.append(VendorDiff(**item))
                            except Exception:
                                continue
                    batch_diffs = converted
                batch_indexes = {row["vendor_row_index"] for row in batch}
                returned_indexes = {item.vendor_row_index for item in batch_diffs}
                if returned_indexes != batch_indexes and sorted(returned_indexes) == list(range(1, len(batch) + 1)):
                    mapping = {index + 1: int(row["vendor_row_index"]) for index, row in enumerate(batch)}
                    for item in batch_diffs:
                        item.vendor_row_index = mapping.get(item.vendor_row_index, item.vendor_row_index)
                missing = batch_indexes - {item.vendor_row_index for item in batch_diffs}
                batch_logs = [getattr(getattr(batch_result, "invocation", None), "log_id", None)]
                if missing:
                    missing_rows = [row for row in batch if row["vendor_row_index"] in missing]
                    retry_context = "\n".join(
                        f"ROW:{row['vendor_row_index']}|requirement_col:{row.get('requirement_col')}|"
                        f"response_col:{row.get('response_col')}|{json_dump(row['cells'])}"
                        for row in missing_rows
                    )
                    retry = self.core.workbench.llm.chat_json_sync(
                        "deviation",
                        [
                            ChatMessage("system", "只输出严格 JSON，逐行补齐指定原厂行，不编造 ID。"),
                            ChatMessage(
                                "user",
                                "只比对以下缺失原厂行，必须每行返回 vendor_diff_rows：\n当前偏离表：\n"
                                + current_context
                                + "\n本批缺失原厂行：\n"
                                + retry_context,
                            ),
                        ],
                        Envelope,
                        context=CallContext(
                            scope,
                            actor,
                            f"{operation_key}:batch:{batch_index}:retry",
                            purpose="regular",
                            thinking="none",
                            task_call_kind="deviation_import",
                        ),
                        max_output_tokens=None,
                    )
                    batch_logs.append(getattr(getattr(retry, "invocation", None), "log_id", None))
                    batch_diffs.extend(
                        item for item in retry.value.vendor_diff_rows if item.vendor_row_index in missing
                    )
                if (
                    len({item.vendor_row_index for item in batch_diffs}) != len(batch_diffs)
                    or {item.vendor_row_index for item in batch_diffs} != batch_indexes
                ):
                    raise InvalidInputError("模型返回的原厂行号缺失、重复或越界", field="vendor_diff_rows")
                batch_results[batch_index] = (batch_diffs, [item for item in batch_logs if item])

            from concurrent.futures import ThreadPoolExecutor

            failed_batches: list[dict[str, Any]] = []
            with ThreadPoolExecutor(max_workers=3) as pool:
                futures = [(index, pool.submit(_compare_batch, index, batch)) for index, batch in enumerate(batches)]
                for index, future in futures:
                    try:
                        future.result()
                    except Exception as exc:
                        failed_batches.append(
                            {
                                "batch_index": index,
                                "code": str(getattr(exc, "code", "IMPORT_BATCH_FAILED")),
                                "message": str(getattr(exc, "message", "该分片比对失败")),
                                "row_indexes": [row["vendor_row_index"] for row in batches[index]],
                            }
                        )
            diffs: list[VendorDiff] = []
            log_ids: list[str] = []
            for batch_diffs, batch_logs in batch_results:
                diffs.extend(batch_diffs)
                log_ids.extend(batch_logs)
            expected_indexes = {int(row["vendor_row_index"]) for row in parsed_rows}
            actual_indexes = [item.vendor_row_index for item in diffs]
            if (
                len(actual_indexes) != len(set(actual_indexes))
                or not set(actual_indexes) <= expected_indexes
                or (not failed_batches and set(actual_indexes) != expected_indexes)
            ):
                raise InvalidInputError("模型返回的原厂行号缺失、重复或越界", field="vendor_diff_rows")
            from core.storage.business import begin_transaction, lock_workbench_state

            begin_transaction(conn)
            lock_workbench_state(conn, scope)
            previous = self.repo.idempotent(conn, scope, actor, "deviation.import", operation_key, request)
            if previous:
                return previous
            self._check_revision(conn, scope, expected_deviation_revision)
            if int(self.repo.state(conn, scope)["baseline_revision"]) != snapshot_baseline:
                raise StaleRevisionError("招标基线在导入期间已更新，请刷新后重试")
            req_to_row = {row["req_id"]: row for row in candidates if row["req_id"]}
            row_to_candidate = {row["row_id"]: row for row in candidates}
            source_doc_id = new_id("DOC")
            sha = hashlib.sha256(data).hexdigest()
            source_key_value = source_key(filename)
            source_version, supersedes = next_source_version(conn, scope, source_key_value)
            from pathlib import PurePath
            from core.storage.worldirs import write_work_bytes_atomic

            suffix = PurePath(filename).suffix.lower()
            work_name = f"deviation-import-{source_doc_id}{suffix}"
            write_work_bytes_atomic(paths, scope.lot_id, work_name, data)
            staged.append((paths, work_name))
            conn.execute(
                """INSERT INTO sources(project_id,lot_id,source_doc_id,source_key,version,version_label,
                       source_kind,relative_path,origin_label,sha256,ingest_state,ext_json,
                       supersedes_source_doc_id,operator,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    scope.project_id,
                    scope.lot_id,
                    source_doc_id,
                    source_key_value,
                    source_version,
                    f"V{source_version}",
                    "reference",
                    f"02_work/{work_name}",
                    filename,
                    sha,
                    "indexed",
                    json_dump({"sheet_name": sheet_name}),
                    supersedes,
                    actor.operator,
                    iso(),
                ),
            )
            import_id = new_id("IMP")
            baseline = int(self.repo.state(conn, scope)["baseline_revision"])
            conn.execute(
                """INSERT INTO deviation_imports(project_id,lot_id,import_id,revision,base_deviation_revision,
                       source_doc_id,status,operator,created_at,source_version,source_sha256,baseline_revision,domain)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    scope.project_id,
                    scope.lot_id,
                    import_id,
                    1,
                    expected_deviation_revision,
                    source_doc_id,
                    "ready",
                    actor.operator,
                    iso(),
                    source_version,
                    sha,
                    baseline,
                    domain,
                ),
            )
            for item in diffs:
                source_row = next(
                    row for row in parsed_rows if int(row["vendor_row_index"]) == int(item.vendor_row_index)
                )
                status = _match_status(item.match_status)
                matched_id = item.matched_requirement_id or ""
                matched = req_to_row.get(matched_id) or row_to_candidate.get(matched_id)
                if status == "unmatched" and matched_id and matched is not None:
                    # Some gateways label a lexical match as unmatched while
                    # still returning the verified requirement ID. Normalize
                    # the pair instead of discarding a valid candidate.
                    status = "partial"
                if status == "unmatched":
                    matched = None
                if matched is None and not matched_id and status == "unmatched" and candidates:
                    source_text = source_row["text"]
                    best = max(
                        candidates,
                        key=lambda row: len(set(source_text) & set(row["requirement_text"] + row["concise_item_name"])),
                    )
                    overlap = len(set(source_text) & set(best["requirement_text"] + best["concise_item_name"]))
                    if overlap >= 4:
                        matched = best
                        status = "partial"
                if matched is None and matched_id:
                    raise InvalidInputError("模型返回了不属于当前偏离表的条款 ID", field="matched_requirement_id")
                cells = source_row["cells"]
                requirement_col = source_row.get("requirement_col")
                response_col = source_row.get("response_col")
                model_col = getattr(item, "response_col", None)
                response = (
                    cells[model_col - 1]
                    if type(model_col) is int and 1 <= model_col <= len(cells) and model_col == response_col
                    else None
                )
                source_quote = (
                    cells[requirement_col - 1]
                    if type(requirement_col) is int and 1 <= requirement_col <= len(cells)
                    else ""
                )
                raw_risk_summary = getattr(item, "risk_summary", None)
                raw_shrinkage = getattr(item, "shrinkage_details", None)
                shrinkage_list = list(raw_shrinkage) if isinstance(raw_shrinkage, list) else []
                risk_summary_str = raw_risk_summary if isinstance(raw_risk_summary, str) else ""
                if matched is not None:
                    compare_text = response if response is not None else source_row["text"]
                    status = _risk_status(
                        compare_text, matched["requirement_text"], status, shrinkage_list, risk_summary_str
                    )
                exact_candidates = [
                    candidate
                    for candidate in candidates
                    if source_quote and _norm(source_quote) == _norm(candidate["requirement_text"])
                ]
                explicit_safe = (
                    isinstance(raw_risk_summary, str)
                    and raw_risk_summary.strip().rstrip("。 .") == "无风险"
                    and isinstance(raw_shrinkage, list)
                    and len(raw_shrinkage) == 0
                )
                proven_exact = (
                    item.match_status == "exact_match"
                    and matched is not None
                    and len(exact_candidates) == 1
                    and exact_candidates[0]["row_id"] == matched["row_id"]
                    and response is not None
                    and bool(response.strip())
                    and explicit_safe
                )
                if status == "exact_match" and not proven_exact:
                    status = "partial"
                risk_summary = raw_risk_summary
                if status in {"shrinkage", "negative_deviation"} and (
                    not risk_summary_str.strip() or risk_summary_str.strip().rstrip("。 .") == "无风险"
                ):
                    risk_summary = "；".join(shrinkage_list) or "检测到参数或服务缩水，需人工核对"
                locator = dict(source_row["locator"])
                locator["source_ref"] = {"source_doc_id": source_doc_id, "version": source_version, "sha256": sha}
                proposal = {
                    "text": response or "",
                    "row_id": matched["row_id"] if matched else None,
                    "vendor_row_index": item.vendor_row_index,
                    "vendor_row_locator": locator,
                    "matched_requirement_id": matched["req_id"] if matched else None,
                    "match_status": status,
                    "risk_summary": risk_summary,
                    "shrinkage_details": list(raw_shrinkage) if isinstance(raw_shrinkage, list) else None,
                    "suggested_response": response,
                    "requirement_col": requirement_col,
                    "response_col": response_col,
                    "model_response_col": model_col if type(model_col) is int else None,
                    "cells": source_row["cells"],
                }
                conn.execute(
                    """INSERT INTO deviation_import_diffs(project_id,lot_id,import_id,diff_id,row_id,
                           base_row_revision,match_state,proposal_json,risks_json)
                       VALUES(?,?,?,?,?,?,?,?,?)""",
                    (
                        scope.project_id,
                        scope.lot_id,
                        import_id,
                        f"DIFF-{item.vendor_row_index:03d}",
                        matched["row_id"] if matched else None,
                        matched["revision"] if matched else None,
                        "unique"
                        if matched and len([c for c in candidates if c["req_id"] == matched["req_id"]]) == 1
                        else ("ambiguous" if matched else "unmatched"),
                        json_dump(proposal),
                        json_dump(
                            [{"code": "DEVIATION_RISK", "summary": risk_summary}]
                            if risk_summary and "无风险" not in risk_summary and status not in {"exact_match"}
                            else []
                        ),
                    ),
                )
            receipt = self.repo.create_task(
                conn,
                scope,
                actor,
                kind="deviation_compare",
                zone_id="deviation:import",
                operation_key=operation_key,
                subject=("import", import_id),
                result={
                    "import_id": import_id,
                    "revision": 1,
                    "source_ref": {"source_doc_id": source_doc_id, "version": source_version, "sha256": sha},
                    "invocation_log_ids": [item for item in log_ids if item],
                    "failed_batches": failed_batches,
                },
            )
            self.repo.remember(
                conn, scope, actor, "deviation.import", operation_key, request, receipt, receipt["task_id"]
            )
            return receipt

    @staticmethod
    def _row_marker(row: dict[str, Any]) -> str:
        marker = str(row.get("original_marker") or row.get("marker") or "").strip()
        if marker in {"★", "▲", "#", "＃"}:
            return "#" if marker == "＃" else marker
        level = str(row.get("importance_level") or row.get("level") or "")
        if level == "star_disqualify":
            return "★"
        if level == "triangle_key":
            return "▲"
        return ""

    @staticmethod
    def _rich_text_for_answer(answer: str, spans: list[dict[str, Any]] | None, quote: str = "") -> Any:
        from openpyxl.cell.rich_text import CellRichText, TextBlock
        from openpyxl.cell.text import InlineFont

        clean_answer = _strip_response_style(_sanitize_pipe_artifacts(answer))
        spans = list(spans or [])
        if not spans or "".join(str(item.get("text") or "") for item in spans) != clean_answer:
            spans = _build_rich_spans(clean_answer, quote=quote)
        if len(spans) == 1 and spans[0].get("color") != "red":
            return clean_answer
        blocks = []
        for span in spans:
            color = "FFFF0000" if str(span.get("color") or "").lower() == "red" else "FF000000"
            blocks.append(
                TextBlock(InlineFont(rFont="微软雅黑", sz=10, color=cast(Any, color)), str(span.get("text") or ""))
            )
        return CellRichText(*blocks)

    def import_edited_xlsx(self, scope: Scope, actor: ActorContext, *, filename: str,
                           data: bytes, confirmation_id: str | None = None) -> dict[str, Any]:
        """Import a human-edited deviation xlsx and lock only changed rows."""
        import hashlib
        import io
        from difflib import SequenceMatcher
        from openpyxl import load_workbook

        from .sheet_structure import _HEADER_ALIASES, header_role_for, normalize_header_text

        sheet_rows: list[tuple[str, list[list[str]], list[list[list[tuple[str, bool]]]]]] = []
        workbook = None
        try:
            workbook = load_workbook(io.BytesIO(data), data_only=True, read_only=False, rich_text=True)
            for ws in workbook.worksheets:
                rows: list[list[str]] = []
                rich_rows: list[list[list[tuple[str, bool]]]] = []
                for raw_row in ws.iter_rows(values_only=False):
                    texts_row: list[str] = []
                    parts_row: list[list[tuple[str, bool]]] = []
                    for cell in raw_row:
                        txt, parts = _cell_parts_and_text(cell)
                        texts_row.append(txt)
                        parts_row.append(parts)
                    rows.append(texts_row)
                    rich_rows.append(parts_row)
                sheet_rows.append((str(ws.title or ""), rows, rich_rows))
        except Exception as exc:
            raise InvalidInputError(
                "偏离表文件无法读取，本次没有导入任何修改；请确认文件未损坏并用 Excel/WPS 另存为 .xlsx 后重新上传。",
                field="file",
                details={"user_message": "偏离表文件打不开，本次没有导入修改；请重新另存为标准 Excel（.xlsx）文件后再上传。"},
            ) from exc
        finally:
            if workbook is not None:
                try:
                    workbook.close()
                except Exception:
                    pass

        def norm(value: Any) -> str:
            text = re.sub(r"\b(?:REQ|ROW|EVD|GAP|MOD|BLK|DEV|DOC)-[A-Za-z0-9]+\b", "", str(value or ""))
            text = re.sub(r"\[\s*(?:normal|star_disqualify|triangle_key|scoring)\s*\]", "", text, flags=re.I)
            return re.sub(r"[\s★▲#＃]+", "", text.replace("|", "；").replace("｜", "；")).casefold()

        def quote_hash(value: Any) -> str:
            return hashlib.sha1(norm(value).encode()).hexdigest()[:16]

        def build_layout(rows: list[list[str]]) -> dict[str, Any] | None:
            """Resolve columns through the shared sheet_structure alias table first, then safe fallbacks."""
            header_index, headers = 0, []
            found = False
            for idx, row in enumerate(rows[:8]):
                cells = [str(cell or "").strip() for cell in row]
                row_roles = {header_role_for(c) for c in cells if c}
                if ("tender_spec" in row_roles and "bid_spec" in row_roles) or (
                    sum(1 for cell in cells if cell) >= 2
                    and any(token in "".join(cells) for token in ("序号", "招标", "投标", "偏离", "应答", "采购", "响应"))
                ):
                    header_index, headers, found = idx, cells, True
                    break
            if not found:
                return None

            role_hits: dict[str, list[int]] = {}
            for cidx, name in enumerate(headers):
                role = _HEADER_ALIASES.get(normalize_header_text(name))
                if role:
                    role_hits.setdefault(role, []).append(cidx)

            def alias_col(role: str) -> int | None:
                cols = role_hits.get(role) or []
                return cols[0] if len(cols) == 1 else None

            verdict_col = alias_col("deviation_verdict")
            if verdict_col is None:
                verdict_col = col_fallback(headers, "偏离结论", "偏离情况", "是否偏离")
            note_col = alias_col("deviation_note")
            tender_col = alias_col("tender_spec")
            avoid = {i for i in (verdict_col, note_col) if i is not None}
            if tender_col is None:
                tender_col = col_fallback(headers, "招标规格", "招标要求", "招标技术", "技术要求", "需求原文", "采购需求", "采购要求", avoid=avoid)
            bid_col = alias_col("bid_spec")
            if tender_col is not None:
                avoid.add(tender_col)
            if bid_col is None:
                bid_col = col_fallback(headers, "投标规格", "我方应答", "投标响应", "响应规格", "响应情况", "响应内容", "应答", exclude=("偏离",), avoid=avoid)
            if note_col is None:
                note_col = col_fallback(headers, "偏离说明", "偏离原因", "备注信息", "备注", exclude=("招标", "投标", "采购"), avoid=avoid)
            seq_col = alias_col("seq")
            if seq_col is None:
                seq_col = col_fallback(headers, "序号", "项次")
            clause_col = alias_col("clause_label")
            if clause_col is None:
                clause_col = col_fallback(headers, "条款", "条目", "章节", "位置", avoid=avoid)
            req_col = next(
                (i for i, name in enumerate(headers) if normalize_header_text(name) in {"req", "reqid", "需求编号", "需求id"}),
                None,
            )
            if tender_col is None or bid_col is None:
                return None
            chosen = [tender_col, bid_col, note_col]
            nonstandard = [
                headers[i] for i in chosen
                if i is not None and normalize_header_text(headers[i]) not in _STD_IMPORT_HEADERS
            ]
            return {
                "header_index": header_index, "headers": headers, "seq_col": seq_col, "clause_col": clause_col,
                "tender_col": tender_col, "bid_col": bid_col, "verdict_col": verdict_col, "note_col": note_col,
                "req_col": req_col, "nonstandard_headers": nonstandard,
            }

        sheets: list[tuple[str, list[list[str]], dict[str, Any], list[list[list[tuple[str, bool]]]]]] = []
        for title, rows, rich_rows in sheet_rows:
            layout = build_layout(rows)
            if layout is not None:
                sheets.append((title, rows, layout, rich_rows))
        if not sheets:
            raise InvalidInputError(
                "偏离表缺少可识别的招标要求与投标应答表头，本次未导入；请核对表头名称或改用系统导出的偏离表后重新上传。",
                field="file",
                details={"user_message": "找不到招标要求和投标应答两列，表格没有导入；请检查表头写法，或直接上传系统导出的偏离表。"},
            )

        verdict_map = {"无偏离": "none", "正偏离": "positive", "负偏离": "negative",
                       "待复核": "pending_evidence", "待确认": "pending_evidence",
                       "none": "none", "positive": "positive", "negative": "negative",
                       "pending_evidence": "pending_evidence"}
        result: dict[str, Any] = {
            "matched_rows": 0, "changed_and_locked_rows": 0,
            "unchanged_rows": 0, "unmatched_rows": 0,
            "locked_row_ids": [], "updated_row_ids": [], "changed_fields": [],
            "scanned_sheets": [title for title, _rows, _layout, _rich in sheets],
            "warnings": [], "errors": [],
        }
        for title, _rows, layout, _rich in sheets:
            nonstd = layout.get("nonstandard_headers") or []
            custom_title = not any(tok in title for tok in ("技术偏离", "商务偏离")) and title not in {"偏离表", "偏离表（工作稿）"}
            if nonstd or custom_title:
                detail = f"表头「{'、'.join(nonstd[:4])}」" if nonstd else f"自定义表名「{title}」"
                result["warnings"].append({
                    "code": "DEVIATION_HEADER_ALIAS_MAPPED",
                    "severity": "warning",
                    "sheet": title,
                    "user_message": f"已按表头别名自动映射，请核对列对应关系：工作表「{title}」的{detail}已自动对应到系统列；本次继续导入，若发现串列请改用标准表头后重新上传。",
                })
        with self.repo.transaction(scope, actor) as (_paths, conn, _repo):
            from core.services.workbench.deviation.confirmation import require_deviation_write_confirmation
            active_rows = conn.execute(
                "SELECT c.row_id,c.display_order,c.readiness,c.domain AS current_domain,"
                "c.verdict AS current_verdict,"
                "d.req_id,d.requirement_revision,d.response_text,d.body_json,d.verdict,"
                "d.evidence_ids_json,d.vendor_anchors_json,d.rich_spans_json,r.clause_label,r.source_quote "
                "FROM deviation_current c JOIN deviation_rows_v11 d ON d.project_id=c.project_id "
                "AND d.lot_id=c.lot_id AND d.row_id=c.row_id AND d.revision=c.current_revision "
                "LEFT JOIN v11_requirements r ON r.project_id=c.project_id AND r.lot_id=c.lot_id "
                "AND r.req_id=d.req_id AND r.is_current=1 "
                "WHERE c.project_id=? AND c.lot_id=? AND c.is_deleted=0 "
                "ORDER BY c.display_order,c.row_id",
                (scope.project_id, scope.lot_id)).fetchall()
            by_req: dict[str, list[Any]] = {}
            by_clause: dict[tuple[str, str], list[Any]] = {}
            by_quote: dict[str, list[Any]] = {}
            for row in active_rows:
                bj0 = json_load(row["body_json"], {}) or {}
                hashes = {quote_hash(row["source_quote"]), quote_hash(bj0.get("requirement_text"))}
                for h in hashes:
                    by_quote.setdefault(h, []).append(row)
                if row["req_id"]:
                    by_req.setdefault(str(row["req_id"]), []).append(row)
                if row["clause_label"]:
                    for h in hashes:
                        by_clause.setdefault((norm(row["clause_label"]), h), []).append(row)
            used: set[str] = set()
            staged: list[tuple[Any, str, dict[str, Any], str, str, str, list[str]]] = []

            def pick(cands: list[Any]) -> Any:
                return next((c for c in cands if str(c["row_id"]) not in used), None)

            def domain_hint(title: str) -> str | None:
                title_norm = normalize_header_text(title)
                has_tech = "技术" in title_norm
                has_biz = "商务" in title_norm or "资格" in title_norm
                if has_tech and not has_biz:
                    return "technical"
                if has_biz and not has_tech:
                    return "commercial"
                return None

            for title, rows, layout, rich_rows in sheets:
                header_index = int(layout["header_index"])
                seq_col = layout["seq_col"]
                clause_col = layout["clause_col"]
                tender_col = layout["tender_col"]
                bid_col = layout["bid_col"]
                verdict_col = layout["verdict_col"]
                note_col = layout["note_col"]
                req_col = layout["req_col"]
                hint = domain_hint(title)
                for row_offset in range(header_index + 1, len(rows)):
                    excel_row_no = row_offset + 1
                    row = rows[row_offset]
                    rich_row = rich_rows[row_offset] if row_offset < len(rich_rows) else []
                    seq_conflict_msg = ""
                    if not any(str(cell or "").strip() for cell in row):
                        continue

                    def cell_at(index: int | None, current: Any = row) -> str:
                        if index is None or index >= len(current) or current[index] is None:
                            return ""
                        return str(current[index]).strip()

                    req_text, clause_text = cell_at(req_col), cell_at(clause_col)
                    tender_text, bid_text = cell_at(tender_col), cell_at(bid_col)
                    if not any((req_text, clause_text, tender_text, bid_text)):
                        continue
                    matched = pick(by_req.get(req_text, [])) if req_text else None
                    if matched is not None and req_text:
                        mc_body = json_load(matched["body_json"], {}) or {}
                        mc_quote = str(matched["source_quote"] or mc_body.get("requirement_text") or "")
                        mc_dom = str(matched["current_domain"] or mc_body.get("domain") or "")
                        dom_bad = bool(hint and mc_dom and mc_dom != hint)
                        txt_bad = bool(tender_text and mc_quote and _quote_conflict(tender_text, mc_quote))
                        if dom_bad or txt_bad:
                            dom_zh = {"technical": "技术", "commercial": "商务"}.get(mc_dom, mc_dom or "未标注")
                            um = (
                                f"第 {excel_row_no} 行填写了需求编号 {req_text}，但该行招标原文“{tender_text[:24]}”或所属表领域"
                                f"与该编号对应的台账条款（原文“{mc_quote[:24]}”，领域：{dom_zh}）不一致，已拦截防止错行覆盖；"
                                "本次没有修改也没有锁定该编号对应的条款，请核对需求编号与招标原文是否对应后再导入。"
                            )
                            result["errors"].append({
                                "code": "DEVIATION_REQ_ID_CONFLICT",
                                "severity": "error",
                                "excel_row": excel_row_no,
                                "req_id": req_text,
                                "target_row_id": str(matched["row_id"]),
                                "conflict_kind": "domain_and_quote_mismatch" if (dom_bad and txt_bad) else ("domain_mismatch" if dom_bad else "quote_mismatch"),
                                "user_message": um,
                                "message": um,
                            })
                            result["unmatched_rows"] += 1
                            continue
                    qh = quote_hash(tender_text) if tender_text else ""
                    if matched is None and (tender_text or clause_text):
                        cl = norm(clause_text)
                        matched = (pick(by_clause.get((cl, qh), [])) if (cl and qh) else None) or (pick(by_quote.get(qh, [])) if qh else None)
                    if matched is None and clause_text and tender_text:
                        best = None
                        for cand in active_rows:
                            if str(cand["row_id"]) in used or norm(cand["clause_label"]) != norm(clause_text):
                                continue
                            if hint and str(cand["current_domain"] or "") != hint:
                                continue
                            ratio = SequenceMatcher(None, norm(cand["source_quote"])[:300], norm(tender_text)[:300]).ratio()
                            if ratio >= 0.92 and (best is None or ratio > best[0]):
                                best = (ratio, cand)
                        matched = best[1] if best is not None else None
                    if matched is None and seq_col is not None:
                        raw_seq = cell_at(seq_col)
                        if raw_seq.isdigit():
                            idx = int(raw_seq) - 1
                            seq_pool = [c for c in active_rows if not hint or str(c["current_domain"] or "") == hint]
                            if 0 <= idx < len(seq_pool) and str(seq_pool[idx]["row_id"]) not in used:
                                cand = seq_pool[idx]
                                cand_body = json_load(cand["body_json"], {}) or {}
                                cand_quote = str(cand["source_quote"] or cand_body.get("requirement_text") or "")
                                if tender_text and cand_quote and _quote_conflict(tender_text, cand_quote):
                                    seq_conflict_msg = (
                                        f"第 {excel_row_no} 行只与系统内序号 {raw_seq} 相同，但招标原文与原条款内容完全对不上，"
                                        "已拒绝匹配这一行且没有改动或锁定原条款；请核对序号与完整招标原文后再导入。"
                                    )
                                else:
                                    matched = cand
                    if matched is None:
                        if seq_conflict_msg:
                            result["errors"].append({
                                "code": "DEVIATION_ROW_TEXT_CONFLICT",
                                "severity": "error",
                                "excel_row": excel_row_no,
                                "user_message": seq_conflict_msg,
                                "message": seq_conflict_msg,
                            })
                        result["unmatched_rows"] += 1
                        continue
                    result["matched_rows"] += 1
                    row_id = str(matched["row_id"])
                    used.add(row_id)
                    current_response = str(matched["response_text"] or "")
                    body_json = json_load(matched["body_json"], {}) or {}
                    current_note = str(body_json.get("deviation_note") or "")
                    current_flag = str(body_json.get("deviation_flag") or "")
                    current_verdict_zh = {"none": "无偏离", "positive": "正偏离", "negative": "负偏离", "pending_evidence": "待复核"}.get(current_flag, current_flag)
                    verdict_text, note_text = cell_at(verdict_col), cell_at(note_col)
                    new_flag = verdict_map.get(verdict_text, current_flag or "none") if verdict_text else (current_flag or "none")
                    new_note = note_text if note_text != current_verdict_zh else current_note
                    mw = re.match(r"^(无偏离|正偏离|负偏离|待复核)（(.*)）$", note_text, re.S)
                    if mw and mw.group(1) == current_verdict_zh:
                        new_note = mw.group(2)
                    changed_fields: list[str] = []
                    if bid_text != current_response:
                        changed_fields.append("response_text")
                    if verdict_text and new_flag != current_flag:
                        changed_fields.append("deviation_verdict")
                    if new_note != current_note:
                        changed_fields.append("deviation_note")
                    if not changed_fields:
                        result["unchanged_rows"] += 1
                        continue
                    new_response = bid_text if "response_text" in changed_fields else current_response
                    response_changed_flag = "response_text" in changed_fields
                    if new_flag not in _FLAG_VERDICT:
                        new_flag = current_flag if current_flag in _FLAG_VERDICT else "none"
                    bid_col_idx = int(bid_col) if bid_col is not None else 0
                    import_spans = (
                        _align_import_spans(rich_row[bid_col_idx] if bid_col_idx < len(rich_row) else [], new_response)
                        if response_changed_flag else []
                    )
                    staged.append((matched, row_id, body_json, new_response, new_note, new_flag, changed_fields, import_spans))
            changed_req_ids = list(dict.fromkeys(str(item[0]["req_id"]) for item in staged if item[0]["req_id"]))
            require_deviation_write_confirmation(
                self.repo, scope, actor, conn=conn, confirmation_id=confirmation_id,
                req_ids=changed_req_ids or None, check_all=False)

            def active_evidence_rows(ids: list[str]) -> list[tuple[str, dict[str, Any], str]]:
                if not ids:
                    return []
                placeholders = ",".join("?" for _ in ids)
                rows = conn.execute(
                    f"SELECT evidence_id, source_quote, locator_json FROM evidences WHERE project_id=? AND lot_id=? "
                    f"AND evidence_id IN ({placeholders})",
                    (scope.project_id, scope.lot_id, *ids),
                ).fetchall()
                by_id: dict[str, tuple[str, dict[str, Any], str]] = {}
                for er in rows:
                    loc = json_load(er["locator_json"], {}) or {}
                    if loc.get("active", True):
                        by_id[str(er["evidence_id"])] = (str(er["evidence_id"]), loc, str(er["source_quote"] or ""))
                return [by_id[str(eid)] for eid in ids if str(eid) in by_id]

            def spans_for(text: str, existing: Any, color: str) -> list[dict[str, Any]]:
                if not text:
                    return []
                existing_list = existing if isinstance(existing, list) else []
                concat = "".join(str(s.get("text") or "") for s in existing_list if isinstance(s, dict))
                if color == "red":
                    if existing_list and concat == text and any(
                            isinstance(s, dict) and str(s.get("color") or "") == "red" for s in existing_list):
                        return existing_list
                    return [{"text": text, "color": "red", "source": "human_edit_unverified", "asset_id": None, "vendor_id": None}]
                if existing_list and concat == text and all(
                        isinstance(s, dict) and str(s.get("color") or "") != "red" for s in existing_list):
                    return existing_list
                return [{"text": text, "color": "black", "source": "human_edit", "asset_id": None, "vendor_id": None}]

            readiness_results: list[dict[str, Any]] = []
            for matched, row_id, body_json, new_response, new_note, new_flag, changed_fields, import_spans in staged:
                evidence_ids = json_load(matched["evidence_ids_json"], []) or []
                ev_rows = active_evidence_rows(evidence_ids)
                active_ev = [item[0] for item in ev_rows]
                had_evidence_refs = bool(evidence_ids)
                evidence_revoked = had_evidence_refs and not active_ev
                evidence_sufficient = bool(active_ev)
                current_readiness = str(
                    matched["readiness"] or body_json.get("readiness_color")
                    or ("black_ready" if evidence_ids else "red_pending")
                )
                current_red_reason = body_json.get("red_reason")
                raw_spans = body_json.get("rich_spans")
                if not isinstance(raw_spans, list) or not raw_spans:
                    raw_spans = json_load(matched["rich_spans_json"], []) or []
                note_only = set(changed_fields) <= {"deviation_note"}
                response_changed = "response_text" in changed_fields
                response_cleared = response_changed and not new_response.strip()
                ev_texts = [
                    str(item[1].get(k) or "") for item in ev_rows for k in ("actual", "value") if item[1].get(k) is not None
                ] + [item[2] for item in ev_rows]
                ev_models = [str(item[1].get("model") or "") for item in ev_rows if str(item[1].get("model") or "").strip()]
                red_texts = [str(s.get("text") or "") for s in import_spans if s.get("color") == "red"]
                pending_red = bool(red_texts) and any(_IMPORT_PENDING_MARK_RE.search(t) for t in red_texts)
                pending_text = response_changed and bool(_IMPORT_PENDING_MARK_RE.search(new_response))
                num_conflict = response_changed and bool(active_ev) and _response_evidence_conflict(new_response, ev_texts, ev_models)
                why_red = (
                    "修改后的数值、单位或型号与现有原厂证据不一致（已按同量纲换算核对）" if num_conflict
                    else "修改后的内容仍标有待补说明" if (pending_red or pending_text)
                    else ""
                )
                force_red_msg = (
                    f"{why_red}，已保留你的修改并维持红字待核，不会转为无偏离黑字；"
                    "请核对参数数值、单位与型号是否和原厂证明一致，或补充对应原厂证明后再解除待核。"
                    if (pending_red or pending_text or num_conflict) else ""
                )
                if response_cleared:
                    readiness = "red_pending"
                    red_reason = "应答已清空，待补充有效应答"
                    if new_flag in {"none", "positive"}:
                        new_flag = "pending_evidence"
                    spans = []
                elif evidence_revoked:
                    readiness = "red_pending"
                    red_reason = current_red_reason or "证据已撤销或失效，待重新核验"
                    if new_flag in {"none", "positive"}:
                        new_flag = "pending_evidence"
                    spans = spans_for(new_response, None if response_changed else raw_spans, "red")
                elif force_red_msg:
                    readiness = "red_pending"
                    red_reason = force_red_msg
                    if new_flag in {"none", "positive"}:
                        new_flag = "pending_evidence"
                    spans = import_spans if (pending_red and any(s.get("color") == "red" for s in import_spans)) else spans_for(new_response, None, "red")
                elif evidence_sufficient:
                    if current_readiness != "black_ready" and (note_only or not response_changed):
                        readiness = current_readiness if current_readiness in {"red_pending", "needs_vendor_confirm"} else "red_pending"
                        red_reason = current_red_reason or "待人工复核"
                        if new_flag in {"none", "positive"}:
                            new_flag = "pending_evidence"
                        spans = spans_for(new_response, None if response_changed else raw_spans, "red")
                    else:
                        readiness = "black_ready"
                        red_reason = None
                        spans = spans_for(new_response, None if response_changed else raw_spans, "black")
                elif current_readiness == "black_ready" and not had_evidence_refs:
                    readiness = "black_ready"
                    red_reason = None
                    spans = spans_for(new_response, None if response_changed else raw_spans, "black")
                else:
                    readiness = current_readiness if current_readiness in {"red_pending", "needs_vendor_confirm"} else "red_pending"
                    red_reason = current_red_reason or "缺可复核证据，待补证"
                    if new_flag in {"none", "positive"}:
                        new_flag = "pending_evidence"
                    spans = spans_for(new_response, None if response_changed else raw_spans, "red")
                if readiness != "black_ready" and import_spans and any(s.get("color") == "red" for s in import_spans):
                    spans = import_spans
                if force_red_msg:
                    result["warnings"].append({
                        "code": "DEVIATION_EDIT_EVIDENCE_PENDING_REVIEW",
                        "severity": "warning",
                        "row_id": row_id,
                        "user_message": force_red_msg,
                    })
                if new_flag not in _FLAG_VERDICT:
                    new_flag = "pending_evidence" if readiness != "black_ready" else "none"
                verdict = _FLAG_VERDICT.get(new_flag, "needs_review")
                evidence_to_write = active_ev if had_evidence_refs else evidence_ids
                anchors = json_load(matched["vendor_anchors_json"], []) or []
                if had_evidence_refs:
                    active_set = set(active_ev)
                    anchors = [a for a in anchors if isinstance(a, dict) and str(a.get("evidence_id") or "") in active_set]
                body_json.update({
                    "deviation_flag": new_flag, "deviation_note": new_note, "verdict": verdict,
                    "readiness_color": readiness, "red_reason": red_reason, "human_locked": True,
                    "rich_spans": spans,
                })
                self._write_row(
                    conn, scope, actor, row_id, str(matched["req_id"] or ""),
                    int(matched["requirement_revision"] or 1), body_json,
                    response_text=new_response, verdict=verdict,
                    evidence_ids=evidence_to_write,
                    vendor_anchors=anchors,
                    needs_sync=False, normalize_response=False,
                )
                conn.execute(
                    "UPDATE deviation_current SET human_locked=1,human_locked_at=?,human_locked_by=? "
                    "WHERE project_id=? AND lot_id=? AND row_id=?",
                    (iso(), actor.operator, scope.project_id, scope.lot_id, row_id))
                self._audit(conn, scope, actor, row_id, "row.import_edited", {
                    "file": filename, "changed_fields": changed_fields, "human_locked": True,
                    "readiness_color": readiness,
                })
                result["changed_and_locked_rows"] += 1
                result["locked_row_ids"].append(row_id)
                result["updated_row_ids"].append(row_id)
                result["changed_fields"].append({"row_id": row_id, "fields": changed_fields})
                readiness_results.append({
                    "row_id": row_id, "readiness_color": readiness, "red_reason": red_reason,
                    "evidence_revoked": evidence_revoked,
                    **({"user_message": force_red_msg} if force_red_msg else {}),
                })
            result["readiness_by_row"] = readiness_results
        return result

    def import_edited_deviation(self, scope: Scope, actor: ActorContext, **kwargs: Any) -> dict[str, Any]:
        return self.import_edited_xlsx(scope, actor, **kwargs)

    def import_deviation_edited(self, scope: Scope, actor: ActorContext, **kwargs: Any) -> dict[str, Any]:
        return self.import_edited_xlsx(scope, actor, **kwargs)
