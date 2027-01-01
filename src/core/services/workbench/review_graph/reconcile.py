# fmt: off
"""复审对账内核：表头判定与排厂、按设备键跨文件对账、六态处置来源核验（S5.12 E2/E3）。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from core.errors import InvalidInputError

FIELDS: tuple[str, ...] = ("model", "quantity", "warranty", "bidder")
SIX_STATES: tuple[str, ...] = ("fixed", "pending", "handed_to_commercial", "accepted_risk", "new", "unreviewed_scope")
FIELD_HEADERS: dict[str, tuple[str, ...]] = {"model": ("型号", "产品型号", "规格型号", "投标型号", "设备型号"), "quantity": ("数量", "采购数量", "投标数量"), "warranty": ("质保", "质保期", "质保年限", "保修期", "服务年限"), "bidder": ("投标人", "投标主体", "投标人名称", "供应商名称")}
FIELD_LABELS = {"model": "型号", "quantity": "数量", "warranty": "质保/服务年限(年)", "bidder": "投标主体"}
DEVICE_HEADERS = ("设备", "设备名称", "设备名", "名称", "产品", "产品名称", "货物名称", "标的名称", "品目")
SEQ_HEADERS = ("序号", "编号", "行号", "序列", "No", "No.")
_HEADER_TOKENS = {t for names in FIELD_HEADERS.values() for t in names} | {"设备", "设备名称", "设备名", "名称", "产品", "产品名称", "货物名称", "标的名称", "品目", "序号", "编号", "行号", "品牌", "规格", "备注", "说明", "条款号", "技术参数", "技术指标", "参数", "要求", "响应", "偏离", "偏离说明", "单价", "总价", "金额", "日期", "合同号", "标的", "是否签章", "单位", "产地", "交货期", "供应商", "投标人", "投标主体"}
_MODEL_RE = re.compile(r"(?:投标型号|产品型号|规格型号|设备型号|型号)\s*(?:为|是|[：:])\s*([A-Za-z0-9][A-Za-z0-9._\-/]{1,40})")
_QTY_RE = re.compile(r"(?:采购数量|投标数量|数量)\s*(?:(?:为|是|[：:])\s*)?(\d+(?:\.\d+)?)\s*(台|套|个|件|路|批)?")
_WAR_RE = re.compile(r"(?:质保期|质保年限|质保|保修期|保修|服务年限|免费质保期)[^\d\n]{0,8}(\d+(?:\.\d+)?)\s*(年|个月|月)")
_BIDDER_RE = re.compile(r"(?:投标人名称|投标人|投标单位|投标主体|供应商名称)\s*(?:为|是|[：:])\s*([^\n，。；;|]{2,60})")
_DEVICE_TEXT_RE = re.compile(r"(?:设备名称|设备|产品名称|产品)\s*(?:为|是|[：:])\s*([^\n，。；;|]{1,40})")
_DATA_CELL_RE = re.compile(r"\d|[：:]|(?:年|月|台|套|个|件|路|批|元|万元|Gbps|Mbps|Tbps|GHz|MHz|GB|TB|MB|kW|W)\s*$", re.I)
_STATE_KEYS = ("disposition", "status", "state", "human_disposition", "decision", "resolution", "action")
_DISPOSITION_TABLE = {"fixed": "fixed", "已修": "fixed", "已修复": "fixed", "resolved": "fixed", "pending": "pending", "待补": "pending", "待补充": "pending", "open": "pending", "handed_to_commercial": "handed_to_commercial", "转商务": "handed_to_commercial", "转交商务": "handed_to_commercial", "accepted_risk": "accepted_risk", "决定保留": "accepted_risk", "接受风险": "accepted_risk", "accept_risk": "accepted_risk", "accepted": "accepted_risk", "保留": "accepted_risk", "new": "new", "新增": "new", "unreviewed_scope": "unreviewed_scope", "未审范围": "unreviewed_scope"}
_EVIDENCE_KEYS = ("quote", "evidence", "source_quote", "excerpt")
_SOURCE_KEYS = ("source", "sources", "values_by_source", "location", "source_file", "source_doc", "doc", "file", "origin", "chapter")
_SOURCE_VALUE_KEYS = ("source", "sources", "values_by_source", "location", "source_file", "source_doc", "doc", "file", "origin")
_EXCLUSIVE_GROUPS = (_EVIDENCE_KEYS, _SOURCE_VALUE_KEYS)

def _compact(text: Any) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(text or ""))).casefold()

def _clean_val(text: Any) -> str:
    return str(text or "").strip().strip("。；;，,、 ").strip()

def _first_key(item: Mapping[str, Any], keys: Sequence[str]) -> Any:
    return next((item[k] for k in keys if k in item and item[k] is not None), None)

def _chap_ok(chapter: str, includes: Sequence[str]) -> bool:
    """Boundary-safe chapter match shared with review_ops/agent: 3.2 matches 3.2 HIS, never 3.20 PACS."""
    c_ch = _compact(chapter)
    if not includes:
        return True
    if not c_ch:
        return False
    for raw in includes:
        c_hint = _compact(raw)
        if not c_hint:
            continue
        if c_ch == c_hint:
            return True
        m_ch = re.match(r"^(\d+(?:\.\d+)*)", c_ch)
        m_hint = re.match(r"^(\d+(?:\.\d+)*)", c_hint)
        if m_ch or m_hint:
            if not (m_ch and m_hint):
                continue
            na, nb = m_ch.group(1), m_hint.group(1)
            if na == nb or na.startswith(nb + ".") or nb.startswith(na + "."):
                return True
            continue
        if c_hint in c_ch or c_ch in c_hint:
            return True
    return False

def _warranty_val(num: str, unit: str) -> str:
    v = float(num) / 12.0 if "月" in unit else float(num)
    return str(int(v)) if v == int(v) else f"{v:.2f}".rstrip("0").rstrip(".")

def _cell_val(field: str, raw: Any) -> str:
    s = _clean_val(raw)
    m = re.search(r"(\d+(?:\.\d+)?)\s*(年|个月|月)" if field == "warranty" else r"\d+(?:\.\d+)?", s) if field in {"warranty", "quantity"} else None
    return (_warranty_val(m.group(1), m.group(2)) if field == "warranty" else str(int(float(m.group(0))))) if m else s

def _merge(dst: dict[str, Any], field: str, val: str) -> None:
    values = dst.setdefault(field, [])
    if val and val not in values:
        values.append(val)

def _field_label(label: Any) -> str:
    s = str(label or "").strip().strip("：:").strip()
    return next((f for f, names in FIELD_HEADERS.items() if s in names), "")

def _column_field(header: Any) -> str:
    exact = _field_label(header)
    if exact:
        return exact
    s = _compact(header)
    return next((f for f, names in FIELD_HEADERS.items() if any(_compact(n) in s for n in names)), "")

def _is_header_token(cell: Any) -> bool:
    s = str(cell or "").strip().strip("：:").strip()
    return bool(s and (_field_label(s) or _compact(s) in _HEADER_TOKENS))

def _is_header_row(row: Sequence[Any]) -> bool:
    cells = [str(c).strip() for c in row if str(c or "").strip()]
    if not cells or not any(_is_header_token(c) for c in cells) or any(_DATA_CELL_RE.search(c) for c in cells):
        return False
    return all(_is_header_token(c) or (len(_compact(c)) <= 8 and "：" not in c and ":" not in c) for c in cells)

def _new_source_fields() -> dict[str, Any]:
    out: dict[str, Any] = {k: [] for k in FIELDS}
    out["_observations"] = []
    out["_unkeyed_rows"] = 0
    return out

def _obs(field: str, value: str, *, device_key: str = "", device_name: str = "", locator: str = "") -> dict[str, str]:
    return {"field": field, "value": value, "device_key": device_key, "device_name": device_name, "locator": locator}

def _extract_text_fields(text: str) -> dict[str, list[str]]:
    dst: dict[str, list[str]] = {k: [] for k in FIELDS}
    rules = (("model", _MODEL_RE, lambda m: m.group(1)), ("quantity", _QTY_RE, lambda m: str(int(float(m.group(1))))), ("warranty", _WAR_RE, lambda m: _warranty_val(m.group(1), m.group(2))), ("bidder", _BIDDER_RE, lambda m: _clean_val(m.group(1))))
    for field, rx, conv in rules:
        for m in rx.finditer(text):
            _merge(dst, field, conv(m))
    return dst

def _text_fields(dst: dict[str, Any], text: str, *, device_key: str = "", device_name: str = "", locator: str = "") -> None:
    for field, vals in _extract_text_fields(text).items():
        for val in vals:
            _merge(dst, field, val)
            if isinstance(dst.get("_observations"), list):
                dst["_observations"].append(_obs(field, val, device_key=device_key, device_name=device_name, locator=locator))

def _table_fields(dst: dict[str, Any], rows: Sequence[Sequence[Any]], *, device_key: str = "", device_name: str = "", locator: str = "") -> None:
    header = list(rows[0]) if rows and _is_header_row(rows[0]) else None
    data = list(rows[1:]) if header is not None else list(rows)
    cols: dict[str, int] = {}
    for ci, cell in enumerate(header or ()):
        field = _column_field(cell)
        if field and field not in cols:
            cols[field] = ci
    for row_no, cells in enumerate(data, 1):
        row = [str(c).strip() if c is not None else "" for c in cells]
        row_loc = f"{locator}第{row_no}行" if locator else ""
        for field, ci in cols.items():
            if ci < len(row) and row[ci] and not _field_label(row[ci]):
                _merge(dst, field, _cell_val(field, row[ci]))
        for ci, cell in enumerate(row):
            field = _field_label(cell)
            if field and ci + 1 < len(row) and not _field_label(row[ci + 1]):
                _merge(dst, field, _cell_val(field, row[ci + 1]))
        _text_fields(dst, " ".join(c for c in row if c), device_key=device_key, device_name=device_name, locator=row_loc)

def _rows_fields(rows: Sequence[Sequence[Any]], ch: str, vendors: Sequence[str], includes: Sequence[str], skipped: list[dict[str, Any]], loc: str) -> dict[str, Any]:
    found = _new_source_fields()
    if not rows or not _chap_ok(ch, includes):
        return found
    cleaned = [[str(c).strip() if c is not None else "" for c in (r if isinstance(r, (list, tuple)) else [r])] for r in rows]
    cleaned = [r for r in cleaned if any(r)]
    if not cleaned:
        return found
    header = cleaned[0] if _is_header_row(cleaned[0]) else None
    data_rows = cleaned[1:] if header is not None else cleaned
    kept: list[list[str]] = []
    for row in data_rows:
        hay = " ".join(row)
        hit = next((v for v in vendors if _compact(v) and _compact(v) in _compact(hay)), "")
        if hit:
            skipped.append({"location": loc, "chapter": ch, "reason": "excluded_vendor", "vendor": hit, "excerpt": hay[:80]})
        else:
            kept.append(row)
    col_map: dict[str, int] = {}
    dev_ci: int | None = None
    seq_ci: int | None = None
    if header is not None:
        for ci, cell in enumerate(header):
            if dev_ci is None and _compact(cell) in {_compact(x) for x in DEVICE_HEADERS}:
                dev_ci = ci
            if seq_ci is None and _compact(cell) in {_compact(x) for x in SEQ_HEADERS}:
                seq_ci = ci
            field = _column_field(cell)
            if field and field not in col_map:
                col_map[field] = ci
    name_counts: dict[str, int] = {}
    for row in kept:
        if dev_ci is not None and dev_ci < len(row) and row[dev_ci]:
            name = _compact(row[dev_ci])
            name_counts[name] = name_counts.get(name, 0) + 1
    seen_names: dict[str, int] = {}
    for row_no, row in enumerate(kept, 1):
        row_loc = f"{loc}第{row_no}行"
        clean_name = row[dev_ci].strip() if dev_ci is not None and dev_ci < len(row) and row[dev_ci] else ""
        norm_name = _compact(clean_name)
        seq = row[seq_ci].strip() if seq_ci is not None and seq_ci < len(row) and row[seq_ci] else ""
        if norm_name and seq:
            device_key, device_name = f"{clean_name}#{seq}", clean_name
        elif norm_name and name_counts.get(norm_name, 0) > 1:
            seen_names[norm_name] = seen_names.get(norm_name, 0) + 1
            device_key, device_name = f"{clean_name}#{seen_names[norm_name]}", clean_name
        elif norm_name:
            device_key, device_name = clean_name, clean_name
        elif seq:
            device_key, device_name = f"#{seq}", ""
        else:
            device_key, device_name = "", ""
        kv_pairs: list[tuple[str, str]] = []
        for ci, cell in enumerate(row):
            field = _field_label(cell)
            if field and ci + 1 < len(row) and not _field_label(row[ci + 1]):
                kv_pairs.append((field, _cell_val(field, row[ci + 1])))
        if not device_key and not kv_pairs:
            found["_unkeyed_rows"] += 1
        if col_map:
            for field, ci in col_map.items():
                if ci < len(row) and row[ci] and not _field_label(row[ci]):
                    val = _cell_val(field, row[ci])
                    if val:
                        _merge(found, field, val)
                        found["_observations"].append(_obs(field, val, device_key=device_key, device_name=device_name, locator=row_loc))
        for field, val in kv_pairs:
            if val:
                _merge(found, field, val)
                found["_observations"].append(_obs(field, val, device_key=device_key, device_name=device_name, locator=row_loc))
        _text_fields(found, " ".join(c for c in row if c), device_key=device_key, device_name=device_name, locator=row_loc)
    return found

def _cat_fields(dst: dict[str, Any], sub: Mapping[str, Any]) -> None:
    for key, vals in sub.items():
        if key == "_observations" and isinstance(vals, list) and isinstance(dst.get("_observations"), list):
            dst["_observations"].extend(vals)
        elif key == "_unkeyed_rows" and isinstance(vals, int):
            dst["_unkeyed_rows"] = int(dst.get("_unkeyed_rows") or 0) + vals
        elif key in FIELDS and isinstance(vals, list):
            for val in vals:
                _merge(dst, key, str(val))

def _source_fields(doc: Mapping[str, Any], blocks: Sequence[Mapping[str, Any]], vendors: Sequence[str], includes: Sequence[str], skipped: list[dict[str, Any]]) -> dict[str, Any]:
    found = _new_source_fields()
    for block in blocks:
        text = str(block.get("text") or "")
        match = _DEVICE_TEXT_RE.search(text)
        device_name = _clean_val(match.group(1)) if match else ""
        _text_fields(found, text, device_key=device_name, device_name=device_name, locator=str(block.get("location") or ""))
    for ti, table in enumerate(doc.get("tables") or [], 1):
        rows = [table.get("headers") or [], *(table.get("rows") or [])]
        _cat_fields(found, _rows_fields(rows, str(table.get("chapter") or ""), vendors, includes, skipped, f"表格{ti}"))
    return found

def _xlsx_fields(path: Path, vendors: Sequence[str], skipped: list[dict[str, Any]]) -> dict[str, Any]:
    import openpyxl

    try:
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except Exception as exc:
        raise InvalidInputError(f"deviation_xlsx 无法解析为合法 xlsx：{exc}", field="deviation_xlsx") from exc
    found = _new_source_fields()
    try:
        for ws in wb.worksheets:
            rows = [["" if c is None else str(c).strip() for c in r] for r in ws.iter_rows(values_only=True)]
            _cat_fields(found, _rows_fields([r for r in rows if any(c for c in r)], str(ws.title or ""), vendors, [], skipped, f"工作表{ws.title}"))
    finally:
        wb.close()
    return found

def _field_observations(data: Mapping[str, Any], field: str) -> list[Mapping[str, Any]]:
    raw = data.get("_observations")
    if isinstance(raw, list):
        observations = [o for o in raw if isinstance(o, Mapping) and o.get("field") == field and o.get("value")]
        if observations:
            return observations
    vals = data.get(field)
    return [_obs(field, str(v)) for v in vals if str(v)] if isinstance(vals, (list, tuple)) else []

def _mismatch_item(field: str, values_by_source: Mapping[str, Sequence[str]], *, device_key: str = "") -> dict[str, Any]:
    clean = {s: sorted(set(vals)) for s, vals in values_by_source.items() if vals}
    values = sorted({v for vals in clean.values() for v in vals})
    detail = f"设备[{device_key}]的{FIELD_LABELS[field]}在 {'、'.join(clean)} 间不一致" if device_key else f"{FIELD_LABELS[field]}在 {'、'.join(clean)} 间不一致"
    disq = field == "bidder"
    return {"field": field, "label": FIELD_LABELS[field], "device_key": device_key or None, "status": "mismatch", "determination": "inconsistent", "sources": clean, "values_by_source": clean, "values": values, "detail": detail, "kind": "disqualify" if disq else "consistency_gap", "is_disqualifier": disq, "severity": "critical" if disq else "high"}

def _undetermined_item(field: str, values_by_source: Mapping[str, Sequence[str]]) -> dict[str, Any]:
    clean = {s: sorted(set(vals)) for s, vals in values_by_source.items() if vals}
    values = sorted({v for vals in clean.values() for v in vals})
    return {"field": field, "label": FIELD_LABELS[field], "device_key": None, "status": "undetermined", "determination": "undetermined", "undetermined": True, "sources": clean, "values_by_source": clean, "values": values, "detail": f"{FIELD_LABELS[field]}缺少明确设备键（device_key），无法判断跨文件是否一致，标注 undetermined", "kind": "consistency_gap", "is_disqualifier": False, "severity": "high"}

def _reconcile(sources: Mapping[str, Mapping[str, Any]], present: Sequence[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for field in FIELDS:
        per_source: dict[str, dict[str, Any]] = {}
        for src in present:
            data = sources.get(src)
            if not isinstance(data, Mapping):
                continue
            observations = _field_observations(data, field)
            if not observations:
                continue
            keyed: dict[str, dict[str, Any]] = {}
            unkeyed: list[str] = []
            for observation in observations:
                value = str(observation.get("value") or "").strip()
                if not value:
                    continue
                device_key, device_name = str(observation.get("device_key") or "").strip(), str(observation.get("device_name") or "").strip()
                if device_key or device_name:
                    display = device_key or device_name
                    bucket = keyed.setdefault(display, {"vals": [], "name": device_name or display})
                    if value not in bucket["vals"]:
                        bucket["vals"].append(value)
                elif value not in unkeyed:
                    unkeyed.append(value)
            if keyed or unkeyed:
                per_source[src] = {"keyed": {k: sorted(v["vals"]) for k, v in keyed.items()}, "names": {k: str(v["name"]) for k, v in keyed.items()}, "unkeyed": sorted(unkeyed), "unkeyed_rows": int(data.get("_unkeyed_rows") or 0)}
        non_empty: dict[str, list[str]] = {}
        for src, info in per_source.items():
            vals = sorted({v for vs in info["keyed"].values() for v in vs} | set(info["unkeyed"]))
            if vals:
                non_empty[src] = vals
        if len(non_empty) < 2:
            continue
        align_groups: dict[str, dict[str, list[str]]] = {}
        display_by_align: dict[str, str] = {}
        for src, info in per_source.items():
            if not info["keyed"]:
                continue
            name_keys: dict[str, list[str]] = {}
            for key in info["keyed"]:
                name_keys.setdefault(_compact(info["names"].get(key, key)), []).append(key)
            for key, vals in info["keyed"].items():
                norm_name = _compact(info["names"].get(key, key))
                unique_name = bool(norm_name) and len(name_keys.get(norm_name, [])) == 1
                align_key = f"name:{norm_name}" if unique_name else f"key:{_compact(key)}"
                group = align_groups.setdefault(align_key, {})
                bucket = group.setdefault(src, [])
                for val in vals:
                    if val not in bucket:
                        bucket.append(val)
                if align_key not in display_by_align:
                    display_by_align[align_key] = info["names"].get(key, key) if unique_name else key
        for group in align_groups.values():
            for src in list(group):
                group[src] = sorted(set(group[src]))
        ambiguous_sources = {src for src, info in per_source.items() if info["unkeyed_rows"] >= 2 or len(info["unkeyed"]) > 1}
        keyed_count = len(align_groups)
        if keyed_count <= 1 and not ambiguous_sources:
            if len({tuple(non_empty[src]) for src in non_empty}) > 1:
                out.append(_mismatch_item(field, {src: non_empty[src] for src in non_empty}))
            continue
        field_emitted = False
        if keyed_count:
            for align_key in sorted(align_groups):
                values_by_source = {src: vals for src, vals in align_groups[align_key].items() if vals}
                if len(values_by_source) >= 2 and len({tuple(vals) for vals in values_by_source.values()}) > 1:
                    out.append(_mismatch_item(field, values_by_source, device_key=display_by_align.get(align_key, align_key)))
                    field_emitted = True
        if ambiguous_sources:
            if not field_emitted and len({tuple(non_empty[src]) for src in non_empty}) > 1:
                out.append(_mismatch_item(field, {src: non_empty[src] for src in non_empty}))
            elif not field_emitted:
                out.append(_undetermined_item(field, {src: non_empty[src] for src in non_empty}))
            elif keyed_count:
                out.append(_undetermined_item(field, {src: non_empty[src] for src in non_empty if src in ambiguous_sources}))
            continue
        scalar_sources = [src for src in non_empty if per_source[src]["unkeyed"] and not per_source[src]["keyed"]]
        unkeyed_by_source = {src: per_source[src]["unkeyed"] for src in non_empty if per_source[src]["unkeyed"]}
        if scalar_sources and keyed_count and not field_emitted:
            keyed_values = {v for group in align_groups.values() for vals in group.values() for v in vals}
            scalar_values = {v for src in scalar_sources for v in per_source[src]["unkeyed"]}
            if scalar_values - keyed_values:
                out.append(_mismatch_item(field, dict(non_empty)))
                field_emitted = True
            else:
                out.append(_undetermined_item(field, {src: unkeyed_by_source[src] for src in scalar_sources}))
        mixed_unkeyed = {src: vals for src, vals in unkeyed_by_source.items() if per_source[src]["keyed"]}
        if keyed_count and mixed_unkeyed:
            out.append(_undetermined_item(field, mixed_unkeyed))
    return out

def _layer_state(layer: Mapping[str, Any]) -> str | None:
    for key in _STATE_KEYS:
        raw = str(layer.get(key) or "").strip().casefold()
        if raw in _DISPOSITION_TABLE:
            return _DISPOSITION_TABLE[raw]
    return None

def _state_priority(layer: Mapping[str, Any]) -> int:
    state = _layer_state(layer)
    return 3 if state == "handed_to_commercial" else (2 if state == "accepted_risk" else (1 if state else 0))

def _iter_record_layers(item: Mapping[str, Any], depth: int = 0) -> list[Mapping[str, Any]]:
    layers: list[Mapping[str, Any]] = [item]
    if depth >= 3:
        return layers
    disp = item.get("dispositions")
    if isinstance(disp, Mapping):
        direct = any(isinstance(disp.get(k), str) and k in _STATE_KEYS for k in disp) and not any(isinstance(disp.get(k), list) for k in ("items", "details", *SIX_STATES))
        if direct:
            layers.extend(_iter_record_layers(disp, depth + 1))
        else:
            for key in ("items", "details", *SIX_STATES):
                val = disp.get(key)
                if isinstance(val, list):
                    for nested in val:
                        if isinstance(nested, Mapping):
                            layers.extend(_iter_record_layers(nested, depth + 1))
                elif isinstance(val, Mapping) and key not in ("items", "details"):
                    layers.extend(_iter_record_layers(val, depth + 1))
    elif isinstance(disp, list):
        for nested in disp:
            if isinstance(nested, Mapping):
                layers.extend(_iter_record_layers(nested, depth + 1))
    for key in ("prev", "current"):
        nested = item.get(key)
        if isinstance(nested, Mapping):
            layers.extend(_iter_record_layers(nested, depth + 1))
    return layers

def _prev_disposition(item: Mapping[str, Any]) -> str | None:
    states = [_layer_state(layer) for layer in _iter_record_layers(item)]
    for human in ("handed_to_commercial", "accepted_risk"):
        if human in states:
            return human
    return next((state for state in states if state), None)

def _record_ids(item: Mapping[str, Any]) -> set[str]:
    return {str(layer.get(key) or "").strip() for layer in _iter_record_layers(item) for key in ("decision_id", "finding_id", "id", "prev_id") if str(layer.get(key) or "").strip()}

def _has_any(record: Mapping[str, Any], keys: Sequence[str]) -> bool:
    return any(record.get(k) not in (None, "", [], {}) for k in keys)

def _fill_missing(base: dict[str, Any], other: Mapping[str, Any]) -> None:
    for key, value in other.items():
        if key == "dispositions" or value in (None, "", [], {}) or base.get(key) not in (None, "", [], {}):
            continue
        group = next((g for g in _EXCLUSIVE_GROUPS if key in g), None)
        if group is not None and _has_any(base, group):
            continue
        base[key] = value

_SOURCE_REF_KEYS = ("source", "sources", "values_by_source", "source_doc", "doc", "file", "origin", "location", "source_file")

def _collect_source_refs(record: Mapping[str, Any]) -> list[str]:
    refs: list[str] = []
    for layer in _iter_record_layers(record):
        for key in _SOURCE_REF_KEYS:
            value = layer.get(key)
            if value in (None, "", [], {}):
                continue
            refs.append(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str) if isinstance(value, (Mapping, list, tuple)) else str(value))
    raw = record.get("_source_refs")
    if isinstance(raw, list):
        refs.extend(str(item) for item in raw if str(item))
    return list(dict.fromkeys(refs))

def _normalize_prev_record(item: Mapping[str, Any]) -> dict[str, Any]:
    layers = _iter_record_layers(item)
    ordered = sorted(enumerate(layers), key=lambda pair: (-_state_priority(pair[1]), pair[0]))
    base = dict(ordered[0][1])
    for _, layer in ordered[1:]:
        _fill_missing(base, layer)
    refs = _collect_source_refs(item)
    if refs:
        base["_source_refs"] = refs
    state = _prev_disposition(item)
    if state:
        base["disposition"] = state
    return base

def _merge_normalized_records(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    base, other = (dict(right), left) if _state_priority(right) > _state_priority(left) else (dict(left), right)
    refs = list(dict.fromkeys(_collect_source_refs(left) + _collect_source_refs(right)))
    _fill_missing(base, other)
    if refs:
        base["_source_refs"] = refs
    state = _prev_disposition(base) or _prev_disposition(other)
    if state:
        base["disposition"] = state
    return base

def _validate_item_list(value: list[Any]) -> list[Mapping[str, Any]]:
    if not all(isinstance(item, Mapping) for item in value):
        raise InvalidInputError("prev_findings 每一项必须是对象", field="prev_findings")
    return [item for item in value if isinstance(item, Mapping)]

def _collect_prev_items(raw: Any) -> list[Mapping[str, Any]]:
    if isinstance(raw, list):
        return _validate_item_list(raw)
    if not isinstance(raw, Mapping):
        raise InvalidInputError("prev_findings 必须是清单数组或含 findings 数组的对象", field="prev_findings")
    items: list[Mapping[str, Any]] = []
    containers = False
    for key in ("findings", "decision_ledger"):
        if key in raw:
            containers = True
            value = raw.get(key)
            if isinstance(value, list):
                items.extend(_validate_item_list(value))
            elif value is not None:
                raise InvalidInputError("prev_findings 必须是清单数组或含 findings 数组的对象", field="prev_findings")
    if "items" in raw and "dispositions" not in raw:
        containers = True
        value = raw.get("items")
        if isinstance(value, list):
            items.extend(_validate_item_list(value))
        elif value is not None:
            raise InvalidInputError("prev_findings 必须是清单数组或含 findings 数组的对象", field="prev_findings")
    if "dispositions" in raw:
        containers = True
        disp = raw.get("dispositions")
        if isinstance(disp, list):
            items.extend(_validate_item_list(disp))
        elif isinstance(disp, Mapping):
            nested_found = False
            for key in ("items", "details", *SIX_STATES):
                value = disp.get(key)
                if isinstance(value, list):
                    nested_found = True
                    items.extend(_validate_item_list(value))
                elif isinstance(value, Mapping) and key not in ("items", "details"):
                    nested_found = True
                    items.append(value)
            if not nested_found and any(k in disp for k in (*_STATE_KEYS, "finding_id", "decision_id", "id")):
                items.append(disp)
        elif disp is not None:
            raise InvalidInputError("prev_findings 必须是清单数组或含 findings 数组的对象", field="prev_findings")
    if not containers and any(k in raw for k in (*_STATE_KEYS, "finding_id", "decision_id", "id")):
        items.append(raw)
        containers = True
    if not containers:
        raise InvalidInputError("prev_findings 必须是清单数组或含 findings 数组的对象", field="prev_findings")
    return items

def _load_prev_json(raw: Any) -> Any:
    if not isinstance(raw, (str, Path)):
        return raw
    text = str(raw).strip()
    if not text or "\x00" in text or ".." in re.split(r"[\\/]+", text):
        raise InvalidInputError("prev_findings 路径非法或含 .. 段", field="prev_findings")
    path = Path(text).expanduser()
    if path.is_symlink() or not path.is_file() or path.suffix.lower() != ".json":
        raise InvalidInputError(f"prev_findings 不存在、为符号链接或格式非 .json: {path}", field="prev_findings")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise InvalidInputError(f"prev_findings 不是合法 UTF-8 JSON：{exc}", field="prev_findings") from exc

def _prev_list(raw: Any) -> list[dict[str, Any]]:
    raw = _load_prev_json(raw)
    groups: list[dict[str, Any]] = []
    group_ids: list[set[str]] = []
    for item in _collect_prev_items(raw):
        normalized = _normalize_prev_record(item)
        ids = _record_ids(item) | _record_ids(normalized)
        hits = [i for i, known in enumerate(group_ids) if ids and (ids & known)]
        if not hits:
            groups.append(normalized)
            group_ids.append(set(ids))
            continue
        first = hits[0]
        merged, merged_ids = groups[first], set(group_ids[first]) | ids
        for idx in hits[1:]:
            merged = _merge_normalized_records(merged, groups[idx])
            merged_ids |= group_ids[idx]
        groups[first] = _merge_normalized_records(merged, normalized)
        group_ids[first] = merged_ids
        for idx in sorted(hits[1:], reverse=True):
            del groups[idx]
            del group_ids[idx]
    return groups

def _match_score(prev: Mapping[str, Any], current: Mapping[str, Any]) -> int:
    if _record_ids(prev) & _record_ids(current):
        return 100
    prule, crule = str(prev.get("rule") or prev.get("code") or ""), str(current.get("rule") or current.get("code") or "")
    if prule and crule and prule != crule:
        return 0
    pfield, cfield = str(prev.get("field") or ""), str(current.get("field") or "")
    if pfield and cfield and pfield != cfield:
        return 0
    pdev = _compact(_first_key(prev, ("device_key", "device", "device_name")) or "")
    cdev = _compact(_first_key(current, ("device_key", "device", "device_name")) or "")
    if pdev and cdev:
        return 90 if pdev == cdev else 0
    pno, cno = _compact(prev.get("contract_no") or ""), _compact(current.get("contract_no") or "")
    if pno and cno and pno == cno:
        return 85
    ptok, ctok = _compact(prev.get("token") or ""), _compact(current.get("token") or "")
    if ptok and ctok and ptok == ctok:
        pch, cch = _compact(prev.get("chapter") or ""), _compact(current.get("chapter") or "")
        if not pch or not cch or pch == cch:
            return 80
    pq = re.sub(r"\s+", "", str(_first_key(prev, ("quote", "evidence", "source_quote")) or ""))
    cq = re.sub(r"\s+", "", str(_first_key(current, ("quote", "evidence", "source_quote")) or ""))
    if pq and cq:
        if pq == cq and len(pq) >= 6:
            return 75
        if len(pq) >= 12 and len(cq) >= 12 and (pq in cq or cq in pq):
            return 70
    return 0

def _prev_src_unreviewed(prev: Mapping[str, Any], present: Sequence[str]) -> bool:
    prule, chapter = str(prev.get("rule") or ""), str(prev.get("chapter") or "")
    refs = " ".join(_collect_source_refs(prev)).casefold()
    aliases = (("commercial", ("商务稿", "商务文件", "商务标")), ("deviation", ("偏离表", "偏离文件")), ("contracts", ("合同核验", "业绩合同", "合同业绩")))
    referenced = {token for token, names in aliases if token in refs or any(name in refs for name in names)}
    contract_miss = (prule.startswith("CONTRACT_") or chapter == "业绩合同核验" or prev.get("contract_no")) and "contracts" not in present
    cross = prule == "CROSS_FILE_RECONCILIATION" or chapter == "跨文件对账"
    c_miss = cross and (not [s for s in ("commercial", "deviation") if s in present] or any(s in referenced and s not in present for s in ("commercial", "deviation")))
    src_miss = any(s not in present for s in referenced)
    return bool(contract_miss or c_miss or src_miss)

def _record_provenance(record: Mapping[str, Any]) -> tuple[bool, bool]:
    layers = _iter_record_layers(record)
    has_source = any(layer.get(k) not in (None, "", [], {}) for layer in layers for k in _SOURCE_KEYS)
    has_evidence = any(str(layer.get(k) or "").strip() for layer in layers for k in _EVIDENCE_KEYS)
    return has_source, has_evidence

def _first_text(record: Mapping[str, Any], keys: Sequence[str]) -> str:
    for key in keys:
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, (list, tuple)):
            parts = [str(x).strip() for x in value if str(x).strip()]
            if parts:
                return ",".join(parts)
        if isinstance(value, Mapping):
            parts = [str(k).strip() for k in value if str(k).strip()]
            if parts:
                return ",".join(parts)
    return ""

def _dispositions(currents: list[dict[str, Any]], prev_raw: Any, vendors: Sequence[str], includes: Sequence[str], only_disq: bool, present_sources: Sequence[str]) -> dict[str, Any]:
    prev_list = _prev_list(prev_raw) if prev_raw is not None else None

    def entry(state: str, why: str, prev: Mapping[str, Any] | None, cur: Mapping[str, Any] | None, pid: str = "", source_verified: bool = False) -> dict[str, Any]:
        base = cur or prev or {}
        finding_id = str((cur or {}).get("id") or (prev or {}).get("finding_id") or (prev or {}).get("id") or pid or "")
        source = _first_text(base, ("source", "location", "source_file", "source_doc", "doc", "file", "origin", "sources", "chapter"))
        evidence = _first_text(base, ("evidence", "quote", "source_quote", "excerpt"))
        return {"finding_id": finding_id, "prev_id": pid or (str(prev.get("finding_id")) if prev and prev.get("finding_id") else None), "decision_id": pid or "", "disposition": state, "state": state, "reason": why, "rule": str(base.get("rule") or ""), "chapter": str(base.get("chapter") or ""), "quote": str(base.get("quote") or base.get("evidence") or ""), "source": source, "evidence": evidence, "source_verified": bool(source_verified), "current": cur, "prev": dict(prev) if prev else None, "evidence_fact_unchanged": True}

    entries: list[dict[str, Any]] = [entry("new", "未提供上轮清单，本轮全部发现记为新增", None, current) for current in currents] if prev_list is None else []
    if prev_list is not None:
        used: set[int] = set()
        matched: list[int | None] = [None] * len(prev_list)
        candidates: list[tuple[int, int, int]] = []
        for pi, prev in enumerate(prev_list):
            for ci, current in enumerate(currents):
                score = _match_score(prev, current)
                if score > 0:
                    candidates.append((score, pi, ci))
        candidates.sort(key=lambda pair: (-pair[0], pair[1], pair[2]))
        for _, pi, ci in candidates:
            if matched[pi] is None and ci not in used:
                matched[pi] = ci
                used.add(ci)
        for prev, match in zip(prev_list, matched, strict=True):
            hd, cur = _prev_disposition(prev), (currents[match] if match is not None else None)
            pid = str(prev.get("decision_id") or prev.get("id") or prev.get("finding_id") or hashlib.sha256(json.dumps(dict(prev), ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:12])
            layers = _iter_record_layers(prev)
            blob = _compact(" ".join(str(layer.get(k) or "") for layer in layers for k in ("chapter", "vendor", "title", "quote", "evidence", "location")))
            chapter_or_loc = str(prev.get("chapter") or prev.get("location") or "")
            has_source, has_evidence = _record_provenance(prev)
            missing_provenance = not (has_source and has_evidence)
            excluded = bool(any(_compact(v) and _compact(v) in blob for v in vendors) or (includes and chapter_or_loc and not _chap_ok(chapter_or_loc, includes)) or (only_disq and (prev.get("is_disqualifier") is False or prev.get("rule") == "INTERNAL_REVIEW_RESIDUE")) or _prev_src_unreviewed(prev, present_sources))
            if missing_provenance:
                state, why = "unreviewed_scope", "旧项处置缺少来源或证据，按未审范围处理，不能判定已修"
            elif hd in {"accepted_risk", "handed_to_commercial"}:
                state = hd
                why = {"accepted_risk": "保留人工接受风险决定，绝不改写为已满足或已修", "handed_to_commercial": "保留人工转商务决定，不改写证据事实"}[state]
            elif excluded:
                state, why = "unreviewed_scope", "该旧项属于本轮排除或未审范围，不能据此判定已修"
            elif cur is not None:
                state, why = "pending", "本轮范围内复审仍检出该问题，待补充/待整改"
            else:
                state, why = "fixed", "本轮已审范围内未再检出该问题"
            entries.append(entry(state, why, prev, cur, pid, has_source and has_evidence))
        entries.extend(entry("new", "上轮清单未列、本轮新检出", None, current) for i, current in enumerate(currents) if i not in used)
    buckets = {state: [item for item in entries if item["disposition"] == state] for state in SIX_STATES}
    counts = {state: len(buckets[state]) for state in SIX_STATES}
    ledger = [{"decision_id": item["decision_id"], "finding_id": item["finding_id"], "disposition": item["disposition"], "rule": item["rule"], "chapter": item["chapter"], "quote": item["quote"], "source": item["source"], "evidence": item["evidence"], "source_verified": item["source_verified"], "reason": item["reason"]} for item in entries if item["prev"] is not None and item["decision_id"]]
    return {"counts": counts, "summary": counts, **buckets, "items": entries, "details": entries, "total": len(entries), "decision_ledger": ledger, "prev_findings_provided": prev_list is not None, "evidence_fact_unchanged": True}

def save_decision_ledger(decision_ledger_out: str | Path, dispositions: Mapping[str, Any]) -> Path:
    """Explicitly persist the review decision ledger; read-only audits never call this automatically."""
    text = str(decision_ledger_out).strip()
    if not text or "\x00" in text or ".." in re.split(r"[\\/]+", text):
        raise InvalidInputError("decision_ledger_out 路径非法或含 .. 段", field="decision_ledger_out")
    target = Path(text).expanduser()
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise InvalidInputError("decision_ledger_out 必须是不存在的普通文件或普通文件路径", field="decision_ledger_out")
    payload = {"kind": "review_decision_ledger", "version": 1, "decisions": list(dispositions.get("decision_ledger") or []), "counts": dict(dispositions.get("counts") or {})}
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return target
