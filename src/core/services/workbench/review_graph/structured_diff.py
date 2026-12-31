"""Deterministic three-level structured document diff (0 LLM)."""

from __future__ import annotations

import difflib
import json
import re
from collections import Counter
from dataclasses import dataclass
from collections.abc import Iterable
from typing import Any

_CLAUSE_RE = re.compile(
    r"^\s*((?:\d+(?:\.\d+)+[、.]?|\d+[、.]|\d+(?=\s+)|[（(]\d+[）)]|[（(][一二三四五六七八九十]+[）)])|(?:[一二三四五六七八九十]+[、.]))\s*(.*)$"
)
_HEADING_RE = re.compile(r"^(?:第[一二三四五六七八九十百\d]+[章节篇]|#+\s*\S+).*$")
_QUANT_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(%|Gbps|Mbps|Tbps|Kbps|bps|GB|TB|MB|KB|GiB|TiB|MiB|GB/s|MB/s|"
    r"台|套|个|人|年|月|日|小时|分钟|路|核|GHz|核|路|并发|万|亿)?",
    re.I,
)
_NEG_QUALIFIERS = (
    "不少于",
    "不低于",
    "不小于",
    "至少",
    "原厂",
    "免费",
    "免费提供",
    "必须",
    "强制",
    "全量",
    "7×24",
    "7*24",
)
_WEAKEN_QUALIFIERS = (
    "可选",
    "部分满足",
    "不支持",
    "不提供",
    "收费",
    "另行收费",
    "第三方",
    "5×8",
    "5*8",
    "尽量",
    "建议",
)


class _DiffResult(dict):
    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


@dataclass(frozen=True)
class DiffChange:
    kind: str
    clause_key: str
    before: str = ""
    after: str = ""
    reason: str = ""
    code: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "clause_key": self.clause_key,
            "before": self.before,
            "after": self.after,
            "reason": self.reason,
            "code": self.code,
        }


def _text_of(doc: Any) -> tuple[str, list[dict[str, Any]]]:
    if isinstance(doc, str):
        return doc, []
    if isinstance(doc, bytes):
        from core.services.parsing.hub import DocumentHub

        parsed = DocumentHub().parse_document(doc)
        return _text_of(parsed)
    if hasattr(doc, "structured_blocks"):
        parts = []
        tables = []
        for block in doc.structured_blocks:
            kind = getattr(block, "kind", "")
            if kind == "table":
                tables.append(
                    {
                        "headers": list(getattr(block, "headers", ()) or ()),
                        "rows": [
                            list(r[2] if isinstance(r, tuple) and len(r) > 2 else r)
                            for r in (getattr(block, "rows", ()) or ())
                        ],
                        "locator": getattr(block, "locator", ""),
                    }
                )
                continue
            text = str(getattr(block, "text", "") or "")
            if text:
                parts.append(text)
        return "\n".join(parts), tables
    if isinstance(doc, dict):
        return str(doc.get("text") or ""), list(doc.get("tables") or [])
    if isinstance(doc, Iterable):
        parts = []
        tables = []
        for block in doc:
            if isinstance(block, str):
                parts.append(block)
            else:
                parts.append(
                    str(
                        getattr(block, "text", "") or block.get("text", "")
                        if isinstance(block, dict)
                        else getattr(block, "text", "")
                    )
                )
        return "\n".join(parts), tables
    return str(doc or ""), []


def _extract_entries(text: str) -> list[tuple[str, str, tuple[str, str]]]:
    """Extract (key, body, alignment_token) per non-empty line without gluing paragraphs into numbered clauses."""
    entries: list[tuple[str, str, tuple[str, str]]] = []
    occ: Counter[str] = Counter()
    line_no = 0
    for line in str(text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        line_no += 1
        match = _CLAUSE_RE.match(stripped)
        if match:
            base = match.group(1).strip()
            occ[base] += 1
            key = base if occ[base] == 1 else f"{base}#{occ[base]}"
            entries.append((key, match.group(2).strip(), ("num", base)))
        else:
            prefix = "__head_" if _HEADING_RE.match(stripped) and len(stripped) <= 48 else "__line_"
            entries.append((f"{prefix}{line_no}", stripped, ("text", re.sub(r"\s+", " ", stripped))))
    return entries


def _clauses(text: str) -> dict[str, str]:
    """Extract numbered clauses and standalone paragraphs with stable keys that survive appending duplicates."""
    return {key: val for key, val, _ in _extract_entries(text)}


def _quantities(text: str) -> list[tuple[float, str]]:
    out = []
    for m in _QUANT_RE.finditer(str(text or "")):
        out.append((float(m.group(1)), (m.group(2) or "").casefold()))
    return out


def _detect_clause_regression(before: str, after: str) -> list[str]:
    reasons: list[str] = []
    # Compare only same-unit, non-calendar-year metrics positionally; never mix unitless ordinals or years.
    bq = [(v, u) for v, u in _quantities(before) if u and not (u == "年" and 1900 <= v <= 2100)]
    a_by_unit: dict[str, list[float]] = {}
    for v, u in _quantities(after):
        if u and not (u == "年" and 1900 <= v <= 2100):
            a_by_unit.setdefault(u, []).append(v)
    b_seen: dict[str, int] = {}
    for bval, bunit in bq:
        idx = b_seen.get(bunit, 0)
        b_seen[bunit] = idx + 1
        avals = a_by_unit.get(bunit, [])
        if idx < len(avals) and avals[idx] < bval:
            reasons.append(f"数值下调 {bval:g}{bunit} → {avals[idx]:g}{bunit}")
    for qualifier in _NEG_QUALIFIERS:
        if qualifier in before and qualifier not in after:
            reasons.append(f"限定词缺失：{qualifier}")
    if any(tok in after and tok not in before for tok in _WEAKEN_QUALIFIERS):
        reasons.append("出现弱化/否定表述")
    return list(dict.fromkeys(reasons))


def _row_cells(raw: Any) -> list[str]:
    if isinstance(raw, tuple) and len(raw) > 2 and isinstance(raw[2], (list, tuple)):
        raw = raw[2]
    return [str(c).strip() for c in (raw or ())] if not isinstance(raw, str) else [raw.strip()]


def _row_sig(cells: list[str]) -> tuple[str, ...]:
    # Column identity is anchored by the fixed header position; swapping column values is a real change.
    return tuple(c.casefold() for c in cells)


def _diff_tables(
    b_tables: list[dict[str, Any]], a_tables: list[dict[str, Any]], hidden_negative: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Pair tables in document order; compare headers (never negative-deviation) and rows one-to-one."""
    changes: list[dict[str, Any]] = []
    for ti in range(max(len(b_tables), len(a_tables))):
        bt = b_tables[ti] if ti < len(b_tables) else {}
        at = a_tables[ti] if ti < len(a_tables) else {}
        bh = [str(h).strip() for h in (bt.get("headers") or ()) if str(h).strip()]
        ah = [str(h).strip() for h in (at.get("headers") or ()) if str(h).strip()]
        if bh != ah and (bh or ah):
            changes.append(
                {
                    "kind": "header_modified",
                    "key": str(at.get("locator") or bt.get("locator") or f"table_{ti + 1}"),
                    "before": bh,
                    "after": ah,
                    "reason": "表头文字变更",
                    "code": "TABLE_HEADER_MODIFIED",
                }
            )
        b_rows, a_rows = [], []
        for raw in bt.get("rows") or ():
            if cells := _row_cells(raw):
                b_rows.append(cells)
        for raw in at.get("rows") or ():
            if cells := _row_cells(raw):
                a_rows.append(cells)
        used_a, matched_b = set(), set()
        # Pass 1: exact row content (column-position sensitive) matched one-to-one so duplicates never collapse.
        for i, bc in enumerate(b_rows):
            sig = _row_sig(bc)
            for j, ac in enumerate(a_rows):
                if j not in used_a and _row_sig(ac) == sig:
                    used_a.add(j)
                    matched_b.add(i)
                    break
        # Pass 2: same primary key within the paired table -> row_modified (best text match keeps row identity).
        for i, bc in enumerate(b_rows):
            if i in matched_b:
                continue
            cand_j, best_r = None, -1.0
            for j, ac in enumerate(a_rows):
                if j not in used_a and ac and ac[0] == bc[0]:
                    r = difflib.SequenceMatcher(None, " ".join(bc), " ".join(ac), autojunk=False).ratio()
                    if r > best_r:
                        cand_j, best_r = j, r
            if cand_j is not None:
                ac = a_rows[cand_j]
                used_a.add(cand_j)
                matched_b.add(i)
                if " ".join(bc) != " ".join(ac):
                    reasons = _detect_clause_regression(" ".join(bc), " ".join(ac))
                    code = "HIDDEN_NEGATIVE_DEVIATION" if reasons else "TABLE_ROW_MODIFIED"
                    reason = "；".join(reasons) or "表格行内容变更"
                    changes.append(
                        {
                            "kind": "row_modified",
                            "key": bc[0],
                            "before": bc,
                            "after": ac,
                            "reason": reason,
                            "code": code,
                        }
                    )
                    if reasons:
                        hidden_negative.append(
                            {"kind": "row_modified", "key": bc[0], "before": bc, "after": ac, "reason": reason}
                        )
        for i, bc in enumerate(b_rows):
            if i not in matched_b:
                changes.append({"kind": "row_removed", "key": bc[0], "before": bc, "code": "TABLE_ROW_REMOVED"})
                hidden_negative.append({"kind": "row_removed", "key": bc[0], "before": bc})
        for j, ac in enumerate(a_rows):
            if j not in used_a:
                changes.append({"kind": "row_added", "key": ac[0], "after": ac})
    return changes


def structured_diff(
    before: Any, after: Any, *, detect_track_changes: bool = True, labels: tuple[list[str], list[str]] | None = None
) -> dict[str, Any]:
    """Three-level deterministic diff: heading/clause/table-row primary keys + qualifiers."""
    b_text, b_tables = _text_of(before)
    a_text, a_tables = _text_of(after)
    b_entries, a_entries = _extract_entries(b_text), _extract_entries(a_text)
    changes: list[DiffChange] = []
    anomalies: list[dict[str, Any]] = []
    hidden_negative: list[dict[str, Any]] = []
    changed_clauses: list[dict[str, Any]] = []
    pairs: list[tuple[tuple[str, str] | None, tuple[str, str] | None]] = []
    b_toks, a_toks = [e[2] for e in b_entries], [e[2] for e in a_entries]
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, b_toks, a_toks, autojunk=False).get_opcodes():
        if tag == "equal":
            pairs.extend(
                ((b_entries[i1 + k][0], b_entries[i1 + k][1]), (a_entries[j1 + k][0], a_entries[j1 + k][1]))
                for k in range(i2 - i1)
            )
        elif tag == "replace":
            b_seg = b_entries[i1:i2]
            a_seg = a_entries[j1:j2]
            used_j = set()
            for b_key, b_val, b_tok in b_seg:
                best_j, best_r = None, 0.0
                for jj, (_, a_val, a_tok) in enumerate(a_seg):
                    if jj in used_j or a_tok[0] != b_tok[0] or (b_tok[0] == "num" and a_tok[1] != b_tok[1]):
                        continue
                    r = difflib.SequenceMatcher(None, b_val, a_val, autojunk=False).ratio()
                    if r > best_r:
                        best_j, best_r = jj, r
                if best_j is not None and best_r >= 0.25:
                    used_j.add(best_j)
                    pairs.append(((b_key, b_val), (a_seg[best_j][0], a_seg[best_j][1])))
                else:
                    pairs.append(((b_key, b_val), None))
            pairs.extend((None, (a_seg[jj][0], a_seg[jj][1])) for jj in range(len(a_seg)) if jj not in used_j)
        elif tag == "delete":
            pairs.extend(((e[0], e[1]), None) for e in b_entries[i1:i2])
        else:
            pairs.extend((None, (e[0], e[1])) for e in a_entries[j1:j2])
    for b_pair, a_pair in pairs:
        key = a_pair[0] if a_pair is not None else (b_pair[0] if b_pair is not None else "")
        bval, aval = (b_pair[1] if b_pair else ""), (a_pair[1] if a_pair else "")
        if bval == aval:
            continue
        if b_pair is None:
            ch = DiffChange("added", key, "", aval, "新增条款/段落", "CLAUSE_ADDED")
        elif a_pair is None:
            ch = DiffChange("removed", key, bval, "", "条款/段落被删除", "CLAUSE_REMOVED")
        else:
            reasons = _detect_clause_regression(bval, aval)
            if reasons:
                ch = DiffChange("modified", key, bval, aval, "；".join(reasons), "HIDDEN_NEGATIVE_DEVIATION")
                hidden_negative.append(ch.to_dict())
            else:
                ch = DiffChange("modified", key, bval, aval, "文本修订", "CLAUSE_MODIFIED")
        changes.append(ch)
        changed_clauses.append(ch.to_dict())
    # Table header + row alignment per table (headers never trigger hidden-negative deviations).
    table_changes = _diff_tables(b_tables, a_tables, hidden_negative)
    # Unaccepted revision ledger marker.
    has_revisions = False
    for doc in (before, after):
        ledger = getattr(doc, "revision_ledger", None)
        if ledger:
            has_revisions = True
        if isinstance(doc, bytes):
            try:
                import io
                import zipfile

                with zipfile.ZipFile(io.BytesIO(doc)) as archive:
                    xml = archive.read("word/document.xml").decode("utf-8", "ignore")
                    if "<w:delText" in xml or "<w:ins" in xml:
                        has_revisions = True
            except Exception:
                pass
    if detect_track_changes and has_revisions:
        anomalies.append(
            {
                "code": "UNACCEPTED_TRACK_CHANGES",
                "severity": "blocking",
                "auto_fixable": False,
                "evidence": "存在未接受的 Word 修订痕迹",
            }
        )
    for item in hidden_negative:
        anomalies.append(
            {
                "code": "HIDDEN_NEGATIVE_DEVIATION",
                "severity": "blocking",
                "auto_fixable": False,
                "evidence": json.dumps(item, ensure_ascii=False),
            }
        )
    return _DiffResult(
        ok=not anomalies,
        changes=changed_clauses,
        table_changes=table_changes,
        hidden_negative_deviations=hidden_negative,
        anomalies=anomalies,
        summary={
            "clause_changes": len(changed_clauses),
            "table_changes": len(table_changes),
            "hidden_negative": len(hidden_negative),
            "has_unaccepted_track_changes": has_revisions,
        },
    )


structured_document_diff = structured_diff
