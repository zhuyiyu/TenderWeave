from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any
from core.errors import InvalidInputError
from core.contracts.workbench import SourceRef
from core.models import ActorContext, Scope
from core.services.workbench.repository import json_dump, json_load, new_id
from .lint_and_tables import _clean_clause_response_text, _parse_markdown_table_to_blocks, _table_to_blocks
from .prose_sanitize import _clean_pipe_row_text, _sanitize_draft_quote, _strip_internal_ids_from_text
from .schemas import RAW_MARKDOWN_PIPE_RE, _ChapterOut, _DraftParagraph, _MANUAL_HEADING, _PROCEDURAL_SECTION_RE, _Slice3Base

def _append_standard_chapter_blocks(chapter_value: _ChapterOut, *,
                                    current_req_ids: set[str],
                                    deny_terms: Sequence[str],
                                    blocks: list[dict[str, Any]],
                                    block_citations: list[tuple[str, list[str]]]) -> None:
    table_seq = 1

    def append_table(table_obj: Any) -> None:
        nonlocal table_seq
        tb = _table_to_blocks(table_obj, table_seq, deny_terms=deny_terms)
        if not tb:
            return
        blocks.extend(tb)
        cells_local = [item for item in tb if item.get("kind") == "table_cell"]
        if cells_local:
            cited_table = [str(item) for item in table_obj.cited_req_ids
                           if str(item) in current_req_ids]
            if cited_table:
                block_citations.append((cells_local[0]["block_id"], cited_table))
        table_seq += 1

    pending_tables = list(chapter_value.tables)
    for p_index, paragraph in enumerate(chapter_value.paragraphs):
        for table_obj in list(pending_tables):
            after = table_obj.after_paragraph_index
            if after is not None and after < p_index:
                append_table(table_obj)
                pending_tables.remove(table_obj)
        text_value = paragraph.text.strip()
        cited = [str(item) for item in paragraph.cited_req_ids if str(item) in current_req_ids]
        if any(item not in current_req_ids for item in paragraph.cited_req_ids):
            raise InvalidInputError("写章引用了不存在的招标条款", field="paragraphs")
        if paragraph.sub_heading and str(paragraph.sub_heading).strip():
            heading_text = _sanitize_draft_quote(
                _strip_internal_ids_from_text(_clean_pipe_row_text(str(paragraph.sub_heading))),
                deny_terms)
            if heading_text:
                blocks.append({"block_id": new_id("BLK"), "kind": "heading",
                               "text": heading_text, "level": 3, "inline_marks": [],
                               "paragraph_style": "plain"})
        if not text_value:
            continue
        converted = (_parse_markdown_table_to_blocks(
            _sanitize_draft_quote(text_value, deny_terms), deny_terms=deny_terms,
            table_seq=table_seq)
            if (RAW_MARKDOWN_PIPE_RE.search(text_value)
                or re.search(r"(?m)^#{1,6}\s+", text_value)) else [])
        if converted:
            blocks.extend(converted)
            table_ids = list(dict.fromkeys(
                item["table_id"] for item in converted if item.get("kind") == "table_cell"))
            table_seq += len(table_ids)
            if cited:
                bound = next((item for item in converted
                              if item.get("kind") in {"paragraph", "table_cell"}), converted[0])
                block_citations.append((bound["block_id"], cited))
            continue
        text_value = _strip_internal_ids_from_text(_clean_pipe_row_text(text_value))
        if not text_value:
            continue
        blocks.append({"block_id": new_id("BLK"), "kind": "paragraph", "text": text_value,
                       "level": None, "inline_marks": [], "paragraph_style": "plain"})
        block_citations.append((blocks[-1]["block_id"], cited))
    for table_obj in pending_tables:
        append_table(table_obj)

def _consolidate_outline_tree(chapters: list[dict[str, Any]], *,
                              min_top: int = 5, max_top: int = 8,
                              max_total: int = 48) -> list[dict[str, Any]]:
    import copy as _copy
    tree = _copy.deepcopy(chapters)

    def count(nodes: list[dict[str, Any]]) -> int:
        return sum(1 + count(list(node.get("children") or [])) for node in nodes)

    def merge_nodes(left: dict[str, Any], right: dict[str, Any]) -> None:
        left["mapped_requirement_ids"] = list(dict.fromkeys(
            [*(left.get("mapped_requirement_ids") or []),
             *(right.get("mapped_requirement_ids") or [])]))
        if right.get("scoring_basis"):
            left["scoring_basis"] = right.get("scoring_basis")
        left_children = list(left.get("children") or [])
        right_children = list(right.get("children") or [])
        if left_children or right_children:
            left["children"] = [*left_children, *right_children]

    def merge_at(nodes: list[dict[str, Any]], idx: int, *,
                 allow_large: bool = False, allow_subtree: bool = False) -> bool:
        if idx < 0 or idx + 1 >= len(nodes):
            return False
        left, right = nodes[idx], nodes[idx + 1]
        if (list(left.get("children") or []) or list(right.get("children") or [])) and not allow_subtree:
            return False
        if (not allow_large and len(left.get("mapped_requirement_ids") or []) +
                len(right.get("mapped_requirement_ids") or []) > 2):
            return False
        merge_nodes(left, right)
        nodes.pop(idx + 1)
        return True

    def parents(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for node in nodes:
            children = list(node.get("children") or [])
            if children:
                out.append(node)
                out.extend(parents(children))
        return out

    def collapse_shells(nodes: list[dict[str, Any]]) -> bool:
        changed = False
        for node in list(nodes):
            children = list(node.get("children") or [])
            if len(children) == 1:
                child = children[0]
                child["mapped_requirement_ids"] = list(dict.fromkeys(
                    [*(node.get("mapped_requirement_ids") or []),
                     *(child.get("mapped_requirement_ids") or [])]))
                node.clear()
                node.update(child)
                changed = True
            elif children and collapse_shells(children):
                changed = True
        return changed

    def merge_any_child(tree_nodes: list[dict[str, Any]]) -> bool:
        for parent_node in sorted(parents(tree_nodes),
                                  key=lambda n: len(list(n.get("children") or [])), reverse=True):
            children = parent_node.get("children") or []
            for idx in range(len(children) - 1):
                if merge_at(children, idx, allow_large=True, allow_subtree=True):
                    return True
        return False

    while count(tree) > max_total:
        if collapse_shells(tree):
            continue
        merged = False
        for parent_node in sorted(parents(tree),
                                  key=lambda n: len(list(n.get("children") or [])), reverse=True):
            children = parent_node.get("children") or []
            for idx in range(len(children) - 1):
                if count(tree) <= max_total:
                    break
                if merge_at(children, idx, allow_large=False):
                    merged = True
                    break
            if merged or count(tree) <= max_total:
                break
        if count(tree) <= max_total:
            break
        if not merged and merge_any_child(tree):
            merged = True
        if not merged and len(tree) > max(min_top, 1):
            merge_nodes(tree[0], tree[1])
            tree.pop(1)
            merged = True
        if not merged:
            break
    while len(tree) > max_top:
        merge_nodes(tree[0], tree[1])
        tree.pop(1)

    # A single/very narrow giant root is split into 5 semantic ICT pillars
    # plus an isolated 6th procedural/compliance pillar, preserving all ids.
    if len(tree) < 4:
        carried_top_ids: list[str] = []
        for top in tree:
            if top.get("children"):
                carried_top_ids.extend(top.get("mapped_requirement_ids") or [])
        items: list[dict[str, Any]] = []
        for top in tree:
            children = list(top.get("children") or [])
            if children:
                items.extend(children)
            else:
                items.append(top)
        if len(items) >= 6:
            target_count = max(1, max_total - (min_top - 1))
            while count(tree) > target_count:
                if not merge_any_child(tree):
                    if len(items) >= 2:
                        merge_nodes(items[0], items[1])
                        items.pop(1)
                        tree = [{"level": 1, "title": "专项响应",
                                 "writing_mode": "standard_prose",
                                 "mapped_requirement_ids": [],
                                 "scoring_basis": None, "children": items}]
                    else:
                        break
            items = []
            for top in tree:
                children = list(top.get("children") or [])
                if children:
                    carried_top_ids.extend(top.get("mapped_requirement_ids") or [])
                    items.extend(children)
                else:
                    items.append(top)
            if carried_top_ids and items:
                target_item = next(
                    (item for item in items
                     if not _PROCEDURAL_SECTION_RE.search(str(item.get("title") or ""))),
                    items[0])
                target_item["mapped_requirement_ids"] = list(dict.fromkeys(
                    [*carried_top_ids, *(target_item.get("mapped_requirement_ids") or [])]))
            if len(items) >= 6:
                clause_re = re.compile(
                    r"逐条响应|逐条|关键条款|实质性条款|核心指标响应|重要指标|偏离说明|条款响应")
                ops_re = re.compile(r"运维|SLA|售后|培训|应急|备件|维保|服务保障|运营")
                impl_re = re.compile(r"实施|进度|质量|质控|交付|验收")
                understanding_re = re.compile(r"理解|总体|概述|背景|现状|需求|建设目标|项目概况")
                buckets: list[list[dict[str, Any]]] = [[] for _ in range(6)]
                for item in items:
                    title = str(item.get("title") or "")
                    if _PROCEDURAL_SECTION_RE.search(title):
                        bucket_index = 5
                    elif clause_re.search(title):
                        bucket_index = 2
                    elif ops_re.search(title):
                        bucket_index = 4
                    elif impl_re.search(title):
                        bucket_index = 3
                    elif understanding_re.search(title):
                        bucket_index = 0
                    else:
                        bucket_index = 1
                    buckets[bucket_index].append(item)
                # Fill empty non-procedural pillars from the largest non-proc bucket.
                for bucket_index in range(5):
                    if buckets[bucket_index]:
                        continue
                    donors = [(len(buckets[j]), j) for j in range(5) if len(buckets[j]) > 1]
                    if donors:
                        _size, donor_index = max(donors)
                        buckets[bucket_index].append(buckets[donor_index].pop())
                titles = ["项目理解与总体方案", "核心技术方案", "关键条款逐条响应",
                          "实施与质量控制", "运维保障与培训", "商务合规与响应文件支撑"]
                rebuilt: list[dict[str, Any]] = []
                for idx, bucket in enumerate(buckets):
                    if not bucket:
                        continue
                    top_node = {
                        "level": 1,
                        "title": titles[idx],
                        "writing_mode": "standard_prose",
                        "mapped_requirement_ids": [],
                        "scoring_basis": None,
                        "children": [],
                    }
                    for child in bucket:
                        if int(child.get("level") or 2) <= 1:
                            child["level"] = 2
                        top_node["children"].append(child)
                    rebuilt.append(top_node)
                tree = rebuilt
    return tree

def _normalize_clause_paragraphs(
    paragraphs: Sequence[_DraftParagraph],
    allowed_req_ids: set[str],
) -> tuple[list[_DraftParagraph], list[str]]:
    valid: list[_DraftParagraph] = []
    errors: set[str] = set()
    for paragraph in paragraphs:
        if not paragraph.text.strip():
            continue
        cited = list(dict.fromkeys(str(item) for item in paragraph.cited_req_ids if str(item)))
        if any(item not in allowed_req_ids for item in cited):
            raise InvalidInputError("写章引用了不存在的招标条款", field="paragraphs")
        if not cited:
            errors.add("empty_citation")
            continue
        if len(cited) > 1:
            errors.add("multi_citation")
            continue
        valid.append(_DraftParagraph(
            text=paragraph.text.strip(), cited_req_ids=cited,
            evidence_refs=list(dict.fromkeys(paragraph.evidence_refs)),
        ))
    if "empty_citation" in errors:
        return [], ["empty_citation"]
    if "multi_citation" in errors:
        return [], ["multi_citation"]
    merged: dict[str, _DraftParagraph] = {}
    for paragraph in valid:
        req_id = paragraph.cited_req_ids[0]
        if req_id not in merged:
            merged[req_id] = paragraph
            continue
        previous = merged[req_id]
        next_text = _clean_clause_response_text(paragraph.text)
        if next_text.startswith("我方响应："):
            next_text = next_text[len("我方响应："):].strip()
        merged_text = _clean_clause_response_text(f"{previous.text}\n{next_text}")
        merged[req_id] = _DraftParagraph(
            text=merged_text or previous.text,
            cited_req_ids=[req_id],
            evidence_refs=list(dict.fromkeys([*previous.evidence_refs, *paragraph.evidence_refs])),
            sub_heading=previous.sub_heading,
        )
    if not merged:
        return [], ["empty_citation"]
    return list(merged.values()), []

def _source_refs_from_basis(basis: Any) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []
    seen: set[tuple[str, int, str]] = set()
    for item in basis if isinstance(basis, list) else []:
        if not isinstance(item, dict):
            continue
        candidate = item.get("source_ref") if isinstance(item.get("source_ref"), dict) else item
        if not isinstance(candidate, dict):
            continue
        try:
            ref = SourceRef.model_validate({key: candidate.get(key) for key in
                                            ("source_doc_id", "version", "sha256")})
        except Exception:
            continue
        key = (ref.source_doc_id, ref.version, ref.sha256)
        if key not in seen:
            seen.add(key)
            refs.append(ref.model_dump(mode="json"))
    return refs

class _Slice3OutlineHelperMixin(_Slice3Base):
    def _outline_meta(self, conn, scope: Scope, module_id: str) -> dict[str, Any]:
        row = conn.execute(
            "SELECT r.outline_meta_json,r.blocks_index_json FROM document_modules m "
            "JOIN document_module_revisions r ON r.project_id=m.project_id AND r.lot_id=m.lot_id "
            "AND r.module_id=m.module_id AND r.revision=m.current_revision "
            "WHERE m.project_id=? AND m.lot_id=? AND m.module_id=?",
            (scope.project_id, scope.lot_id, module_id),
        ).fetchone()
        return json_load(row["outline_meta_json"], {}) if row is not None else {}

    def _normalize_outline_siblings(self, conn, scope: Scope, parent: str | None,
                                    hint: str | None = None, index: int | None = None) -> None:
        parent_filter = "parent_module_id IS NULL" if parent is None else "parent_module_id=?"
        params = (scope.project_id, scope.lot_id) if parent is None else (scope.project_id, scope.lot_id, parent)
        rows = conn.execute(
            "SELECT module_id,ordinal FROM document_modules WHERE project_id=? AND lot_id=? "
            f"AND {parent_filter} AND outline_removed_at IS NULL ORDER BY ordinal,module_id",
            params,
        ).fetchall()
        ids = [str(row["module_id"]) for row in rows]
        if hint in ids:
            ids.remove(hint)
            position = len(ids) if index is None else max(0, min(int(index), len(ids)))
            ids.insert(position, hint)
        for ordinal, module_id in enumerate(ids):
            conn.execute(
                "UPDATE document_modules SET ordinal=? WHERE project_id=? AND lot_id=? AND module_id=?",
                (ordinal, scope.project_id, scope.lot_id, module_id),
            )
            meta = self._outline_meta(conn, scope, module_id)
            if meta:
                meta["ordinal"] = ordinal
                conn.execute(
                    "UPDATE document_module_revisions SET outline_meta_json=? WHERE project_id=? AND lot_id=? "
                    "AND module_id=? AND revision=(SELECT current_revision FROM document_modules "
                    "WHERE project_id=? AND lot_id=? AND module_id=?)",
                    (json_dump(meta), scope.project_id, scope.lot_id, module_id,
                     scope.project_id, scope.lot_id, module_id),
                )

    def outline_view(self, scope: Scope, actor: ActorContext) -> dict[str, Any]:
        with self.repo.open(scope, actor) as (_, conn, _repo):
            state = self.repo.state(conn, scope)
            rows = conn.execute(
                "SELECT m.*,r.title,r.outline_meta_json FROM document_modules m "
                "JOIN document_module_revisions r ON r.project_id=m.project_id AND r.lot_id=m.lot_id "
                "AND r.module_id=m.module_id AND r.revision=m.current_revision "
                "WHERE m.project_id=? AND m.lot_id=? AND m.kind='chapter' AND m.outline_removed_at IS NULL "
                "ORDER BY m.ordinal,m.module_id",
                (scope.project_id, scope.lot_id),
            ).fetchall()
            nodes = {}
            roots = []
            for row in rows:
                meta = json_load(row["outline_meta_json"], {})
                mapped_direct = (meta["mapped_requirements"] if "mapped_requirements" in meta
                                 else meta.get("mapped_requirement_ids", [])) or []
                node = {"module_id": row["module_id"], "revision": int(row["current_revision"]),
                        "level": int(meta.get("level", 1)), "title": row["title"],
                        "writing_mode": meta.get("writing_mode", "standard_prose"),
                        "mapped_requirement_ids": list(mapped_direct),
                        "direct_req_count": len(set(str(item) for item in mapped_direct)),
                        "req_count": 0,
                        "scoring_basis": meta.get("scoring_basis"), "children": []}
                nodes[row["module_id"]] = node
            for row in rows:
                node = nodes[row["module_id"]]
                parent = row["parent_module_id"]
                if parent and parent in nodes:
                    nodes[parent]["children"].append(node)
                else:
                    roots.append(node)

            def _count_req(node: dict[str, Any]) -> set[str]:
                direct = {str(item) for item in node.get("mapped_requirement_ids") or []}
                child_ids: set[str] = set()
                for child in node.get("children") or []:
                    child_ids |= _count_req(child)
                all_ids = direct | child_ids
                node["req_count"] = len(all_ids)
                node["direct_req_count"] = len(direct)
                return all_ids

            all_mapped: set[str] = set()
            for root in roots:
                all_mapped |= _count_req(root)
            current_req_ids = {str(r["req_id"]) for r in conn.execute(
                "SELECT req_id FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1",
                (scope.project_id, scope.lot_id)).fetchall()}
            mapped_valid = all_mapped & current_req_ids
            return {"baseline_revision": int(state["baseline_revision"]),
                    "outline_revision": int(state["outline_revision"]), "chapters": roots,
                    "total_req_count": len(current_req_ids),
                    "mapped_req_count": len(mapped_valid),
                    "unmapped_req_count": len(current_req_ids - mapped_valid)}

    @staticmethod
    def _validate_outline_nodes(nodes: list[dict[str, Any]], current_req_ids: set[str], level: int = 1) -> None:
        if level > 4:
            raise InvalidInputError("大纲层级不得超过 4 级", field="chapters")
        for node in nodes:
            node_level = int(node.get("level", level))
            if node_level != level or node_level < 1 or node_level > 4:
                raise InvalidInputError("大纲层级不连续", field="chapters")
            title = str(node.get("title") or "").strip()
            if not title or _MANUAL_HEADING.search(title):
                raise InvalidInputError("大纲标题不得包含手写编号", field="chapters")
            if level >= 2 and not 4 <= len(re.sub(r"\s+", "", title)) <= 12:
                raise InvalidInputError("二至四级标题须为 4 至 12 字", field="chapters")
            mapped = list(node.get("mapped_requirement_ids") or [])
            if any(item not in current_req_ids for item in mapped):
                raise InvalidInputError("大纲引用了不存在的招标条款", field="chapters")
            if node.get("writing_mode") not in {"standard_prose", "clause_by_clause", "commercial_draft"}:
                raise InvalidInputError("写作模式不合法", field="chapters")
            children = list(node.get("children") or [])
            if level >= 4:
                if children:
                    raise InvalidInputError("四级标题不能继续嵌套", field="chapters")
                continue
            _Slice3OutlineHelperMixin._validate_outline_nodes(children, current_req_ids, level + 1)

    @staticmethod
    def _validate_manual_title(title: str, level: int) -> None:
        clean = str(title or "").strip()
        if not clean or _MANUAL_HEADING.search(clean):
            raise InvalidInputError("大纲标题不得包含手写编号", field="title")
        if level >= 2 and not 4 <= len(re.sub(r"\s+", "", clean)) <= 12:
            raise InvalidInputError("二至四级标题须为 4 至 12 字", field="title")

    @staticmethod
    def _normalize_ai_outline(nodes: list[dict[str, Any]], current_req_ids: set[str],
                              level: int = 1) -> list[dict[str, Any]]:
        normalized: list[dict[str, Any]] = []
        for node in nodes if isinstance(nodes, list) else []:
            if not isinstance(node, dict):
                continue
            if level > 4:
                continue
            title = re.sub(r"^\s*(?:\d+(?:\.\d+)*[.\s、]|[（(][一二三四五六七八九十\d]+[）)]|第[一二三四五六七八九十\d]+[章节])\s*", "",
                           str(node.get("title") or "")).strip()
            if level >= 2:
                if len(title) < 4:
                    title = (title + "技术说明")[:12]
                elif len(title) > 12:
                    title = title[:12]
            if not title:
                title = "项目理解" if level == 1 else "章节说明"
            mapped = [str(item) for item in node.get("mapped_requirement_ids") or []
                      if str(item) in current_req_ids]
            mode = str(node.get("writing_mode") or "standard_prose")
            if mode not in {"standard_prose", "clause_by_clause", "commercial_draft"}:
                mode = "standard_prose"
            children = _Slice3OutlineHelperMixin._normalize_ai_outline(list(node.get("children") or []),
                                                          current_req_ids, level + 1)
            normalized.append({"level": level, "title": title, "writing_mode": mode,
                               "mapped_requirement_ids": mapped,
                               "scoring_basis": node.get("scoring_basis"),
                               "children": children})
        return normalized

