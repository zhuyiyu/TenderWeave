"""Zero-API agent domain handlers for Module C: deviation.rows, deviation.vendor_diff, deviation.p2p."""
from __future__ import annotations
import hashlib
import io
import re
import tempfile
from difflib import SequenceMatcher
from pathlib import Path, PurePosixPath
from typing import Any
from core.errors import InvalidInputError
from core.models import ActorContext
from core.services.workbench.agent_work import WorkDomain, _dump, register_work_domain
from core.services.workbench.deviation import confirmation as cfm
from core.services.workbench.deviation.calibration import (
    claim_supported_by_evidence,
    extract_quantity_claims,
    match_claim_to_evidence,
)
from core.services.workbench.deviation.risk import _clean_draft_response
from core.services.workbench.p2p_export import P2PConflictError, export_chapter_p2p, inspect_p2p_layout, plan_p2p_answers
from core.services.workbench.repository import WorkbenchRepository, digest, json_load
from core.services.workbench.vendor_materials_ops import _code_eq, _pcodes
from core.services.workbench.vendor_parts.agent import _live_maps, _stale_reason, lot_context
from core.services.workbench.vendor_reconcile import _claims, _features
from core.services.workbench.verify import _is_substantive_deviation_response
from core.storage.worldirs import read_work_nested_bytes

_FLAGS = {'none': 'none', 'positive': 'positive', 'negative': 'negative', 'pending_evidence': 'pending_evidence', '无偏离': 'none', '正偏离': 'positive', '负偏离': 'negative', '待核': 'pending_evidence', '待复核': 'pending_evidence', '待确认': 'pending_evidence'}
_RELATIONS = {'match': 'match', '一致': 'match', '相同': 'match', 'partial': 'partial', '部分差异': 'partial', '部分一致': 'partial', 'conflict': 'conflict', '冲突': 'conflict', 'new': 'new', '新增': 'new', 'unmatched': 'unmatched', '未匹配': 'unmatched', '无匹配': 'unmatched'}
_BAD_TEXT_RE = re.compile('(?:REQ|ROW|EVD|GAP|MOD|BLK|DEV|DOC)-[A-Za-z0-9]|\\{\\{|\\}\\}|【待(?:填|补充)[^】]*】')
_MODEL_STOP = re.compile('^(?:ISO|IEC|GB|GBT|ITU|IEEE|YD|JTG|CE|FCC|UL|MTBF)[\\d\\-]', re.I)
_DATE_MASK_RE = re.compile('20\\d{2}\\s*年\\s*\\d{1,2}\\s*月\\s*\\d{1,2}\\s*日|20\\d{2}[-/]\\d{1,2}[-/]\\d{1,2}')
_P2P_FORCE_RE = re.compile('逐行应答|逐条应答|逐项应答|逐行填写|逐条填写|强制逐行|不得.{0,4}汇答|禁止.{0,4}汇答|不接受.{0,6}汇答')

def _need(bad: Any, msg: str, field: str | None=None, details: dict[str, Any] | None=None) -> None:
    if bad:
        raise InvalidInputError(msg, field=field, details=details)

def _cfm_block(scope: Any, reason: str, msg: str, **extra: Any) -> cfm.ConfirmationRequiredError:
    return cfm.ConfirmationRequiredError(f'{msg}（{reason}）', details={'reason': reason, 'project_id': scope.project_id, 'lot_id': scope.lot_id, 'four_items': cfm.FOUR_ITEMS_PREVIEW, 'confirmation_preview': cfm.FOUR_ITEMS_PREVIEW, **extra})

def _projects_root(conn: Any) -> Path:
    row = next((r for r in conn.execute('PRAGMA database_list').fetchall() if r[1] == 'main'), None)
    _need(row is None or not row[2], '无法定位项目数据库路径')
    return Path(str(row[2])).resolve().parent.parent

def _conn_actor(conn: Any, scope: Any) -> ActorContext:
    rec = cfm._load_active(conn, scope, cfm.DEVIATION_KIND) or cfm._load_active(conn, scope, cfm.SCOPE_KIND) or {}
    return ActorContext(operator=str(rec.get('confirmed_by_subject') or 'local_user'), actor_type='human')

def _scope_gate(conn: Any, scope: Any) -> dict[str, Any]:
    rec = cfm.require_scope_confirmation(WorkbenchRepository(_projects_root(conn)), scope, _conn_actor(conn, scope), conn=conn)
    return rec

def _four_gate(conn: Any, scope: Any) -> tuple[dict[str, Any], str | None]:
    active = cfm._load_active(conn, scope, cfm.DEVIATION_KIND)
    if active is None:
        raise _cfm_block(scope, 'not_confirmed', '尚未完成四项人工确认（原格式/表种/范围/口径），禁止准备或写入偏离应答')
    tk = str(active.get('table_kind') or 'both')
    gdom = tk if tk in {'technical', 'commercial'} else None
    rec = cfm.require_deviation_write_confirmation(WorkbenchRepository(_projects_root(conn)), scope, _conn_actor(conn, scope), conn=conn, domain=gdom, check_all=False)
    if not rec.get('req_revs') or not rec.get('scope_items'):
        raise _cfm_block(scope, 'empty_baseline', '四项确认依据或范围为空')
    return (rec, gdom)

def _in_scope(req: Any, scope_items: list[str]) -> bool:
    return scope_items == ['all'] or str(req['req_id']) in scope_items or str(req['title'] or '') in scope_items or (str(req['clause_label'] or '') in scope_items)

def _tier(req: Any) -> tuple[int, str]:
    lv, mk, q = (str(req['requirement_level'] or ''), str(req['original_marker'] or ''), str(req['source_quote'] or ''))
    if lv == 'star_disqualify' or mk == '★' or '★' in q:
        return (0, '★')
    if lv == 'triangle_key' or mk == '▲' or '▲' in q:
        return (1, '▲')
    return (2, '评分') if lv == 'scoring' or str(req['score_points'] or '') not in {'', '0', '0.0'} else (3, '普通')

def _models(text: str) -> set[str]:
    pcs = _pcodes(text)
    return {m for m in _features(text)['models'] if not _MODEL_STOP.match(m) and (not any(_code_eq(m, pc) for pc in pcs))}

def _qitems(text: str) -> list[dict[str, Any]]:
    return [{'v': float(c['quantity']['value']), 'fam': str(c['quantity']['family']), 'metric': str(c.get('metric') or ''), 'raw': f'{c['value_text']}{c['unit_raw']}', 'op': str(c.get('inferred_op') or c.get('op') or '>=')} for c in _claims(_DATE_MASK_RE.sub(' ', str(text or ''))) if c.get('has_unit') and c.get('quantity')]

def _pack(entries: list[dict[str, Any]], parts_count: Any, units_per_part: Any, default_step: int) -> list[list[dict[str, Any]]]:
    n = len(entries)
    if not n:
        return []
    k, step = (min(max(1, int(parts_count)), n) if parts_count else 0, max(1, min(200, int(units_per_part or default_step))))
    groups = [entries[i * n // k:(i + 1) * n // k] for i in range(k)] if k else [entries[i:i + step] for i in range(0, n, step)]
    return [g for g in groups if g]

def _read_pkt(paths: Any, lot: str, run: str, part: str) -> dict[str, Any]:
    raw = read_work_nested_bytes(paths, lot, ['agent_work', run, 'packets', f'{part}.json'])
    pkt = json_load(raw.decode('utf-8'), {}) if raw is not None else {}
    core = {k: v for k, v in pkt.items() if k not in {'input_digest', 'result_template', 'instructions_zh'}}
    _need(raw is None or 'sha256:' + digest(core) != pkt.get('input_digest'), '任务包缺失或摘要校验失败（可能被篡改）')
    return pkt

def _src_bytes(paths: Any, lot: str, m: dict[str, Any]) -> bytes:
    parts = PurePosixPath(str(m['source_ref']['relative_path'])).parts
    raw = read_work_nested_bytes(paths, lot, list(parts[2:])) if len(parts) >= 3 else None
    _need(raw is None or hashlib.sha256(raw).hexdigest() != str(m['source_ref']['sha256']), '暂存原件缺失或摘要变化')
    return bytes(raw)

def _base_pkt(domain: WorkDomain, run_id: str, scope: Any, part_id: str, base_rev: int, ref: dict[str, Any], info: dict[str, Any]) -> dict[str, Any]:
    rext = info.get('run_extra') or {}
    return {'schema': 'tw.work/1', 'kind': domain.kind, 'run': run_id, 'part': part_id, 'epoch': 1, 'scope': {'org': 'default', 'project': scope.project_id, 'lot': scope.lot_id}, 'revisions': {'baseline': base_rev, 'source_version': int(ref['version']), 'deviation': int(rext.get('deviation_revision') or 0)}, 'source_ref': {k: ref[k] for k in ('source_doc_id', 'version', 'sha256', 'origin_label')}, 'context_only': [], 'limits': {'max_result_bytes': 2097152, 'max_items': 2000}, 'output_schema': domain.output_schema}

def _pkt_wrap(core: dict[str, Any], tpl: dict[str, Any], ins: str) -> dict[str, Any]:
    in_d = 'sha256:' + digest(core)
    return {**core, 'input_digest': in_d, 'result_template': {**tpl, 'input_digest': in_d}, 'instructions_zh': ins}

def _sk_un(result: dict[str, Any], expected: set[str], used: set[str], forbid: str='') -> tuple[list[dict[str, str]], list[str]]:
    rsk, run = (result.get('skipped') or [], result.get('unread') or [])
    _need(not isinstance(rsk, list) or not isinstance(run, list) or any(not isinstance(x, str) for x in run) or bool(forbid and run), forbid or 'skipped/unread 格式非法')
    out = []
    for s in rsk:
        uid, rs = (s.get('unit_id'), s.get('reason')) if isinstance(s, dict) and set(s) == {'unit_id', 'reason'} else (None, '')
        _need(not isinstance(uid, str) or uid not in expected or uid in used or (not isinstance(rs, str)) or (len(rs.strip()) < 2) or any(x['unit_id'] == uid for x in out), 'skipped 含越界/重复 unit_id、与 items 重叠或 reason 不足2字')
        out.append({'unit_id': uid, 'reason': rs.strip()[:300]})
    sk_ids = {x['unit_id'] for x in out}
    _need(bool(used & sk_ids) or used | sk_ids | set(run) != expected, '提交集合未互斥覆盖本片 targets', details={'missing': sorted(expected - used - sk_ids - set(run))[:20]})
    return (out, list(run))

def _ev_pool(conn: Any, scope: Any) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    prof, (la, rq, av) = (lot_context(conn, scope), _live_maps(conn, scope))
    by_id, by_req = ({}, {})
    for r in conn.execute('SELECT evidence_id, source_quote, locator_json FROM evidences WHERE project_id=? AND lot_id=? ORDER BY evidence_id', (scope.project_id, scope.lot_id)).fetchall():
        loc = json_load(r['locator_json'], {})
        if not isinstance(loc, dict) or loc.get('kind') != 'vendor_evidence' or (not bool(loc.get('active', True))) or (_stale_reason(loc.get('vendor_id'), loc.get('req_id'), loc.get('valid_until'), loc.get('requirement_revision'), prof, la, rq, av) is not None):
            continue
        rid, eid = (str(loc.get('req_id') or ''), str(r['evidence_id']))
        if rid:
            e = {'evidence_id': eid, 'req_id': rid, 'vendor_id': loc.get('vendor_id'), 'file_id': loc.get('file_id'), 'model': str(loc.get('model') or ''), 'actual': str(loc.get('actual') or ''), 'valid_until': str(loc.get('valid_until') or ''), 'page': loc.get('page'), 'page_ref': str(loc.get('page_ref') or ''), 'material_kind': str(loc.get('material_kind') or ''), 'quote': str(r['source_quote'] or '')}
            by_id[eid] = e
            by_req.setdefault(rid, []).append(e)
    return (by_id, by_req)

def _rows_prepare(fn: str, data: bytes, parts_count: Any, units_per_part: Any, conn: Any, scope: Any, extra_kw: dict[str, Any]):
    rec, gdom = _four_gate(conn, scope)
    scope_items, tk, caliber = (list(rec.get('scope_items') or ['all']), str(rec.get('table_kind') or 'both'), str(rec.get('caliber') or 'zero_deviation_draft'))
    _, ev_by_req = _ev_pool(conn, scope)
    reqs = [dict(r) for r in conn.execute('SELECT req_id, revision, requirement_level, original_marker, clause_label, title, source_quote, score_points, requirement_domain, COALESCE(source_order, 999999) AS s_ord FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1 ORDER BY COALESCE(source_order, 999999), req_id', (scope.project_id, scope.lot_id)).fetchall()]
    reqs = [r for r in reqs if (not gdom or str(r['requirement_domain'] or 'technical') == gdom) and _in_scope(r, scope_items)]
    if not reqs:
        raise _cfm_block(scope, 'scope_no_matching_clause', '确认表种与确认范围内没有可起草的有效招标条款', confirmed_scope=scope_items, table_kind=tk)
    by_req_rows = {}
    for cr in conn.execute('SELECT c.row_id, c.current_revision, c.readiness, c.human_locked, d.req_id, d.response_text, d.body_json FROM deviation_current c JOIN deviation_rows_v11 d ON d.project_id=c.project_id AND d.lot_id=c.lot_id AND d.row_id=c.row_id AND d.revision=c.current_revision WHERE c.project_id=? AND c.lot_id=? AND c.is_deleted=0 ORDER BY c.display_order, c.row_id', (scope.project_id, scope.lot_id)).fetchall():
        by_req_rows.setdefault(str(cr['req_id'] or ''), []).append(dict(cr))
    entries = []
    for r in reqs:
        rid, quote, (tr, tlabel) = (str(r['req_id']), str(r['source_quote'] or ''), _tier(r))
        for cr in by_req_rows.get(rid) or [None]:
            bj = json_load(cr['body_json'], {}) or {} if cr is not None else {}
            row_id, evs = (str(cr['row_id']) if cr is not None else None, ev_by_req.get(rid, []))
            locked = bool(cr['human_locked']) or bool(bj.get('human_locked')) if cr is not None else False
            entries.append({'id': row_id or f'NEW-{rid}', 'row_id': row_id, 'row_revision': int(cr['current_revision']) if cr is not None else None, 'req_id': rid, 'requirement_revision': int(r['revision']), 'text': quote, 'quote': quote, 'clause_label': str(r['clause_label'] or ''), 'title': str(r['title'] or ''), 'domain': str(r['requirement_domain'] or 'technical'), 'tier': tlabel, 'tier_rank': tr, 's_ord': int(r['s_ord'] or 0), 'human_locked': locked, 'caliber': caliber, 'current_response': str(cr['response_text'] or '') if cr is not None else '', 'current_flag': str(bj.get('deviation_flag') or ''), 'readiness_color': str(cr['readiness'] or '') if cr is not None else '', 'ev': evs[:8], 'ev_ids': [x['evidence_id'] for x in evs][:50]})
    entries.sort(key=lambda e: (e['tier_rank'], e['s_ord'], e['req_id'], e['id']))
    st_row, snaps = (conn.execute('SELECT deviation_revision FROM lot_workbench_state WHERE project_id=? AND lot_id=?', (scope.project_id, scope.lot_id)).fetchone(), {e['id']: {'row_id': e['row_id'], 'row_rev': e['row_revision'], 'req_id': e['req_id'], 'req_rev': e['requirement_revision']} for e in entries})
    return (_pack(entries, parts_count, units_per_part, 12), {'run_extra': {'deviation_revision': int(st_row[0]) if st_row else 0, 'caliber': caliber, 'gate_domain': gdom, 'table_kind': tk, 'row_snapshots': snaps}, 'source_kind': 'reference', 'confirmations': {'deviation': rec['confirmation_id'], 'scope': rec.get('scope_confirmation_id'), 'scope_items': scope_items, 'table_kind': tk, 'caliber': caliber}, 'plan_extra': {'target_count': len(entries), 'priority_order': ['★', '▲', '评分', '普通'], 'human_locked_targets': sum(1 for e in entries if e['human_locked']), 'table_kind': tk, 'caliber': caliber}})

def _rows_packet(domain: WorkDomain, run_id: str, scope: Any, part_id: str, base_rev: int, ref: dict[str, Any], chunk: list[dict[str, Any]], info: dict[str, Any]) -> dict[str, Any]:
    srcs, targets = ([{'id': e['id'], 'row_id': e['row_id'], 'req_id': e['req_id'], 'text': e['text'], 'quote': e['quote'], 'clause_label': e['clause_label'], 'title': e['title'], 'domain': e['domain'], 'tier': e['tier'], 'tier_rank': e['tier_rank'], 'row_revision': e['row_revision'], 'requirement_revision': e['requirement_revision'], 'human_locked': e['human_locked'], 'caliber': e['caliber'], 'constraints': {'models': sorted(_models(e['quote'])), 'quantities': _qitems(e['quote'])}, 'evidence_ids': list(e['ev_ids']), 'vendor_evidence': list(e['ev']), 'current_response': e['current_response'], 'current_flag': e['current_flag'], 'readiness_color': e['readiness_color']} for e in chunk], [{'id': e['id'], 'kind': 'deviation_row', 'row_id': e['row_id'], 'req_id': e['req_id'], 'tier': e['tier'], 'human_locked': e['human_locked']} for e in chunk])
    core, tpl, ins = ({**_base_pkt(domain, run_id, scope, part_id, base_rev, ref, info), 'targets': targets, 'sources': srcs, 'confirmations': info.get('confirmations') or {}}, {'schema': 'tw.result/1', 'kind': domain.kind, 'run': run_id, 'part': part_id, 'epoch': 1, 'skipped': [], 'unread': [], 'origin': {'executor': 'host_agent'}, 'items': [{'target': srcs[0]['id'] if srcs else '', 'flag': 'pending_evidence', 'response': '<具体实质应答>', 'evidence_ids': [], 'gap': '<缺证说明>', 'caliber': 'zero_deviation_draft'}]}, '偏离行包零 API 契约：对 targets 每个 id 在 items 提交恰好一条（target 引用本片 id），不允许 skipped/unread；缺证用 flag=pending_evidence 标红并写明 gap，不得跳过。flag 取 none/positive/negative/pending_evidence；evidence_ids 只能引 sources 中本行 evidence_ids 内的有效 EVD（跨条款/失效/自造必拒）。response 为具体实质应答（禁纯判定词、占位词、内部编号、承诺腔 我方将/我们将）。数值/单位/比较符/型号须与条款及证据一致：none/positive 缺证据在按实际填写口径下拒收，在无偏离底稿口径且无 actual_fill 声明时自动降为 pending_evidence 标红；negative 或证据冲突进入 conflicts_pending_human 单列；human_locked=true 行仅生成建议不覆盖原行。')
    return _pkt_wrap(core, tpl, ins)

def _rows_cross_check(src: dict[str, Any], resp: str, evs: list[dict[str, Any]], flag: str) -> list[str]:
    req_claims = extract_quantity_claims(str(src.get("text") or ""))
    resp_claims = extract_quantity_claims(str(resp or ""))
    ev_text = " ".join(
        f"{e.get('quote') or ''} {e.get('actual') or ''} {e.get('model') or ''}" for e in evs
    )
    ev_claims = extract_quantity_claims(ev_text)
    msgs: list[str] = []

    def _label(claim: dict[str, Any]) -> str:
        metric = str(claim.get("metric_label") or "")
        raw = str(claim.get("display") or claim.get("raw") or "")
        return f"{metric} {raw}".strip() if metric else raw

    def _same_metric(req: dict[str, Any], act: dict[str, Any]) -> bool:
        return not req.get("metric") or act.get("metric") == req.get("metric")

    for rq in req_claims:
        candidates = [ec for ec in ev_claims if _same_metric(rq, ec)]
        if rq.get("metric") and not candidates:
            if ev_claims:
                msgs.append(f"引用证据缺少与要求相同指标（{rq.get('metric_label') or rq['metric']}）的数值依据")
            continue
        if candidates and not any(claim_supported_by_evidence(rq, ec) for ec in candidates):
            ev_disp = "、".join(list(dict.fromkeys(_label(ec) for ec in candidates))[:3])
            msgs.append(f"引用证据数值 {ev_disp} 不满足要求 {_label(rq)}")
        rcands = [rc for rc in resp_claims if _same_metric(rq, rc) and rc.get("family") == rq.get("family")]
        if rq.get("metric") and not rcands:
            if resp_claims:
                msgs.append(f"应答缺少与要求相同指标（{rq.get('metric_label') or rq['metric']}）的数值")
            continue
        if rcands and not any(claim_supported_by_evidence(rq, rc) for rc in rcands):
            msgs.append(f"应答数值 {_label(rcands[0])} 与要求 {_label(rq)} 不符")
    if flag in {"none", "positive"} and evs:
        for rc in resp_claims:
            status, matched = match_claim_to_evidence(rc, ev_claims)
            if status == "supported":
                continue
            if status == "missing_metric":
                msgs.append(f"应答数值 {_label(rc)} 缺少同指标原厂证据支持")
            elif status == "unit_mismatch":
                msgs.append(f"应答数值 {_label(rc)} 与引用证据的量纲或单位不一致")
            else:
                ev_disp = "、".join(list(dict.fromkeys(_label(ev) for ev in matched))[:3])
                msgs.append(f"应答数值 {_label(rc)} 与引用证据数值 {ev_disp} 不一致或证据不足以证明该数值")
    req_m, resp_m = (_models(str(src.get('text') or src.get('quote') or '')), _models(resp))
    ev_m = set().union(*[_models(f"{e.get('quote') or ''} {e.get('model') or ''} {e.get('actual') or ''}") for e in evs]) if evs else set()
    mm_req, mm_ev = (bool(resp_m and req_m and not any(a.strip().casefold() == b.strip().casefold() for a in resp_m for b in req_m)), bool(resp_m and ev_m and not any(a.strip().casefold() == b.strip().casefold() for a in resp_m for b in ev_m)))
    _need(flag in {'none', 'positive'} and (mm_req or mm_ev), '声称无偏离/正偏离时应答型号与条款或证据型号不一致', field='response', details={'conflicts': msgs})
    extra = ([f'应答型号 {sorted(resp_m)} 与条款 {sorted(req_m)} 不一致'] if mm_req else []) + (['应答型号与证据不一致'] if mm_ev else [])
    return list(dict.fromkeys(msgs + extra))

def _rows_check(conn: Any, scope: Any, paths: Any, m: dict[str, Any], meta: dict[str, Any], result: dict[str, Any], raw_bytes: int):
    _need(raw_bytes > int(meta['max_result_bytes']), '结果字节数超过本片上限')
    rec, _ = _four_gate(conn, scope)
    pkt = _read_pkt(paths, scope.lot_id, m['run'], meta['part'])
    _need(pkt.get('input_digest') != meta['input_digest'], '任务包 input_digest 与运行清单不一致')
    smap, expected = ({s['id']: s for s in pkt['sources']}, set(meta['unit_ids']))
    _need(bool((result.get('skipped') or []) or (result.get('unread') or [])) or not isinstance(result.get('skipped') or [], list) or (not isinstance(result.get('unread') or [], list)), 'deviation.rows 必须逐行覆盖本片全部 targets，不允许 skipped/unread（缺证请用 pending_evidence）')
    items = result.get('items')
    _need(not isinstance(items, list), 'result.items 必须为数组')
    live_by_id, base_cal = (_ev_pool(conn, scope)[0], str(m.get('extra', {}).get('caliber') or rec.get('caliber') or 'zero_deviation_draft'))
    n_items, seen = ([], set())
    for it in items:
        _need(not isinstance(it, dict), 'items 元素须为对象')
        tid = str(it.get('target') or it.get('id') or it.get('unit_id') or '')
        _need(tid not in expected or tid in seen, 'target 不属于本片 targets 或重复提交', details={'target': tid})
        seen.add(tid)
        src = smap[tid]
        rid = str(src['req_id'])
        if it.get('row_id') is not None and src.get('row_id') is not None:
            _need(str(it['row_id']) != str(src['row_id']), 'item.row_id 与本片目标行不一致')
        if it.get('req_id') is not None:
            _need(str(it['req_id']) != rid, 'item.req_id 与本片目标条款不一致')
        fraw = str(it.get('flag') or it.get('deviation_flag') or '').strip()
        flag = _FLAGS.get(fraw) or _FLAGS.get(fraw.casefold())
        _need(flag is None, 'flag 仅允许 none/positive/negative/pending_evidence', field='flag')
        ev_ids = it.get('evidence_ids') or []
        _need(not isinstance(ev_ids, list) or any(not isinstance(x, str) for x in ev_ids), 'evidence_ids 必须为字符串数组')
        ev_ids = list(dict.fromkeys(ev_ids))
        allowed_ev = set(src.get('evidence_ids') or [])
        bad_ev = [x for x in ev_ids if x not in allowed_ev or x not in live_by_id or live_by_id[x]['req_id'] != rid]
        _need(bool(bad_ev), 'evidence_ids 含伪造/跨条款/已失效证据，或不在本行允许证据池内', field='evidence_ids', details={'invalid_evidence_ids': bad_ev[:10]})
        raw_resp = str(it.get('response') or '')
        _need(bool(_BAD_TEXT_RE.search(raw_resp)) or any(w in raw_resp for w in ('我方将', '我们将', '将不少于', '将不低于', '我方承诺')), 'response 含内部编号/占位符或承诺口吻（我方将/我们将等）', field='response')
        evs, resp = ([live_by_id[x] for x in ev_ids], _clean_draft_response(raw_resp.strip()))
        _need(len(resp) < 4 or not _is_substantive_deviation_response(resp), 'response 过短或为占位词/纯判定词（须为具体参数或带缺口的实质说明）', field='response')
        gap = _clean_draft_response(str(it.get('gap') or it.get('reason') or '').strip())[:300]
        _need(bool(_BAD_TEXT_RE.search(gap)) or str(it.get('caliber') or base_cal) not in {'zero_deviation_draft', 'actual_fill'}, 'gap 含内部编号或 caliber 非法', field='gap')
        caliber, has_ev = (str(it.get('caliber') or base_cal), bool(evs))
        actual_fill, c_msgs = (caliber == 'actual_fill' or bool(it.get('actual_fill')), _rows_cross_check(src, resp, evs, flag))
        red_reason, pflag = (None, flag)
        if flag in {'none', 'positive'} and c_msgs:
            _need(True, '声称无偏离/正偏离但数值/单位/比较符与条款或证据冲突（若确有冲突请填 negative）', field='flag', details={'conflicts': c_msgs})
        if flag == 'negative':
            c_msgs = c_msgs or ['宿主申报负偏离，待人工裁定']
        elif flag in {'none', 'positive'} and (not has_ev) and actual_fill:
            _need(True, '按实际填写口径（actual_fill）下无有效证据不得填写无偏离/正偏离实配结论，请补证或改 pending_evidence', field='evidence_ids')
        elif not has_ev or flag == 'pending_evidence':
            pflag, red_reason = ('pending_evidence', '无偏离底稿口径缺实证，未认定为本次实配，标红待补证' if flag in {'none', 'positive'} and (not actual_fill) else '缺可复核原厂证据，标红待补证' if not has_ev else '宿主标记待核证据，标红待人工复核')
        anchors, vals = ([{'evidence_id': e['evidence_id'], 'vendor_id': e['vendor_id'], 'file_id': e['file_id'], 'page': e['page'], 'page_ref': e['page_ref']} for e in evs], [str(e['actual']) for e in evs if str(e.get('actual') or '').strip()])
        n_items.append({'unit_id': tid, 'target': tid, 'row_id': src.get('row_id'), 'req_id': rid, 'row_revision': src.get('row_revision'), 'requirement_revision': int(src['requirement_revision']), 'response': resp, 'proposed_flag': pflag, 'host_flag': flag, 'caliber': caliber, 'evidence_ids': ev_ids, 'vendor_anchors': anchors, 'verified_values': vals, 'gap': gap, 'red_reason': red_reason, 'conflict_reasons': c_msgs, 'write': True})
    _need(seen != expected, '提交 target 集合不等于本片 targets（漏行拒收）', details={'missing_targets': sorted(expected - seen)[:20]})
    conflicts = [{'target': x['target'], 'row_id': x['row_id'], 'req_id': x['req_id'], 'reasons': x['conflict_reasons'], 'response': x['response']} for x in n_items if x['proposed_flag'] == 'negative']
    return (n_items, [], [], {'checked_count': len(n_items), 'conflicts': conflicts})

def _rows_publish(paths: Any, conn: Any, scope: Any, actor: Any, m: dict[str, Any], recs: dict[str, dict[str, Any]], *, dry_run: bool, engine: str, operation_key: str, projects_root: Path) -> dict[str, Any]:
    rec, gdom = _four_gate(conn, scope)
    updates, st = ([u for p in m['parts'] for u in recs[p['part']].get('items') or []], WorkbenchRepository.state(conn, scope))
    base_rev = int(st['baseline_revision'])
    if dry_run:
        return {'would_publish': True, 'baseline_revision': base_rev, 'deviation_revision': int(st['deviation_revision']), 'planned_rows': len(updates), 'chapters': []}
    from core.services.core import CoreService
    svc, snaps = (CoreService(projects_root=projects_root).workbench.deviations, (m.get('extra') or {}).get('row_snapshots') or {})
    pub = svc.publish_agent_rows_tx(conn, scope, actor, updates, confirmation_id=str(rec.get('confirmation_id') or '') or None, domain=gdom, expected_baseline=int(m['baseline_revision']), row_snapshots={k: {'row_rev': v.get('row_rev')} for k, v in snaps.items()}, operation_key=operation_key)
    written, locked_sug = (pub['written_rows'], pub['locked_suggestions'])
    red_ids, black_ids, conflicts = ([w['row_id'] for w in written if w['readiness_color'] != 'black_ready'], [w['row_id'] for w in written if w['readiness_color'] == 'black_ready'], [c for p in m['parts'] for c in (recs[p['part']].get('domain_result') or {}).get('conflicts') or []])
    conflicts.extend({'row_id': w['row_id'], 'req_id': w['req_id'], 'reasons': ['负偏离行'], 'response': w.get('response') or ''} for w in written if w['flag'] == 'negative')
    gaps, root = ([{'row_id': w['row_id'], 'req_id': w['req_id'], 'gap': w.get('gap') or ''} for w in written if w['readiness_color'] != 'black_ready'], str(projects_root))
    x_cmd = f'tw --root {root} --json deviation export-xlsx -p {scope.project_id} -l {scope.lot_id} --domain technical --out ./偏离表.xlsx'
    nxt = [{'type': 'export_xlsx', 'reason': '导出偏离主表核对红黑与锁状态', 'command': x_cmd, 'suggested_command': x_cmd}]
    if gaps or locked_sug:
        s_cmd = f'tw --root {root} --json deviation sync-vendors -p {scope.project_id} -l {scope.lot_id} --all'
        nxt.append({'type': 'sync_vendors', 'reason': '补料后同步红行（锁定行不覆盖）', 'command': s_cmd, 'suggested_command': s_cmd})
    return {'baseline_revision': base_rev, 'chapters': [], 'deviation_revision': pub['deviation_revision'], 'generation_mode': 'agent', 'updated_count': pub['updated_count'], 'created_row_ids': pub['created_row_ids'], 'written_rows': written, 'red_row_ids': red_ids, 'black_row_ids': black_ids, 'red_count': len(red_ids), 'black_count': len(black_ids), 'conflicts_pending_human': conflicts, 'conflict_count': len(conflicts), 'locked_suggestions': locked_sug, 'locked_suggestion_count': len(locked_sug), 'gaps_pending_evidence': gaps, 'quality_gate': 'pass', 'llm_invocations_added': 0, 'next_actions': nxt}

def _nkey(text: Any) -> str:
    return re.sub('[\\s|｜★▲#＃:：,，。；;（）()【】\\[\\]]+', '', re.sub('\\b(?:REQ|ROW|EVD|GAP|MOD)-[A-Za-z0-9]+\\b', '', str(text or ''))).casefold()

def _sim(a: str, b: str) -> float:
    ka, kb = (_nkey(a), _nkey(b))
    return SequenceMatcher(None, ka[:300], kb[:300]).ratio() if ka and kb else 0.0

def _vd_rows_from_matrix(rows: list[list[Any]]) -> list[dict[str, Any]]:
    if not rows:
        return []
    h_idx, headers, found = (0, [], False)
    for idx, row in enumerate(rows[:10]):
        cells = [str(c or '').strip() for c in row]
        if sum(1 for c in cells if c) >= 2 and sum(1 for t in ('招标', '要求', '参数', '条款', '偏离', '应答', '响应', '投标') if t in ''.join(cells)) >= 2:
            h_idx, headers, found = (idx, cells, True)
            break

    def col(tokens: tuple[str, ...], ex: tuple[int | None, ...]=()) -> int | None:
        return next((ci for ci, name in enumerate(headers) if ci not in {x for x in ex if x is not None} and name and any(t in name for t in tokens)), None)
    if found:
        t_col = next((x for x in (col(('招标要求', '招标规格', '技术要求', '招标参数', '需求原文', '招标技术')), col(('招标', '要求')), col(('规格', '参数'))) if x is not None), None)
        c_col, b_col = (col(('条款', '章节', '位置', '条目'), (t_col,)), col(('投标规格', '我方应答', '投标响应', '投标应答', '实配', '响应', '应答', '投标'), (t_col,)))
        f_col = col(('偏离结论', '偏离情况', '是否偏离', '偏离说明'), (t_col, c_col, b_col))
    else:
        t_col, c_col, b_col, f_col = (1, 0, 2, 3)

    def cell(r: list[Any], i: int | None) -> str:
        return str(r[i]).strip() if i is not None and 0 <= i < len(r) and (r[i] is not None) else ''
    out: list[dict[str, Any]] = []
    for r_i in range(h_idx + 1 if found else 0, len(rows)):
        r = rows[r_i]
        clause, req_t, resp_t, flag_t = (cell(r, c_col), cell(r, t_col), cell(r, b_col), cell(r, f_col))
        if any(str(c or '').strip() for c in r) and len(_nkey(req_t or clause)) >= 2 and any((clause, req_t, resp_t)):
            out.append({'vendor_row': r_i + 1, 'clause': clause, 'requirement': req_t, 'vendor_response': resp_t, 'vendor_flag': flag_t, 'text': req_t or clause})
    return out

def _vd_parse(fn: str, data: bytes) -> list[dict[str, Any]]:
    try:
        if Path(fn).suffix.lower() == '.xlsx':
            from openpyxl import load_workbook
            wb = load_workbook(io.BytesIO(data), data_only=True, read_only=True)
            try:
                ws = wb.active
                rows = [list(r) for r in ws.iter_rows(values_only=True)] if ws is not None else []
            finally:
                wb.close()
            entries = _vd_rows_from_matrix(rows)
        else:
            from docx import Document
            entries = [e for t in Document(io.BytesIO(data)).tables for e in _vd_rows_from_matrix([[c.text for c in r.cells] for r in t.rows])]
    except Exception as exc:
        raise InvalidInputError('原厂偏离表文件无法解析（支持 .xlsx 或含表格 .docx）', field='file') from exc
    for i, e in enumerate(entries, start=1):
        e['id'] = f'V{i:03d}'
    return entries

def _vd_prepare(fn: str, data: bytes, parts_count: Any, units_per_part: Any, conn: Any, scope: Any, extra_kw: dict[str, Any]):
    srec, vrows = (_scope_gate(conn, scope), _vd_parse(fn, data))
    _need(not vrows, '原厂偏离表未解析到有效数据行', field='file')
    main_rows = [dict(r) for r in conn.execute('SELECT c.row_id, d.req_id, d.response_text, d.body_json, r.clause_label, r.source_quote FROM deviation_current c JOIN deviation_rows_v11 d ON d.project_id=c.project_id AND d.lot_id=c.lot_id AND d.row_id=c.row_id AND d.revision=c.current_revision LEFT JOIN v11_requirements r ON r.project_id=c.project_id AND r.lot_id=c.lot_id AND r.req_id=d.req_id AND r.is_current=1 WHERE c.project_id=? AND c.lot_id=? AND c.is_deleted=0 ORDER BY c.display_order, c.row_id', (scope.project_id, scope.lot_id)).fetchall()]
    pool = [{'row_id': str(r['row_id']), 'req_id': str(r['req_id'] or ''), 'clause_label': str(r['clause_label'] or (json_load(r['body_json'], {}) or {}).get('section_path') or ''), 'requirement_text': str((json_load(r['body_json'], {}) or {}).get('requirement_text') or r['source_quote'] or ''), 'current_response': str(r['response_text'] or ''), 'current_flag': str((json_load(r['body_json'], {}) or {}).get('deviation_flag') or '')} for r in main_rows]
    if not pool:
        pool = [{'row_id': None, 'req_id': str(r['req_id']), 'clause_label': str(r['clause_label'] or ''), 'requirement_text': str(r['source_quote'] or ''), 'current_response': '', 'current_flag': ''} for r in conn.execute('SELECT req_id, clause_label, source_quote FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1 ORDER BY req_id', (scope.project_id, scope.lot_id)).fetchall()]
    for v in vrows:
        probe, scored = (f'{v['requirement']} {v['clause']}', [])
        for c in pool:
            sc = max(_sim(v['requirement'] or v['clause'], c['requirement_text']), _sim(probe, f'{c['clause_label']} {c['requirement_text']}'))
            sc = min(1.0, sc + 0.15) if v['clause'] and _nkey(v['clause']) and (_nkey(v['clause']) in _nkey(c['clause_label'])) else sc
            scored.append((sc, c))
        scored.sort(key=lambda x: (-x[0], str(x[1]['row_id'] or x[1]['req_id'])))
        v['cands'] = [{**c, 'score': round(sc, 4)} for sc, c in scored[:3]]
    return (_pack(vrows, parts_count, units_per_part, 15), {'source_kind': 'reference', 'run_extra': {'vendor_row_count': len(vrows), 'table_kind': srec.get('table_kind')}, 'plan_extra': {'vendor_rows': len(vrows), 'candidate_pool_size': len(pool), 'mode': 'vendor_diff_suggestion_only'}})

def _vd_packet(domain: WorkDomain, run_id: str, scope: Any, part_id: str, base_rev: int, ref: dict[str, Any], chunk: list[dict[str, Any]], info: dict[str, Any]) -> dict[str, Any]:
    targets, srcs = ([{'id': e['id'], 'kind': 'vendor_diff_row', 'vendor_row': e['vendor_row'], 'candidate_row_ids': [c['row_id'] for c in e['cands'] if c.get('row_id')]} for e in chunk], [{'id': e['id'], 'vendor_row': e['vendor_row'], 'text': e['text'], 'clause': e['clause'], 'requirement': e['requirement'], 'vendor_response': e['vendor_response'], 'vendor_flag': e['vendor_flag'], 'candidates': e['cands']} for e in chunk])
    core, f_rid = ({**_base_pkt(domain, run_id, scope, part_id, base_rev, ref, info), 'targets': targets, 'sources': srcs}, srcs[0]['candidates'][0]['row_id'] if srcs and srcs[0]['candidates'] and srcs[0]['candidates'][0]['row_id'] else None)
    tpl, ins = ({'schema': 'tw.result/1', 'kind': domain.kind, 'run': run_id, 'part': part_id, 'epoch': 1, 'items': [{'target': srcs[0]['id'] if srcs else '', 'row_id': f_rid, 'relation': 'partial', 'proposed_response': '<差异后建议应答>', 'deviation_flag': 'pending_evidence', 'reason': '<差异依据>'}], 'skipped': [], 'unread': [], 'origin': {'executor': 'host_agent'}}, '原厂偏离表差异任务包：对每个 target 输出 items[{target,row_id,relation,proposed_response,deviation_flag,reason}]，或放 skipped({unit_id,reason})；unread 不支持。relation 取 match(一致)/partial(部分差异)/conflict(数值或口径冲突)/new(主表无对应新增建议)/unmatched(无法匹配)；match/partial/conflict 的 row_id 必须取自本行 candidates 中的主表 row_id（req_id 自动绑定候选行，禁止自造/跨包 row_id）；new/unmatched 的 row_id 可为 null 或候选 row_id。reason 必填≥2字，proposed_response 为建议应答。本任务只产差异建议，绝不直接改偏离主表；人工确认后请用 deviation import-edited 回灌上锁。')
    return _pkt_wrap(core, tpl, ins)

def _vd_check(conn: Any, scope: Any, paths: Any, m: dict[str, Any], meta: dict[str, Any], result: dict[str, Any], raw_bytes: int):
    _need(raw_bytes > int(meta['max_result_bytes']), '结果字节数超过本片上限')
    _scope_gate(conn, scope)
    pkt = _read_pkt(paths, scope.lot_id, m['run'], meta['part'])
    _need(pkt.get('input_digest') != meta['input_digest'], '任务包 input_digest 与运行清单不一致')
    smap, expected = ({s['id']: s for s in pkt['sources']}, set(meta['unit_ids']))
    items = result.get('items')
    _need(not isinstance(items, list), 'result.items 必须为数组')
    n_items, sugs, seen = ([], [], set())
    def_flags = {'match': 'none', 'partial': 'pending_evidence', 'conflict': 'negative', 'new': 'pending_evidence', 'unmatched': 'pending_evidence'}
    for it in items:
        _need(not isinstance(it, dict), 'items 元素须为对象')
        tid = str(it.get('target') or it.get('unit_id') or it.get('id') or '')
        _need(tid not in expected or tid in seen, 'target 不属于本片或重复提交', details={'target': tid})
        seen.add(tid)
        src, rr = (smap[tid], _RELATIONS.get(str(it.get('relation') or '').strip()) or _RELATIONS.get(str(it.get('relation') or '').strip().casefold()))
        _need(rr is None, 'relation 仅允许 match/partial/conflict/new/unmatched', field='relation')
        cand_ids, row_id = ({str(c['row_id']): c for c in src.get('candidates') or [] if c.get('row_id')}, it.get('row_id'))
        row_id = None if isinstance(row_id, str) and row_id.strip().casefold() in {'', 'null', 'none'} else str(row_id) if row_id is not None else None
        if rr in {'match', 'partial', 'conflict'}:
            _need(row_id not in cand_ids, f'{rr} 关系的 row_id 必须选自本片 candidates 的主表 row_id', field='row_id', details={'row_id': row_id})
        _need(row_id is not None and row_id not in cand_ids, 'row_id 不在本片候选池内（拒绝自造/跨包 row_id）', field='row_id', details={'row_id': row_id})
        cand = cand_ids.get(row_id) if row_id is not None else None
        req_id = str(cand['req_id']) if cand else str(it['req_id']).strip() if it.get('req_id') and rr == 'new' else None
        if it.get('req_id') and cand:
            _need(str(it['req_id']) != str(cand['req_id']), 'item.req_id 与所选候选行 req_id 不一致', field='req_id')
        if req_id:
            _need(conn.execute('SELECT 1 FROM v11_requirements WHERE project_id=? AND lot_id=? AND req_id=? AND is_current=1', (scope.project_id, scope.lot_id, req_id)).fetchone() is None, 'req_id 不是当前标包有效条款', field='req_id', details={'req_id': req_id})
        pr = _clean_draft_response(str(it.get('proposed_response') or it.get('response') or src.get('vendor_response') or ''))
        if rr != 'unmatched':
            _need(len(pr) < 4 or not _is_substantive_deviation_response(pr) or bool(_BAD_TEXT_RE.search(pr)), 'proposed_response 过短/为占位词/含内部编号', field='proposed_response')
        fraw = it.get('deviation_flag') or it.get('flag')
        fl = _FLAGS.get(str(fraw).strip()) or _FLAGS.get(str(fraw).strip().casefold()) if fraw else def_flags[rr]
        _need(fl is None, 'deviation_flag 仅允许 none/positive/negative/pending_evidence', field='deviation_flag')
        reason = str(it.get('reason') or '').strip()
        _need(len(reason) < 2 or bool(_BAD_TEXT_RE.search(reason)), 'reason 必填（>=2字）且不含内部编号/占位符', field='reason')
        sug = {'target': tid, 'vendor_row': src['vendor_row'], 'vendor_clause': src.get('clause') or '', 'vendor_requirement': src.get('requirement') or '', 'vendor_response': src.get('vendor_response') or '', 'row_id': row_id, 'req_id': req_id, 'relation': rr, 'proposed_response': pr, 'deviation_flag': fl, 'reason': reason[:300]}
        n_items.append({'unit_id': tid, **sug})
        sugs.append(sug)
    n_sk, n_un = _sk_un(result, expected, seen, 'deviation.vendor_diff 不支持 unread（不适用行放 skipped 注明原因）')
    return (n_items, n_sk, n_un, {'suggestions': sugs})

def _vd_publish(paths: Any, conn: Any, scope: Any, actor: Any, m: dict[str, Any], recs: dict[str, dict[str, Any]], *, dry_run: bool, engine: str, operation_key: str, projects_root: Path) -> dict[str, Any]:
    _scope_gate(conn, scope)
    st = WorkbenchRepository.state(conn, scope)
    base_rev, dev_rev = (int(st['baseline_revision']), int(st['deviation_revision']))
    sugs = [s for p in m['parts'] for s in (recs[p['part']].get('domain_result') or {}).get('suggestions') or []]
    if dry_run:
        return {'would_publish': True, 'baseline_revision': base_rev, 'suggestion_count': len(sugs), 'applied': False, 'chapters': []}
    i_cmd = f'tw --root {projects_root} --json deviation import-edited -p {scope.project_id} -l {scope.lot_id} --file <手改确认后的偏离表.xlsx>'
    nxt = [{'type': 'import_edited', 'actor': 'human', 'reason': '差异建议不自动写主表；人工确认并编辑 Excel 后用 import-edited 回灌上锁', 'command': i_cmd, 'suggested_command': i_cmd}]
    return {'baseline_revision': base_rev, 'chapters': [], 'deviation_revision': dev_rev, 'generation_mode': 'agent', 'applied': False, 'requires_import_edited': True, 'suggestion_count': len(sugs), 'diff_suggestions': sugs, 'by_relation': {r: sum(1 for s in sugs if s['relation'] == r) for r in ('match', 'partial', 'conflict', 'new', 'unmatched')}, 'quality_gate': 'pass', 'llm_invocations_added': 0, 'next_actions': nxt}

def _p2p_prepare(fn: str, data: bytes, parts_count: Any, units_per_part: Any, conn: Any, scope: Any, extra_kw: dict[str, Any]):
    _scope_gate(conn, scope)
    _need(not data, 'deviation.p2p 需提供非空的 --file 原章 docx', field='file')
    try:
        lay = inspect_p2p_layout(data)
    except InvalidInputError:
        raise
    except Exception as exc:
        raise InvalidInputError('点对点原章不是可解析的 docx 文件', field='file') from exc
    force, entries = (any(_P2P_FORCE_RE.search(str(r['source_quote'] or '')) for r in conn.execute('SELECT source_quote FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1', (scope.project_id, scope.lot_id)).fetchall()), [{'id': f'PAR-{p['paragraph_index']:03d}', 'kind': 'paragraph', 'paragraph_index': p['paragraph_index'], 'occurrence_of_text': p['occurrence_of_text'], 'text': p['text']} for p in lay['paragraphs'] if not p['blank']])
    entries += [{'id': f'TBL-{t['index']:03d}-R{r['row_index']:03d}', 'kind': 'table_row', 'table_index': t['index'], 'row_index': r['row_index'], 'row_label': r['row_label'], 'text': r['text']} for t in lay['tables'] for r in t['rows']]
    _need(not entries, '原章 docx 无可应答的正文段落或表格行', field='file')
    run_extra = {'force_row_by_row': force, 'paragraphs': sum(1 for p in lay['paragraphs'] if not p['blank']), 'data_rows': sum(len(t['data_rows']) for t in lay['tables'])}
    return (_pack(entries, parts_count, units_per_part, 30), {'source_kind': 'reference', 'run_extra': run_extra, 'plan_extra': {'force_row_by_row': force, 'paragraph_target_count': run_extra['paragraphs'], 'table_row_target_count': run_extra['data_rows'], 'table_count': len(lay['tables'])}})

def _p2p_packet(domain: WorkDomain, run_id: str, scope: Any, part_id: str, base_rev: int, ref: dict[str, Any], chunk: list[dict[str, Any]], info: dict[str, Any]) -> dict[str, Any]:
    tkeys = ('id', 'kind', 'paragraph_index', 'occurrence_of_text', 'table_index', 'row_index', 'row_label')
    targets, srcs, f_force = ([{k: e[k] for k in tkeys if e.get(k) is not None} for e in chunk], [{k: e[k] for k in (*tkeys, 'text') if e.get(k) is not None} for e in chunk], bool((info.get('run_extra') or {}).get('force_row_by_row')))
    core = {**_base_pkt(domain, run_id, scope, part_id, base_rev, ref, info), 'force_row_by_row': f_force, 'targets': targets, 'sources': srcs}
    p0, r0 = (next((s for s in srcs if s['kind'] == 'paragraph'), None), next((s for s in srcs if s['kind'] == 'table_row'), None))
    ex_items = ([{'target': p0['id'], 'response': '<最小必要改字应答>'}] if p0 else []) + ([{'target': r0['id'], 'response': '<该行最小必要改字应答>'}] if r0 else [])
    tpl, ins = ({'schema': 'tw.result/1', 'kind': domain.kind, 'run': run_id, 'part': part_id, 'epoch': 1, 'items': ex_items or [{'target': '', 'response': ''}], 'skipped': [], 'unread': [], 'table_mode': 'row_by_row', 'origin': {'executor': 'host_agent'}}, f'点对点最小必要改字任务包：对 targets 每个 id 在 items 提交 {{target, response, ...}}，不答的放 skipped({{unit_id,reason}})，不支持 unread。段落项可选 occurrence（同原句第几次出现，1 起整数，重复原句必须带 occurrence 或 paragraph_index 消歧）或 paragraph_index/context 或 match 子句；省略时按目标原句匹配，多命中列 unmatched(reason=ambiguous)。表行项按目标 table_index/row_index（或显式 row 令牌）逐行写入，可选顶层 table_mode(row_by_row/table_end，默认 row_by_row)、table_responses({{表序:表末应答}})、row_coverage({{表序:[行令牌...]}}) 与 out_name(纯 .docx 文件名)。本标包招标强制逐行 force_row_by_row={f_force}：为 true 时 table_mode=table_end 必抛冲突退出码 6。未定位/未覆盖在 finish 的 unmatched/uncovered_rows 明列且 quality_gate=warn（退出 5）。')
    return _pkt_wrap(core, tpl, ins)

def _p2p_cfg(items: list[dict[str, Any]], opts: dict[str, Any], mode: str, force: bool) -> dict[str, Any]:
    paragraphs = []
    for it in items:
        if it['kind'] == 'paragraph':
            paragraphs.append({'match': str(it.get('match') or it['text']).strip(), 'response': it['response'], **{k: it[k] for k in ('occurrence', 'paragraph_index', 'context') if it.get(k) is not None}})
    t_groups, t_resp_it, cov_it = ({}, {}, {})
    for it in items:
        if it['kind'] != 'paragraph':
            ti = int(it['table_index'])
            t_groups.setdefault(ti, []).append({'row': it.get('row') if it.get('row') is not None else it['row_index'], 'response': it['response']})
            if it.get('table_response') and ti not in t_resp_it:
                t_resp_it[ti] = str(it['table_response'])
            if isinstance(it.get('row_coverage'), list):
                cov_it[ti] = list(it['row_coverage'])
    t_resps, cov_opt, tables = ({str(k): v for k, v in (opts.get('table_responses') or {}).items()} if isinstance(opts.get('table_responses') or {}, dict) else {}, {str(k): v for k, v in (opts.get('row_coverage') or {}).items()} if isinstance(opts.get('row_coverage') or {}, dict) else {}, [])
    for ti in sorted(t_groups):
        spec: dict[str, Any] = {'index': ti, 'row_coverage': list(cov_opt.get(str(ti), cov_it.get(ti, [r['row'] for r in t_groups[ti]])) or []), 'rows': t_groups[ti]}
        tresp = str(t_resps.get(str(ti)) or t_resp_it.get(ti) or '').strip()
        if tresp:
            spec['response'] = tresp
        tables.append(spec)
    for k, v in t_resps.items():
        ki = int(k) if str(k).lstrip('-').isdigit() else k
        if not isinstance(ki, int) or ki not in t_groups:
            spec = {'index': ki, 'response': str(v or '')}
            if isinstance(cov_opt.get(str(k)), list):
                spec['row_coverage'] = list(cov_opt[str(k)])
            tables.append(spec)
    return {'paragraphs': paragraphs, 'tables': tables, 'table_mode': mode, 'force_row_by_row': force}

def _p2p_check(conn: Any, scope: Any, paths: Any, m: dict[str, Any], meta: dict[str, Any], result: dict[str, Any], raw_bytes: int):
    _need(raw_bytes > int(meta['max_result_bytes']), '结果字节数超过本片上限')
    _scope_gate(conn, scope)
    pkt = _read_pkt(paths, scope.lot_id, m['run'], meta['part'])
    _need(pkt.get('input_digest') != meta['input_digest'], '任务包 input_digest 与运行清单不一致')
    tmap, smap, expected = ({t['id']: t for t in pkt['targets']}, {s['id']: s for s in pkt['sources']}, set(meta['unit_ids']))
    items = result.get('items')
    _need(not isinstance(items, list), 'result.items 必须为数组')
    mode, brole = (result.get('table_mode'), result.get('bidder_role'))
    _need(mode is not None and mode not in {'row_by_row', 'table_end'}, 'table_mode 仅支持 row_by_row / table_end', field='table_mode')
    _need(brole is not None and brole not in {'bidder', 'tenderer'}, 'bidder_role 仅支持 bidder / tenderer', field='bidder_role')
    t_resps, cov_res = (result.get('table_responses') or {}, result.get('row_coverage') or {})
    _need(not isinstance(t_resps, dict) or not isinstance(cov_res, dict), 'table_responses 与 row_coverage 须为对象（表序为键）')
    n_items, seen = ([], set())
    for it in items:
        _need(not isinstance(it, dict), 'items 元素须为对象')
        tid = str(it.get('target') or it.get('unit_id') or it.get('id') or '')
        _need(tid not in expected or tid in seen, 'target 不属于本片或重复提交', details={'target': tid})
        seen.add(tid)
        tgt, resp = (tmap[tid], str(it.get('response') or '').strip())
        _need(len(resp) < 2 or bool(_BAD_TEXT_RE.search(resp)), 'p2p response 不能为空且不得含内部编号/占位符', field='response')
        if it.get('occurrence') is not None:
            occ = it['occurrence']
            _need(not isinstance(occ, int) or isinstance(occ, bool) or occ < 1, 'occurrence 必须为 >=1 的整数（1 起序号）', field='occurrence')
        if it.get('paragraph_index') is not None:
            pi = it['paragraph_index']
            _need(not isinstance(pi, int) or isinstance(pi, bool) or pi < 0, 'paragraph_index 必须为 >=0 的整数', field='paragraph_index')
        ni = {'unit_id': tid, 'target': tid, 'kind': tgt['kind'], 'text': str(smap[tid].get('text') or ''), 'response': resp}
        if tgt['kind'] == 'table_row':
            ni['table_index'], ni['row_index'] = (int(tgt['table_index']), int(tgt['row_index']))
        for k in ('match', 'occurrence', 'paragraph_index', 'context', 'row', 'row_coverage', 'table_response'):
            if it.get(k) is not None:
                ni[k] = it[k]
        n_items.append(ni)
    n_sk, n_un = _sk_un(result, expected, seen, 'deviation.p2p 不支持 unread（不答目标放 skipped）')
    opts, f_mode = ({'table_mode': mode, 'table_responses': t_resps, 'row_coverage': cov_res, 'force_row_by_row': bool(result.get('force_row_by_row')), 'bidder_role': brole, 'out_name': result.get('out_name')}, mode or 'row_by_row')
    force = bool((m.get('extra') or {}).get('force_row_by_row')) or bool(opts['force_row_by_row'])
    plan = plan_p2p_answers(_src_bytes(paths, scope.lot_id, m), _p2p_cfg(n_items, opts, f_mode, force), table_mode=f_mode, force_row_by_row=force)
    return (n_items, n_sk, n_un, {'opts': opts, 'part_plan': {'matched': plan['matched'], 'unmatched_count': len(plan['unmatched']), 'uncovered_count': len(plan['uncovered_rows'])}})

def _p2p_publish(paths: Any, conn: Any, scope: Any, actor: Any, m: dict[str, Any], recs: dict[str, dict[str, Any]], *, dry_run: bool, engine: str, operation_key: str, projects_root: Path) -> dict[str, Any]:
    scope_rec, m_extra, all_opts = (_scope_gate(conn, scope), m.get('extra') or {}, [(recs[p['part']].get('domain_result') or {}).get('opts') or {} for p in m['parts']])
    modes = {str(o['table_mode']) for o in all_opts if o.get('table_mode')}
    _need(len(modes) > 1, '不同分片指定了冲突的 table_mode', details={'table_modes': sorted(modes)})
    mode, force = (next(iter(modes), 'row_by_row'), bool(m_extra.get('force_row_by_row')) or any(bool(o.get('force_row_by_row')) for o in all_opts))
    if force and mode == 'table_end':
        raise P2PConflictError('招标强制逐行（force_row_by_row）与表末汇答 table_mode=table_end 冲突，禁止表末汇答', details={'table_mode': mode, 'force_row_by_row': True, 'conflict': 'force_row_by_row_vs_table_end'})
    t_resps, cov_m = ({}, {})
    for o in all_opts:
        t_resps.update({str(k): v for k, v in (o.get('table_responses') or {}).items()})
        for k, v in (o.get('row_coverage') or {}).items():
            if isinstance(v, list):
                cov_m.setdefault(str(k), [])
                for tok in v:
                    if tok not in cov_m[str(k)]:
                        cov_m[str(k)].append(tok)
    cfg, src_bytes = (_p2p_cfg([it for p in m['parts'] for it in recs[p['part']].get('items') or []], {'table_responses': t_resps, 'row_coverage': cov_m}, mode, force), _src_bytes(paths, scope.lot_id, m))
    plan, base_rev = (plan_p2p_answers(src_bytes, cfg, table_mode=mode, force_row_by_row=force), int(WorkbenchRepository.state(conn, scope)['baseline_revision']))
    if dry_run:
        return {'would_publish': True, 'baseline_revision': base_rev, 'matched': plan['matched'], 'unmatched': plan['unmatched'], 'uncovered_rows': plan['uncovered_rows'], 'quality_gate': plan['quality_gate'], 'chapters': []}
    out_name = next((str(o['out_name']) for o in all_opts if o.get('out_name')), f'p2p-{m['run'].lower()}.docx')
    _need(PurePosixPath(out_name).name != out_name or not out_name.endswith('.docx') or '..' in out_name or (chr(92) in out_name) or out_name.startswith('.') or (len(out_name) > 120), 'out_name 须为简单 .docx 文件名（不含路径/隐藏前缀）', field='out_name')
    brole = next((str(o['bidder_role']) for o in all_opts if o.get('bidder_role')), 'bidder')
    with tempfile.TemporaryDirectory(prefix='tw-p2p-') as td:
        src_p, out_p = (Path(td) / 'source.docx', Path(td) / out_name)
        src_p.write_bytes(src_bytes)
        export_chapter_p2p(source_docx=src_p, responses={**cfg, 'scope': scope_rec.get('scope') or 'all'}, out=out_p, bidder_role=brole, table_mode=mode, force_row_by_row=force, scope=scope, actor=actor, confirmation_id=str(scope_rec.get('confirmation_id') or ''), confirmed_scope_items=list(scope_rec.get('scope_items') or ['all']), formal=False)
        out_bytes = out_p.read_bytes()
    out_path, sha_hex, qg = (_dump(paths, scope.lot_id, ['agent_work', m['run'], out_name], out_bytes), hashlib.sha256(out_bytes).hexdigest(), plan['quality_gate'])
    nxt = [{'type': 'p2p_fix_gap', 'reason': '补 occurrence/paragraph_index 或补表行应答后重跑，消除未定位/未覆盖', 'unmatched_count': len(plan['unmatched']), 'uncovered_count': len(plan['uncovered_rows'])}] if qg == 'warn' else [{'type': 'read_back', 'reason': '点对点 Word 已生成，可回读核对原句定位与逐行应答', 'path': out_path}]
    return {'baseline_revision': base_rev, 'chapters': [], 'generation_mode': 'agent', 'out_path': out_path, 'out': out_path, 'relative_path': f'02_work/{scope.lot_id}/agent_work/{m['run']}/{out_name}', 'sha256': sha_hex, 'size_bytes': len(out_bytes), 'matched': plan['matched'], 'matched_paragraphs': plan['matched_paragraphs'], 'unmatched': plan['unmatched'], 'unmatched_count': len(plan['unmatched']), 'invalid_row_tokens': plan['invalid_row_tokens'], 'uncovered_rows': plan['uncovered_rows'], 'uncovered_tables': plan['uncovered_tables'], 'row_mapping': plan['row_mapping'], 'table_mode': mode, 'force_row_by_row': force, 'bidder_role': brole, 'quality_gate': qg, 'llm_invocations_added': 0, 'next_actions': nxt}
register_work_domain(WorkDomain('deviation.rows', 'deviation.rows/1', dict, source_optional=True, prepare_hook=_rows_prepare, packet_hook=_rows_packet, check_part=_rows_check, publish_domain=_rows_publish))
register_work_domain(WorkDomain('deviation.vendor_diff', 'deviation.vendor_diff/1', dict, prepare_hook=_vd_prepare, packet_hook=_vd_packet, check_part=_vd_check, publish_domain=_vd_publish))
register_work_domain(WorkDomain('deviation.p2p', 'deviation.p2p/1', dict, prepare_hook=_p2p_prepare, packet_hook=_p2p_packet, check_part=_p2p_check, publish_domain=_p2p_publish))
