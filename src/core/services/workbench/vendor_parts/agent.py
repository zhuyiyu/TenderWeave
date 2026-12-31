"""Zero-API agent domain handlers for Module B: vendors.match and vendors.verify."""
from __future__ import annotations
import hashlib
import re
import sqlite3
from pathlib import Path
from typing import Any
from core.contracts.workbench_documents import VENDOR_KIND_VALUES, normalize_vendor_kind
from core.errors import InvalidInputError, InvalidStateError
from core.grounding.anchor_verifier import compact
from core.services.context_assembly import load_registered_source_bytes
from core.services.parser import SourceParser
from core.services.workbench.agent_work import WorkDomain, register_work_domain
from core.services.workbench.deviation import confirmation as cfm
from core.services.workbench.deviation.calibration import check_cert_expiry
from core.services.workbench.repository import StaleRevisionError, WorkbenchRepository, digest, iso, json_dump, json_load
from core.services.workbench.vendor_materials_ops import _bconf, _code_eq, _lot_nums, _pcodes
from core.services.workbench.vendor_reconcile import _claims, _features
from core.storage.db import ProjectPaths
from core.storage.worldirs import read_work_nested_bytes
NINE_DIMS = ('资格', '产品', '配置', '偏离', '授权', '维保', '实施', '人员业绩', '报价配合')
_AUTH_MK = next(k for k in VENDOR_KIND_VALUES if 'auth' in k)
_MK_MAP = {k: k for k in VENDOR_KIND_VALUES}
_MK_MAP.update({'彩页': 'brochure', '参数表': 'parameter_table', '规格书': 'parameter_table', '检测报告': 'test_report', '测试报告': 'test_report', '资质': 'qualification_cert', '承诺函': 'vendor_service_commitment', '服务承诺': 'vendor_service_commitment', 'bom': 'bom_config', '配置单': 'bom_config', '偏离表': 'deviation_table', '其他': 'other', 'authorization': _AUTH_MK, '授权': _AUTH_MK, '授权函': _AUTH_MK, '授权书': _AUTH_MK, '原厂授权': _AUTH_MK})
_DIM_ALIAS = {'资格': '资格', '资质': '资格', 'qualification': '资格', '产品': '产品', '选型': '产品', 'product': '产品', '配置': '配置', '配置清单': '配置', 'config': '配置', '偏离': '偏离', '偏离表': '偏离', 'deviation': '偏离', '授权': '授权', '原厂授权': '授权', 'authorization': '授权', '维保': '维保', '售后': '维保', '质保': '维保', 'warranty': '维保', '实施': '实施', '实施方案': '实施', 'implementation': '实施', '人员业绩': '人员业绩', '人员': '人员业绩', '业绩': '人员业绩', 'personnel': '人员业绩', '报价配合': '报价配合', '报价': '报价配合', 'quote': '报价配合'}
_VERDICTS = {'satisfied': 'satisfied', '满足': 'satisfied', '符合': 'satisfied', 'conflict': 'conflict', '冲突': 'conflict', 'unsatisfied': 'unsatisfied', '不满足': 'unsatisfied', '偏离': 'unsatisfied', 'undetermined': 'undetermined', '待核': 'undetermined'}
_V_SCOPES = {'actual_configured': 'actual_configured', '实配': 'actual_configured', 'max_supported': 'max_supported', '系列上限': 'max_supported', 'measured_test': 'measured_test', 'optional': 'optional', '选配': 'optional'}
_VF_COLS = ('project_id', 'lot_id', 'vendor_id', 'file_id', 'batch_id', 'revision', 'display_name', 'source_doc_id', 'source_sha256', 'material_kind', 'requirement_ids_json', 'state', 'risks_json', 'risk_summary', 'return_reason', 'replaces_file_id', 'preview_id', 'error_json', 'operator', 'approver', 'created_at', 'verification_json', 'needs_manual_visual_review', 'verified_facts_json', 'visual_json', 'org_id')
_VF_DEF = {'return_reason': None, 'preview_id': None, 'error_json': None, 'approver': None, 'visual_json': None, 'verification_json': None, 'requirement_ids_json': '[]', 'risks_json': '[]', 'verified_facts_json': '[]', 'needs_manual_visual_review': 0, 'org_id': 'default'}
_LATEST_VF = "FROM vendor_files_v11 vf WHERE vf.project_id=? AND vf.lot_id=? AND vf.state!='superseded' AND vf.revision=(SELECT MAX(r.revision) FROM vendor_files_v11 r WHERE r.project_id=vf.project_id AND r.lot_id=vf.lot_id AND r.file_id=vf.file_id)"
def _need(bad: Any, msg: str, field: str | None=None, details: dict[str, Any] | None=None) -> None:
    if bad:
        raise InvalidInputError(msg, field=field, details=details)
def _ckpt(paths: Any) -> None:
    try:
        with sqlite3.connect(str(paths.project_db), timeout=5.0) as c:
            c.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    except sqlite3.Error:
        pass
def _insert_vf(conn: Any, row: dict[str, Any]) -> None:
    full = {**_VF_DEF, **row}
    conn.execute(f'INSERT INTO vendor_files_v11({','.join(_VF_COLS)}) VALUES({','.join('?' for _ in _VF_COLS)})', tuple(full.get(c) for c in _VF_COLS))
def _clean_txt(raw: Any) -> str:
    return '\n'.join(ln for ln in str(raw or '').splitlines() if not ln.strip().startswith('[EMBEDDED_IMAGE ')).strip()
def _scan_unit(u: Any) -> bool:
    meta, raw = u.meta or {}, str(getattr(u, "raw_text", "") or "")
    return bool(meta.get("needs_ocr") or meta.get("block_type") == "scanned_page" or (meta.get("embedded_images") and meta.get("block_type") != "table" and not _clean_txt(raw)) or "[[SCANNED_PAGE]]" in raw)
def _norm_dim(v: Any) -> str:
    s = str(v or '').strip()
    d = _DIM_ALIAS.get(s) or _DIM_ALIAS.get(s.casefold())
    _need(d is None, f'dimension 须为九维之一（{'、'.join(NINE_DIMS)}），收到: {s}', field='dimension')
    return str(d)
def _sug_dim(text: str) -> str:
    for pat, dim in (('授权', '授权'), ('维保|质保|售后', '维保'), ('实施|交付|部署|安装', '实施'), ('人员|业绩|案例', '人员业绩'), ('报价|分项|价格|费率', '报价配合'), ('偏离', '偏离'), ('资质|认证|资格', '资格'), ('配置|端口|实配|BOM', '配置')):
        if re.search(pat, text, re.I):
            return dim
    return '产品'
def _norm_mk(v: Any) -> str:
    s = str(v or '').strip()
    mk = _MK_MAP.get(s) or _MK_MAP.get(s.casefold())
    _need(mk is None, f'material_kind 不合法或无法识别: {v}', field='material_kind')
    return str(normalize_vendor_kind(mk, allow_none=False) or 'other')
def _slist(v: Any, field: str) -> list[str]:
    if v is None:
        return []
    if isinstance(v, str):
        v = [v] if v.strip() else []
    _need(not isinstance(v, list), f'{field} 须为字符串数组', field=field)
    _need(any(not isinstance(x, str) or not x.strip() for x in v), f'{field} 元素须为非空字符串', field=field)
    return list(dict.fromkeys(x.strip()[:200] for x in v))
def _sk_list(raw: Any, allowed: set[str]) -> list[dict[str, str]]:
    _need(not isinstance(raw, list), 'skipped 必须为数组')
    out, seen = ([], set())
    for s in raw:
        _need(not isinstance(s, dict) or set(s) != {'unit_id', 'reason'}, 'skipped 元素须严格为 {unit_id, reason}')
        uid, rs = (s.get('unit_id') if isinstance(s, dict) else None, s.get('reason') if isinstance(s, dict) and isinstance(s.get('reason'), str) else '')
        _need(not isinstance(uid, str) or uid not in allowed or uid in seen or (len(rs.strip()) < 2), 'skipped 含越界/重复 unit_id 或 reason 不足2字')
        seen.add(uid)
        out.append({'unit_id': uid, 'reason': rs.strip()[:300]})
    return out
def _un_list(raw: Any, allowed: set[str]) -> list[str]:
    _need(not isinstance(raw, list), 'unread 必须为数组')
    out = [item if isinstance(item, str) else item.get('unit_id') if isinstance(item, dict) else None for item in raw]
    _need(any(not isinstance(u, str) or u not in allowed or out.count(u) > 1 for u in out), 'unread 含非字符串/越界/重复 unit_id')
    return out
def _cmp_ok(op: str, av: float, bv: float) -> bool:
    return op == '>=' and av >= bv or (op == '<=' and av <= bv) or (op == '>' and av > bv) or (op == '<' and av < bv) or (op == '==' and abs(av - bv) <= max(1e-06, abs(bv) * 1e-06))
def _read_pkt(paths: ProjectPaths, lot: str, run: str, part: str) -> dict[str, Any]:
    raw = read_work_nested_bytes(paths, lot, ['agent_work', run, 'packets', f'{part}.json'])
    if raw is None:
        raise InvalidStateError('任务包文件缺失，无法校验', details={'part': part})
    return json_load(raw.decode('utf-8'), {})
def _base_pkt(domain: WorkDomain, run_id: str, scope: Any, part_id: str, base_rev: int, ref: dict, info: dict) -> dict[str, Any]:
    return {'schema': 'tw.work/1', 'kind': domain.kind, 'run': run_id, 'part': part_id, 'epoch': 1, 'scope': {'org': 'default', 'project': scope.project_id, 'lot': scope.lot_id}, 'revisions': {'baseline': base_rev, 'source_version': int(ref['version']), 'assignment': int((info.get('run_extra') or {}).get('assignment_revision') or 0)}, 'source_ref': {k: ref[k] for k in ('source_doc_id', 'version', 'sha256', 'origin_label')}, 'context_only': [], 'limits': {'max_result_bytes': 2097152, 'max_items': 2000}, 'output_schema': domain.output_schema}
def _pkt_wrap(core: dict[str, Any], tpl: dict[str, Any], ins: str) -> dict[str, Any]:
    in_d = 'sha256:' + digest(core)
    return {**core, 'input_digest': in_d, 'result_template': {**tpl, 'input_digest': in_d}, 'instructions_zh': ins}
def _pack_ids(entries: list[dict[str, Any]], parts_count: Any, units_per_part: Any, default_step: int) -> list[list[dict[str, Any]]]:
    n = len(entries)
    _need(n == 0, '没有可派发的目标内容（条款或已登记回稿为空）')
    k = min(max(1, int(parts_count)), n) if parts_count else 0
    step = max(1, min(200, int(units_per_part or default_step)))
    groups = [entries[i * n // k:(i + 1) * n // k] for i in range(k)] if k else [entries[i:i + step] for i in range(0, n, step)]
    return [[{**e, 'id': f'U{i:03d}'} for i, e in enumerate(g, start=1)] for g in groups if g]
def lot_context(conn: Any, scope: Any) -> dict[str, Any]:
    pid, lid = (scope.project_id, scope.lot_id)
    st, lot, prof = (conn.execute(q, (pid, lid)).fetchone() for q in ('SELECT * FROM lot_workbench_state WHERE project_id=? AND lot_id=?', 'SELECT name FROM lots WHERE project_id=? AND lot_id=?', 'SELECT * FROM project_bidder_profiles WHERE project_id=? AND lot_id=?'))
    extra = json_load(prof['extra_json'], {}) if prof is not None else {}
    extra = extra if isinstance(extra, dict) else {}
    lot_name = str(lot['name'] or '') if lot else ''
    proc_txt = '\n'.join(str(r[0] or '') for r in conn.execute("SELECT su.raw_text FROM source_units su JOIN sources s ON s.project_id=su.project_id AND s.lot_id=su.lot_id AND s.source_doc_id=su.source_doc_id WHERE s.project_id=? AND s.lot_id=? AND s.source_kind='procurement'", (pid, lid)).fetchall())
    tl = conn.execute('SELECT manual_json, extracted_bid_deadline FROM tender_timelines WHERE project_id=? AND lot_id=? ORDER BY baseline_revision DESC LIMIT 1', (pid, lid)).fetchone()
    dlv = (json_load(tl['manual_json'], {}) or {}).get('bid_deadline') if tl else None
    dls = str(dlv.get('value') if isinstance(dlv, dict) else dlv or '') if dlv else ''
    dl = str((prof['bid_deadline_iso'] if prof is not None else '') or dls or (tl['extracted_bid_deadline'] if tl else '') or '')[:10]
    md = re.search('投标截止[^\\n0-9]{0,12}(20\\d{2})\\s*年\\s*(\\d{1,2})\\s*月\\s*(\\d{1,2})\\s*日', proc_txt)
    if not dl and md:
        dl = f'{md.group(1)}-{int(md.group(2)):02d}-{int(md.group(3)):02d}'
    pcodes = _pcodes(proc_txt)
    bidder, brand = (str((prof['bidder_name'] if prof is not None else '') or extra.get('bidder_name') or ''), str(extra.get('brand') or extra.get('vendor_brand') or ''))
    for er in conn.execute("SELECT ext_json FROM sources WHERE project_id=? AND lot_id=? AND source_kind='response' ORDER BY created_at DESC LIMIT 50", (pid, lid)).fetchall():
        ej = json_load(er[0], {})
        if isinstance(ej, dict):
            bidder, brand = (bidder or str(ej.get('current_bidder') or ''), brand or str(ej.get('current_brand') or ''))
    return {'lot_nums': sorted(_lot_nums(f'{lid} {lot_name} {extra.get('lot_no') or ''}')), 'lot_name': lot_name, 'project_code': str(extra.get('project_code') or (pcodes[0] if pcodes else '')), 'bid_deadline': dl, 'bidder_name': bidder, 'brand': brand, 'baseline_revision': int(st['baseline_revision']) if st else 0, 'assignment_revision': int(st['assignment_revision']) if st else 0, 'intake_revision': int(st['intake_revision']) if st else 0}
def page_items(filename: str, data: bytes, parsed: Any=None) -> list[dict[str, Any]]:
    from core.services.workbench.tender.agent import _docx_pages
    parser = SourceParser()
    parsed = parsed or parser.parse(filename, data, isolate=False)
    ext = Path(filename).suffix.lower()
    pm = _docx_pages(data, parser) if ext in {'.docx', '.docm'} else {}
    grouped: dict[int, list[str]] = {}
    for idx, u in enumerate(parsed.units, start=1):
        m = re.search('(\\d+)', str(u.page_or_section or '')) if ext == '.pdf' else None
        pg = int(pm.get(int((u.meta or {}).get('document_block_index') or 0)) or idx) if pm else int(m.group(1)) if m else idx if ext == '.pdf' else (idx - 1) // 8 + 1
        grouped.setdefault(pg, [])
        if not _scan_unit(u) and _clean_txt(u.raw_text):
            grouped[pg].append(_clean_txt(u.raw_text))
    grouped = grouped or {1: []}
    return [{'page': pg, 'page_start': pg, 'page_end': pg, 'text': '\n'.join(grouped[pg]), 'unread': not bool(grouped[pg])} for pg in sorted(grouped)]
def _scope_rows(conn: Any, scope: Any, *, require_confirmed: bool) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    base, rdig, rrevs = cfm._snapshot(conn, scope)
    rec = cfm._load_active(conn, scope, cfm.SCOPE_KIND)
    st = cfm._status(rec, base, rdig, rrevs, cfm.SCOPE_KIND)
    if require_confirmed and (not st.get('valid')):
        raise cfm.ConfirmationRequiredError('招标范围未确认或确认已过期，请先执行 tw tender confirm-scope --confirmed-by <具名自然人>', details={'scope_status': st['status'], 'reason': st['reason']})
    rows = [dict(r) for r in conn.execute('SELECT * FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1 ORDER BY COALESCE(source_order,999999), req_id', (scope.project_id, scope.lot_id)).fetchall()]
    items = list((rec or {}).get('scope_items') or ['all'])
    if st.get('valid') and items != ['all']:
        sset = set(items)
        rows = [r for r in rows if r['req_id'] in sset or str(r['title'] or '') in sset or str(r['clause_label'] or '') in sset]
    _need(require_confirmed and (not rows), '已确认招标范围内无可用现行条款')
    return (rec if st.get('valid') else None, rows)
def _match_prepare(fn: str, data: bytes, parts_count: Any, units_per_part: Any, conn: Any, scope: Any, kw: dict) -> tuple[list, dict]:
    rec, rows = _scope_rows(conn, scope, require_confirmed=True)
    user_items: list[str] = []
    if data:
        try:
            user_items = [str(u.raw_text).strip()[:300] for u in SourceParser().parse(fn, data, isolate=False).units if len(_clean_txt(u.raw_text)) >= 2][:200]
        except Exception:
            user_items = []
    entries = [{'id': '', 'req_id': str(r['req_id']), 'revision': int(r['revision']), 'title': str(r['title'] or ''), 'text': str(r['source_quote'] or r['title'] or ''), 'material_kind': r['material_kind'], 'product_group': r['product_group'], 'requirement_level': r['requirement_level'], 'domain': r['requirement_domain'], 'dimension_hint': _sug_dim(str(r['title'] or '') + ' ' + str(r['source_quote'] or ''))} for r in rows]
    cid = str((rec or {}).get('confirmation_id') or '')
    return (_pack_ids(entries, parts_count, units_per_part, 25), {'run_extra': {'confirmation_id': cid, 'user_checklist': user_items}, 'source_kind': 'reference', 'plan_extra': {'confirmed_count': len(rows), 'scope_confirmation_id': cid, 'nine_dimensions': list(NINE_DIMS), 'user_checklist_kept': len(user_items)}})
def _match_packet(domain: WorkDomain, run_id: str, scope: Any, part_id: str, base_rev: int, ref: dict, chunk: list, info: dict) -> dict:
    srcs = [dict(e) for e in chunk]
    targets = [{'id': e['id'], 'kind': 'requirement_item', 'req_id': e['req_id'], 'revision': e['revision']} for e in chunk]
    core = {**_base_pkt(domain, run_id, scope, part_id, base_rev, ref, info), 'targets': targets, 'sources': srcs, 'nine_dimensions': list(NINE_DIMS), 'scope_confirmation_id': info['run_extra']['confirmation_id']}
    tpl = {'schema': 'tw.result/1', 'kind': domain.kind, 'run': run_id, 'part': part_id, 'epoch': 1, 'candidates': [{'unit_id': srcs[0]['id'], 'req_id': srcs[0]['req_id'], 'dimension': '产品', 'vendor_name': '原厂全称', 'model': '具体型号', 'reason': '选型理由说明', 'material_kind': 'brochure', 'owner': '责任人', 'missing': [], 'value_scope': 'actual_configured'}], 'gaps': [], 'skipped': [], 'unread': []}
    ins = '九维选型契约（仅输出候选与备料建议，不自动建厂、不改既有清单）：输出 candidates:[{unit_id,req_id,dimension,vendor_name,model,reason,material_kind,owner,missing,value_scope}]；dimension 取九维中文名（资格/产品/配置/偏离/授权/维保/实施/人员业绩/报价配合）；material_kind 取合法资料类型；vendor_name(2..80字)、model(1..80字)、reason(>=4字)、owner(1..40字责任人) 必填；missing 填缺项数组，无缺项填 []；value_scope 取 actual_configured(本次实配)/max_supported(系列上限)/optional(选配)。无候选需补料的 unit_id 放 gaps:[{unit_id,reason,missing,owner?,dimension?}]；确实不适用的放 skipped:{unit_id,reason}（★条款不可 skipped）。candidates/gaps/skipped 按 unit_id 互斥并集等于 targets；禁止 unread、禁止自造 candidate_id。'
    return _pkt_wrap(core, tpl, ins)
def _match_check(conn: Any, scope: Any, paths: ProjectPaths, m: dict, meta: dict, result: dict, raw_bytes: int):
    _need(raw_bytes > int(meta['max_result_bytes']), '结果字节数超过本片上限')
    pkt = _read_pkt(paths, scope.lot_id, m['run'], meta['part'])
    expected, smap = (set(meta['unit_ids']), {s['id']: s for s in pkt['sources']})
    c_raw = result.get('candidates') if result.get('candidates') is not None else result.get('items')
    _need(not isinstance(c_raw, list), 'result.candidates 必须为数组')
    _need(result.get('unread') or [], 'vendors.match 不接受 unread（缺资料请填 candidates.missing 或 gaps）')
    n_sk = _sk_list(result.get('skipped') or [], expected)
    n_c, n_g = ([], [])
    for c in c_raw:
        _need(not isinstance(c, dict) or bool(c.get('candidate_id')), 'candidates 元素须为对象且禁止宿主自造 candidate_id（编号由系统生成）')
        uid = c.get('unit_id')
        _need(not isinstance(uid, str) or uid not in expected, 'candidates.unit_id 不属于本片 targets')
        src = smap[uid]
        _need(c.get('req_id') is not None and str(c['req_id']) != str(src['req_id']), 'candidates.req_id 与 unit_id 对应条款不一致')
        _need(not c.get('dimension') or not c.get('material_kind'), 'candidates.dimension/material_kind 必填')
        dim, mk = (_norm_dim(c.get('dimension')), _norm_mk(c.get('material_kind')))
        vn, model, reason, owner = (str(c.get('vendor_name') or '').strip(), str(c.get('model') or '').strip(), str(c.get('reason') or '').strip(), str(c.get('owner') or '').strip())
        _need(not 2 <= len(vn) <= 80, 'vendor_name 须为 2..80 字非空原厂名称', field='vendor_name')
        _need(not 1 <= len(model) <= 80, 'model 须为 1..80 字非空具体型号', field='model')
        _need(len(reason) < 4 or not 1 <= len(owner) <= 40, 'reason 选型理由须 >=4 字且 owner 责任人须为 1..40 字', field='reason')
        vs_raw = str(c.get('value_scope') or 'actual_configured').strip()
        vs = _V_SCOPES.get(vs_raw) or _V_SCOPES.get(vs_raw.casefold())
        _need(vs is None or vs in {'measured_test'}, 'value_scope 仅允许 actual_configured/max_supported/optional', field='value_scope')
        n_c.append({'unit_id': uid, 'req_id': str(src['req_id']), 'dimension': dim, 'vendor_name': vn, 'model': model, 'reason': reason, 'material_kind': mk, 'owner': owner, 'missing': _slist(c.get('missing'), 'missing'), 'value_scope': vs})
    for g in result.get('gaps') or []:
        _need(not isinstance(g, dict), 'gaps 元素须为对象')
        uid, rs = (g.get('unit_id'), str(g.get('reason') or '').strip())
        _need(not isinstance(uid, str) or uid not in expected, 'gaps.unit_id 不属于本片 targets')
        _need(len(rs) < 2, 'gaps.reason 须 >=2 字')
        n_g.append({'unit_id': uid, 'req_id': str(smap[uid]['req_id']), 'reason': rs, 'dimension': _norm_dim(g['dimension']) if g.get('dimension') else str(smap[uid]['dimension_hint']), 'missing': _slist(g.get('missing'), 'missing') or [rs[:80]], 'owner': str(g.get('owner') or '').strip()[:40] or '待指定'})
    cu, gu, su = ({c['unit_id'] for c in n_c}, {g['unit_id'] for g in n_g}, {s['unit_id'] for s in n_sk})
    _need(bool(cu & gu) or bool(cu & su) or bool(gu & su) or (cu | gu | su != expected), 'candidates/gaps/skipped 须按 unit_id 互斥且并集等于本片 targets', details={'missing_unit_ids': sorted(expected - (cu | gu | su))[:20]})
    star = {s['id'] for s in pkt['sources'] if s.get('requirement_level') == 'star_disqualify'} & su
    _need(star, '★实质性条款不得以 skipped 跳过，请给出候选或列入 gaps 缺项', details={'star_units': sorted(star)})
    return (n_c, n_sk, [], {'gaps': n_g})
def _match_publish(paths: ProjectPaths, conn: Any, scope: Any, actor: Any, m: dict, recs: dict, *, dry_run: bool, engine: str, operation_key: str, projects_root: Path) -> dict:
    cid = (m.get('extra') or {}).get('confirmation_id')
    act = cfm._load_active(conn, scope, cfm.SCOPE_KIND) or {}
    _need(str(act.get('confirmation_id') or '') != str(cid or ''), '招标范围确认在运行期间已变更，请重新 prepare')
    cands = [x for p in m['parts'] for x in recs[p['part']].get('items') or []]
    gaps = [x for p in m['parts'] for x in (recs[p['part']].get('domain_result') or {}).get('gaps') or []]
    merged: dict[tuple, dict[str, Any]] = {}
    for c in cands:
        k = (c['req_id'], c['dimension'], c['vendor_name'], c['model'], c['material_kind'])
        merged[k] = {**merged[k], 'missing': list(dict.fromkeys(merged[k].get('missing', []) + list(c.get('missing') or [])))} if k in merged else {**c, 'missing': list(c.get('missing') or [])}
    clist = [{**merged[k], 'candidate_id': f'VMC-{i:03d}', 'status': 'pending_human_confirmation'} for i, k in enumerate(sorted(merged), start=1)]
    nine = [{'dimension': d, 'candidate_count': sum(1 for c in clist if c['dimension'] == d), 'models': sorted({c['model'] for c in clist if c['dimension'] == d}), 'missing_count': sum(len(c['missing']) for c in clist if c['dimension'] == d) + sum(len(g['missing']) for g in gaps if g['dimension'] == d)} for d in NINE_DIMS]
    missing_items = [{'req_id': c['req_id'], 'dimension': c['dimension'], 'model': c['model'], 'vendor_name': c['vendor_name'], 'owner': c['owner'], 'missing': mi, 'source': 'candidate'} for c in clist for mi in c['missing']]
    missing_items += [{'req_id': g['req_id'], 'dimension': g['dimension'], 'model': None, 'vendor_name': None, 'owner': g['owner'], 'missing': mi, 'source': 'gap', 'reason': g['reason']} for g in gaps for mi in g['missing']]
    by_v = {vn: {'models': {c['model'] for c in clist if c['vendor_name'] == vn}, 'reqs': {c['req_id'] for c in clist if c['vendor_name'] == vn}, 'mks': {c['material_kind'] for c in clist if c['vendor_name'] == vn}, 'owners': {c['owner'] for c in clist if c['vendor_name'] == vn}} for vn in sorted({c['vendor_name'] for c in clist})}
    root = str(projects_root)
    suggestions = [{'vendor_name': vn, 'models': sorted(e['models']), 'req_ids': sorted(e['reqs']), 'material_kinds': sorted(e['mks']), 'owners': sorted(e['owners']), 'requires_human_confirm': True, 'suggested_commands': [f'tw --root {root} --json vendors create -p {scope.project_id} -l {scope.lot_id} --name "{vn}"', f'tw --root {root} --json vendors assign -p {scope.project_id} -l {scope.lot_id} --vendor <原厂ID> --req-ids {','.join(sorted(e['reqs']))} --confirm', f'tw --root {root} --json vendors export-pack -p {scope.project_id} -l {scope.lot_id} --vendor <原厂ID> --mode request --out ./备料单.docx', f'tw --root {root} --json vendors export-tracker -p {scope.project_id} -l {scope.lot_id} --vendor <原厂ID> --out ./核对表.xlsx']} for vn, e in by_v.items()]
    nb, uc = (int(WorkbenchRepository.state(conn, scope)['baseline_revision']), list((m.get('extra') or {}).get('user_checklist') or []))
    p_cnt, a_cnt = (int(conn.execute(q, (scope.project_id, scope.lot_id)).fetchone()[0]) for q in ('SELECT COUNT(*) FROM vendor_parties WHERE project_id=? AND lot_id=?', 'SELECT COUNT(*) FROM vendor_assignments_v11 WHERE project_id=? AND lot_id=?'))
    out = {'candidates': clist, 'candidate_count': len(clist), 'nine_dim_checklist': nine, 'nine_dims': list(NINE_DIMS), 'missing_items': missing_items, 'gaps': gaps, 'prep_suggestions': suggestions, 'kept_user_checklist': {'kept': True, 'overwritten': False, 'count': len(uc), 'items': uc}, 'pending_human_confirmation': True, 'vendors_created': 0, 'assignments_modified': 0, 'vendor_parties_count': p_cnt, 'vendor_assignments_count': a_cnt, 'scope_confirmation_id': cid, 'baseline_revision': nb, 'chapters': []}
    if dry_run:
        out['would_publish'] = True
        return out
    out['next_actions'] = [{'type': 'human_confirm', 'actor': 'human', 'reason': '由具名自然人核对九维候选、理由、资料类型、责任人与缺项；确认后才可执行 vendors create / vendors assign --confirm（本任务不自动建厂、不改既有清单）'}, {'type': 'read_back', 'suggested_command': f'tw --root {root} --json vendors list -p {scope.project_id} -l {scope.lot_id}'}]
    return out
def _match_extra(conn: Any, scope: Any, m: dict) -> dict[str, Any]:
    fr = m.get('last_finish_receipt') or {}
    out = {k: fr[k] for k in ('candidates', 'candidate_count', 'nine_dim_checklist', 'missing_items', 'prep_suggestions', 'kept_user_checklist', 'scope_confirmation_id') if k in fr}
    out['vendors_created'] = 0
    out['vendor_parties_count'] = int(conn.execute('SELECT COUNT(*) FROM vendor_parties WHERE project_id=? AND lot_id=?', (scope.project_id, scope.lot_id)).fetchone()[0])
    return out
def _live_maps(conn: Any, scope: Any) -> tuple[dict[str, str], dict[str, int], set[str]]:
    la = {str(r['req_id']): str(r['vendor_id']) for r in conn.execute("SELECT req_id, vendor_id FROM vendor_assignments_v11 WHERE project_id=? AND lot_id=? AND vendor_id IS NOT NULL AND state!='needs_sync'", (scope.project_id, scope.lot_id)).fetchall()}
    rq = {str(r['req_id']): int(r['revision']) for r in conn.execute('SELECT req_id, revision FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1', (scope.project_id, scope.lot_id)).fetchall()}
    av = {str(r['vendor_id']) for r in conn.execute('SELECT vendor_id FROM vendor_parties WHERE project_id=? AND lot_id=? AND deleted_at IS NULL', (scope.project_id, scope.lot_id)).fetchall()}
    return (la, rq, av)
def _stale_reason(vid: Any, rid: Any, valid_until: Any, req_rev: Any, prof: dict[str, Any], la: dict[str, str], rq: dict[str, int], av: set[str]) -> str | None:
    v, r = str(vid or ""), str(rid or "")
    vu = str(valid_until or "").strip()
    return "vendor_missing_or_deleted" if (v and v not in av) else "vendor_reassigned" if (r in la and la[r] != v) else "requirement_withdrawn" if (r and r not in rq) else "requirement_revision_changed" if (r and req_rev and int(req_rev) != int(rq[r])) else ("cert_expired" if (vu and not check_cert_expiry(vu, prof.get("bid_deadline") or None).get("ok")) else None)
def _same_entity(a: Any, b: Any) -> bool:
    na, nb = (re.sub(r"[\s（）()·,，。.:：;；\-]+", "", str(x or "")).casefold() for x in (a, b))
    if not na or not nb:
        return False
    ca, cb = re.sub(r"(有限责任公司|股份有限公司|有限公司|集团)$", "", na), re.sub(r"(有限责任公司|股份有限公司|有限公司|集团)$", "", nb)
    return bool(na == nb or (len(ca) >= 2 and ca in cb) or (len(cb) >= 2 and cb in ca))
def _evidence_rows(conn: Any, scope: Any) -> list[dict[str, Any]]:
    rows = conn.execute('SELECT evidence_id, source_doc_id, unit_id, source_quote, locator_json FROM evidences WHERE project_id=? AND lot_id=? ORDER BY created_at, evidence_id', (scope.project_id, scope.lot_id)).fetchall()
    return [{'evidence_id': str(r['evidence_id']), 'source_doc_id': str(r['source_doc_id']), 'unit_id': int(r['unit_id']), 'quote': str(r['source_quote'] or ''), 'loc': loc} for r in rows for loc in [json_load(r['locator_json'], {})] if isinstance(loc, dict) and loc.get('kind') == 'vendor_evidence']
def lot_evidence_ledger(conn: Any, scope: Any, *, vendor_id: str | None=None, file_id: str | None=None) -> dict[str, Any]:
    prof, (la, rq, av) = (lot_context(conn, scope), _live_maps(conn, scope))
    active, stale = ([], [])
    for e in _evidence_rows(conn, scope):
        loc = e['loc']
        if vendor_id and str(loc.get('vendor_id') or '') != vendor_id or (file_id and str(loc.get('file_id') or '') != file_id):
            continue
        reason = _stale_reason(loc.get('vendor_id'), loc.get('req_id'), loc.get('valid_until'), loc.get('requirement_revision'), prof, la, rq, av)
        base = {'evidence_id': e['evidence_id'], 'vendor_id': loc.get('vendor_id'), 'req_id': loc.get('req_id'), 'file_id': loc.get('file_id'), 'page': loc.get('page'), 'model': loc.get('model'), 'actual': loc.get('actual'), 'valid_until': loc.get('valid_until'), 'issuer': loc.get('issuer'), 'requirement_revision': loc.get('requirement_revision'), 'quote': e['quote'], 'source_doc_id': e['source_doc_id']}
        if bool(loc.get('active', True)) and reason is None:
            active.append({**base, 'active': True, 'verdict': 'satisfied'})
        else:
            stale.append({**base, 'active': False, 'verdict': loc.get('verdict') or 'satisfied', 'invalidated_reason': loc.get('invalidated_reason') or reason or 'inactive'})
    return {'active_evidence': active, 'active_evidence_ids': [x['evidence_id'] for x in active], 'stale_evidence': stale, 'invalidated_evidence': stale, 'invalidated_evidence_ids': [x['evidence_id'] for x in stale], 'active_count': len(active), 'stale_count': len(stale)}
def _group_facts(facts: list[dict[str, Any]]) -> tuple[dict[str, list], list[dict[str, Any]]]:
    by_req: dict[str, list] = {}
    for f in facts:
        by_req.setdefault(str(f.get('req_id') or f.get('requirement_id') or ''), []).append(f)
    cov = [{'requirement': {'req_id': rid, 'revision': int(fs[0].get('requirement_revision') or 0)}, 'coverage': 'full', 'page_refs': [str(x.get('page_ref') or '') for x in fs], 'anchors': [{'page': x.get('page'), 'quote': x.get('source_excerpt') or x.get('source_quote') or '', 'evidence_id': x.get('evidence_id')} for x in fs]} for rid, fs in sorted(by_req.items())]
    return (by_req, cov)
def sweep_stale_vendor_facts(conn: Any, scope: Any, operator: str) -> dict[str, Any]:
    pid, lid = (scope.project_id, scope.lot_id)
    prof, (la, rq, av) = (lot_context(conn, scope), _live_maps(conn, scope))
    now, inv_ids = (iso(), [])
    for e in _evidence_rows(conn, scope):
        loc = e['loc']
        rsn = None if not bool(loc.get('active', True)) else _stale_reason(loc.get('vendor_id'), loc.get('req_id'), loc.get('valid_until'), loc.get('requirement_revision'), prof, la, rq, av)
        if rsn is not None:
            conn.execute('UPDATE evidences SET locator_json=? WHERE project_id=? AND lot_id=? AND evidence_id=?', (json_dump({**loc, 'active': False, 'invalidated_reason': rsn, 'invalidated_at': now}), pid, lid, e['evidence_id']))
            inv_ids.append(e['evidence_id'])
    files_updated, drop_total = (0, 0)
    for row in conn.execute(f'SELECT vf.* {_LATEST_VF} ORDER BY vf.vendor_id, vf.file_id', (pid, lid)).fetchall():
        facts = json_load(row['verified_facts_json'], []) or []
        vid = str(row['vendor_id'])
        pairs = [(f, _stale_reason(vid, f.get('req_id') or f.get('requirement_id'), f.get('valid_until'), f.get('requirement_revision'), prof, la, rq, av)) for f in facts]
        keep, drop = ([f for f, r in pairs if not r], [(f, r) for f, r in pairs if r])
        if not drop:
            continue
        drop_total += len(drop)
        by_req, cov = _group_facts(keep)
        vj = json_load(row['verification_json'], {}) or {}
        ver = {**(vj.get('verification') if isinstance(vj.get('verification'), dict) else {}), 'coverage_refs': cov, 'verified_facts': keep, 'invalidated_evidence_ids': sorted({str(f.get('evidence_id')) for f, _ in drop if f.get('evidence_id')})}
        vj['verification'] = ver
        risks = list(json_load(row['risks_json'], []) or []) + [{'code': 'VENDOR_EVIDENCE_STALE', 'req_id': str(f.get('req_id') or f.get('requirement_id') or ''), 'reason': r, 'summary': f'条款旧证据已失效（{r}），原授权/材料不得复用，需重新核验'} for f, r in drop]
        conn.execute("UPDATE vendor_files_v11 SET state='superseded' WHERE project_id=? AND lot_id=? AND file_id=? AND revision=?", (pid, lid, row['file_id'], row['revision']))
        _insert_vf(conn, {**dict(row), 'revision': int(row['revision']) + 1, 'state': 'risk', 'verified_facts_json': json_dump(keep), 'requirement_ids_json': json_dump(sorted(by_req)), 'risks_json': json_dump(risks), 'risk_summary': f'换厂/条款或有效期变化导致 {len(drop)} 条旧核验证据失效，需重新核验', 'verification_json': json_dump(vj), 'created_at': now, 'operator': operator})
        files_updated += 1
    return {'invalidated_evidence_ids': sorted(set(inv_ids)), 'invalidated_evidence_count': len(set(inv_ids)), 'files_updated': files_updated, 'dropped_fact_count': drop_total}
def run_stale_sweep_tx(repo: Any, scope: Any, actor: Any) -> dict[str, Any]:
    with repo.transaction(scope, actor) as (paths, conn, _):
        res = sweep_stale_vendor_facts(conn, scope, actor.operator)
    _ckpt(paths)
    return res
def _seg_score(rf: dict[str, Any], tf: dict[str, Any]) -> float:
    return 0.45 * (len(rf['terms'] & tf['terms']) / max(1, len(tf['terms']))) + (0.5 if rf['models'] & tf['models'] else 0.0) + (0.2 if rf['nums'] & tf['nums'] else 0.0)
def _verify_prepare(fn: str, data: bytes, parts_count: Any, units_per_part: Any, conn: Any, scope: Any, kw: dict) -> tuple[list, dict]:
    from core.services.workbench.vendor_parts.assignments import effective_vendor_assignments
    pid, lid = (scope.project_id, scope.lot_id)
    sha = hashlib.sha256(data).hexdigest()
    db_file = next(str(r[2]) for r in conn.execute('PRAGMA database_list').fetchall() if r[1] == 'main')
    paths = ProjectPaths.for_project(Path(db_file).resolve().parent.parent, pid)
    anchors = [dict(r) for r in conn.execute(f'SELECT vf.* {_LATEST_VF} AND vf.source_sha256=?', (pid, lid, sha)).fetchall()]
    if not anchors:
        raise InvalidInputError('该回稿文件尚未完成零 API 来料登记，请先执行 tw vendors register-return --vendor <原厂ID> --file <回稿> 登记后再 prepare --kind vendors.verify', field='file', details={'next_actions': [{'type': 'register_return', 'reason': '先登记去重并查主体/品牌/标段'}]})
    vids = sorted({str(r['vendor_id']) for r in anchors})
    anchor_ids = sorted({str(r['file_id']) for r in anchors})
    rows = [dict(r) for vid in vids for r in conn.execute(f"SELECT vf.* {_LATEST_VF} AND vf.vendor_id=? AND vf.state NOT IN ('returned','failed')", (pid, lid, vid)).fetchall()]
    rows = sorted(rows, key=lambda r: (str(r['vendor_id']), str(r['file_id'])))
    _need(not rows or not conn.execute('SELECT 1 FROM v11_requirements WHERE project_id=? AND lot_id=? AND is_current=1 LIMIT 1', (pid, lid)).fetchone(), '未找到可核验的已登记回稿文件，或当前标包尚无现行招标条款')
    _rec_c, srows = _scope_rows(conn, scope, require_confirmed=False)
    terms = {str(r['req_id']): {'req_id': str(r['req_id']), 'revision': int(r['revision']), 'title': str(r['title'] or ''), 'clause_label': str(r['clause_label'] or ''), 'source_quote': str(r['source_quote'] or ''), 'material_kind': r['material_kind'], 'product_group': r['product_group'], 'requirement_level': r['requirement_level']} for r in srows}
    assigned: dict[str, set[str]] = {vid: set() for vid in vids}
    for a in effective_vendor_assignments(conn, scope):
        if str(a.get('vendor_id') or '') in assigned and a.get('state') != 'needs_sync' and (str(a.get('req_id') or '') in terms):
            assigned[str(a['vendor_id'])].add(str(a['req_id']))
    pools = {vid: sorted(assigned[vid]) if assigned[vid] else sorted(terms) for vid in vids}
    vnames = {vid: str((conn.execute('SELECT display_name FROM vendor_parties WHERE project_id=? AND lot_id=? AND vendor_id=?', (pid, lid, vid)).fetchone() or {'display_name': vid})['display_name']) for vid in vids}
    tfeats, segs, file_sources, must_re = ({rid: _features(t['title'] + ' ' + t['source_quote']) for rid, t in terms.items()}, [], {}, {})
    for row in rows:
        fid, vid, sdoc = (str(row['file_id']), str(row['vendor_id']), str(row['source_doc_id']))
        srow = conn.execute('SELECT * FROM sources WHERE project_id=? AND lot_id=? AND source_doc_id=?', (pid, lid, sdoc)).fetchone()
        loaded = load_registered_source_bytes(paths, scope, dict(srow)) if srow is not None else None
        _need(loaded is None, f'回稿 {fid} 受管原件不可读或摘要校验失败，无法核验')
        sfn, sdata = loaded
        file_sources[fid] = {'version': int(srow['version']), 'sha256': str(row['source_sha256']), 'source_doc_id': sdoc}
        vj = json_load(row['verification_json'], {}) or {}
        must_re[fid] = bool((vj.get('registration') if isinstance(vj.get('registration'), dict) else {}).get('must_reissue'))
        upks = [(int(u['unit_id']), compact(str(u['raw_text'] or ''))) for u in conn.execute('SELECT unit_id, raw_text FROM source_units WHERE project_id=? AND lot_id=? AND source_doc_id=? ORDER BY ordinal', (pid, lid, sdoc)).fetchall()]
        for p in page_items(sfn, sdata):
            scored = sorted((-_seg_score(_features(p['text']), tfeats[rid]), rid) for rid in pools[vid] if rid in tfeats)
            rids = [rid for neg, rid in scored if neg < 0][:6] or [rid for _, rid in scored[:3]] or sorted(terms)[:3]
            segs.append({'id': '', 'file_ref': fid, 'source_doc_id': sdoc, 'vendor_id': vid, 'material_kind': row['material_kind'], 'page': p['page'], 'page_start': p['page_start'], 'page_end': p['page_end'], 'text': p['text'], 'unread': bool(p['unread']), 'req_ids': rids, 'unit_pk': next((u[0] for u in upks if u[1] and u[1] in compact(p['text'])), upks[0][0] if upks else 1)})
    ctx = lot_context(conn, scope)
    groups = _pack_ids(segs, parts_count, units_per_part, 8)
    used_files = {s['file_ref'] for s in segs}
    rext = {'assignment_revision': ctx['assignment_revision'], 'intake_revision': ctx['intake_revision'], 'file_sources': {k: v for k, v in file_sources.items() if k in used_files}, 'vendor_ids': vids, 'anchor_file_ids': anchor_ids}
    return (groups, {'run_extra': rext, 'source_kind': 'response', 'terms': terms, 'must_re': must_re, 'vendor_names': vnames, 'pools': pools, 'plan_extra': {'file_count': len(used_files), 'segment_count': len(segs), 'vendor_ids': vids, 'assignment_revision': ctx['assignment_revision']}})
def _verify_packet(domain: WorkDomain, run_id: str, scope: Any, part_id: str, base_rev: int, ref: dict, chunk: list, info: dict) -> dict:
    tlist, slist = ([], [])
    for e in chunk:
        unread = bool(e['unread'])
        tlist.append({'id': e['id'], 'kind': 'scan_page' if unread else 'vendor_page_segment', 'file_ref': e['file_ref'], 'vendor_id': e['vendor_id'], 'page': e['page'], 'page_start': e['page_start'], 'page_end': e['page_end'], 'req_ids': e['req_ids'], 'unread_expected': unread})
        slist.append({'id': e['id'], 'file_ref': e['file_ref'], 'source_doc_id': e['source_doc_id'], 'vendor_id': e['vendor_id'], 'material_kind': e['material_kind'], 'page': e['page'], 'page_ref': f'第{e['page']}页', 'text': e['text'], 'unread': unread, 'unit_pk': e['unit_pk'], 'vendor_name': (info.get('vendor_names') or {}).get(e['vendor_id'], e['vendor_id'])})
    vids = sorted({e['vendor_id'] for e in chunk})
    vpools = {v: info['pools'][v] for v in vids}
    allowed = sorted({r for v in vids for r in info['pools'][v]})
    cterms = [info['terms'][r] for r in allowed if r in info['terms']]
    rext = info['run_extra']
    core = {**_base_pkt(domain, run_id, scope, part_id, base_rev, ref, info), 'targets': tlist, 'sources': slist, 'vendor_pools': vpools, 'allowed_req_ids': allowed, 'current_terms': cterms, 'assignment_revision': rext.get('assignment_revision'), 'anchor_file_ids': rext.get('anchor_file_ids') or [], 'must_reissue_files': {f: bool((info.get('must_re') or {}).get(f)) for f in sorted({e['file_ref'] for e in chunk})}}
    s0 = slist[0]
    rid0 = next((t['req_ids'][0] for t in tlist if t['req_ids']), '') or (cterms[0]['req_id'] if cterms else 'REQ-001')
    tpl = {'schema': 'tw.result/1', 'kind': domain.kind, 'run': run_id, 'part': part_id, 'epoch': 1, 'matches': [{'unit_id': s0['id'], 'req_id': rid0, 'file_ref': s0['file_ref'], 'page': s0['page'], 'quote': '原文逐字引文', 'model': '具体型号', 'actual': '实配数值或参数', 'valid_until': '', 'issuer': '', 'verdict': 'satisfied', 'reason': '核验理由', 'value_scope': 'actual_configured'}], 'skipped': [], 'unread': []}
    ins = '回稿证据核验契约（厂商×回稿版本×页段×关联条款）：对每个页段 target 提交 matches 或 skipped，无字扫描页 (unread_expected=true) 必须全部放 unread(unit_id 数组) 且不得给 matches。matches:[{unit_id,req_id,file_ref,page,quote,model,actual,valid_until,issuer,verdict,reason,value_scope?}]；file_ref/page 须等于本片某个非扫描页段；req_id 须属于该页段厂商 vendor_pools；quote 须为该页原文逐字子串；verdict 取 satisfied/conflict/undetermined 或中文 满足/冲突/待核；只有 satisfied 才落库为合格证据：须 model 在引文或当页出现、数值条款 actual 同单位族且满足、授权/含有效期条款 issuer 与原厂主体一致且 valid_until 不早于投标截止、不得跨项目编号/标段/投标人、检测报告要求不得用承诺函/彩页替代、max_supported 不得冒充实配，任一适用性错误整片拒收。冲突/待核项单列待人判不冒充满足；matches∪skipped∪unread 互斥且并集等于 targets，skipped 元素为 {unit_id,reason}。'
    return _pkt_wrap(core, tpl, ins)
def _assert_sat(mrec: dict[str, Any], term: dict[str, Any], src_text: str, vendor_name: str, material_kind: str, must_reissue: bool, prof: dict[str, Any]) -> None:
    _need(must_reissue, '该来料登记时已判定主体/品牌/项目/标段冲突（must_reissue），不得判满足')
    req_t = f'{term['title'] or ''} {term['source_quote'] or ''}'
    model = mrec['model']
    _need(not model or compact(model).casefold() not in compact(f'{mrec['quote']} {src_text}').casefold(), '判满足须提供具体型号 model 且型号须在引文或当页原文中出现', field='model')
    rf = _features(req_t)
    spec_models = {m for m in rf['models'] if not any(_code_eq(m, pc) for pc in _pcodes(req_t))}
    _need(bool(spec_models) and model.upper() not in spec_models, f'型号 {model} 与条款指定型号 {sorted(spec_models)} 不一致', field='model')
    rc = [c for c in _claims(req_t) if c.get('has_unit') and c.get('quantity')]
    if rc:
        ac = [c for c in _claims(mrec['actual']) if c.get('has_unit') and c.get('quantity')] if mrec['actual'] else []
        ac = ac or [c for c in _claims(mrec['quote']) if c.get('has_unit') and c.get('quantity')]
        fams = {c['quantity']['family'] for c in rc}
        same = [a for a in ac if a['quantity']['family'] in fams]
        _need(not same, f'缺少同单位族数值（条款单位族 {sorted(fams)} vs 实配 {sorted({a['quantity']['family'] for a in ac})}）', field='actual')
        _need(not any(_cmp_ok(r0.get('op') or r0.get('inferred_op') or '==', float(a0['quantity']['value']), float(r0['quantity']['value'])) for r0 in rc for a0 in same if a0['quantity']['family'] == r0['quantity']['family']), '实配数值按单位归一后不满足条款指标要求', field='actual')
    _need(mrec['value_scope'] == 'max_supported' and bool(rc or re.search('实配|本次|配置', req_t)), '系列上限 max_supported 不能冒充本次实配满足', field='value_scope')
    ce = check_cert_expiry(mrec['valid_until'], prof.get('bid_deadline') or None) if mrec['valid_until'] else {'ok': '有效期' not in req_t, 'message': '条款要求有效期，判满足必须提供 valid_until', 'code': 'VALID_UNTIL_MISSING'}
    _need(not ce.get('ok'), f'有效期不满足要求：{ce.get('message') or ''}', field='valid_until', details={'calibration_code': ce.get('code')})
    if '授权' in req_t:
        _need(not mrec['issuer'] or not _same_entity(mrec['issuer'], vendor_name), f'授权出具方 issuer（{mrec['issuer']}）与回稿原厂主体（{vendor_name}）不一致，非本原厂专用授权', field='issuer')
        bc = _bconf(src_text, str(mrec.get('file_ref') or ''), 'bidder_bound', str(prof['bidder_name'])) if prof.get('bidder_name') else []
        _need(bool(bc), f'专用授权/材料中的投标主体与当前投标人不一致：{'、'.join(bc)}', details={'subject_conflicts': bc})
    pcs, llots = (_pcodes(src_text), _lot_nums(src_text))
    _need(bool(prof.get('project_code') and pcs) and (not any(_code_eq(x, str(prof['project_code'])) for x in pcs)), f'项目编号与当前项目不符：当前 {prof.get('project_code')}，材料 {pcs}', field='quote')
    _need(bool(llots and prof.get('lot_nums')) and (not set(llots) & set(prof['lot_nums'])), f'标段/包件与当前标包不符：当前 {prof.get('lot_nums')}，材料 {sorted(llots)}', field='quote')
    if re.search('CNAS|CMA|检测报告|第三方检测', req_t, re.I):
        _need(material_kind != 'test_report', f'条款要求检测报告（CNAS/CMA），当前来料类型 {material_kind} 不能替代检测报告', field='material_kind')
def _verify_check(conn: Any, scope: Any, paths: ProjectPaths, m: dict, meta: dict, result: dict, raw_bytes: int):
    _need(raw_bytes > int(meta['max_result_bytes']), '结果字节数超过本片上限')
    pkt = _read_pkt(paths, scope.lot_id, m['run'], meta['part'])
    _need('sha256:' + digest({k: v for k, v in pkt.items() if k not in {'input_digest', 'result_template', 'instructions_zh'}}) != pkt.get('input_digest'), '任务包摘要校验失败（任务包可能被篡改）')
    expected, smap, tmap = (set(meta['unit_ids']), {s['id']: s for s in pkt['sources']}, {t['id']: t for t in pkt['targets']})
    term_map = {t['req_id']: t for t in pkt.get('current_terms') or []}
    vpools = {str(v): set(rs) for v, rs in (pkt.get('vendor_pools') or {}).items()}
    fp = {(str(t['file_ref']), pg): t for t in pkt['targets'] for pg in range(int(t['page_start']), int(t['page_end']) + 1)}
    m_raw = result.get('matches') if result.get('matches') is not None else result.get('items')
    _need(not isinstance(m_raw, list), 'result.matches 必须为数组')
    n_sk, n_un = (_sk_list(result.get('skipped') or [], expected), _un_list(result.get('unread') or [], expected))
    un_exp = {t['id'] for t in pkt['targets'] if t.get('unread_expected')}
    _need(set(n_un) != un_exp, '无字扫描页必须全部且仅放入 unread', details={'unread_missing': sorted(un_exp - set(n_un)), 'unread_extra': sorted(set(n_un) - un_exp)})
    prof, la, must_re = (lot_context(conn, scope), _live_maps(conn, scope)[0], pkt.get('must_reissue_files') or {})
    n_matches, covered, seen = ([], set(), set())
    for m0 in m_raw:
        _need(not isinstance(m0, dict), 'matches 元素须为对象')
        file_ref, req_id, page = (str(m0.get('file_ref') or ''), str(m0.get('req_id') or ''), m0.get('page'))
        _need(isinstance(page, bool) or not isinstance(page, int), 'match.page 须为整数页码', field='page')
        _need(req_id not in term_map, 'match.req_id 不在本片关联条款内（拒绝自造或跨包条款）', field='req_id')
        t = fp.get((file_ref, page))
        _need(t is None, 'match.file_ref/page 不属于本片派发的回稿页段', field='file_ref')
        _need(str(m0.get('unit_id') or '') != str(t['id']), 'match.unit_id 与 file_ref/page 对应页段不一致')
        src = smap[t['id']]
        _need(bool(src.get('unread')) or not compact(str(src.get('text') or '')), '扫描无文字页不能给 match，请列入 unread')
        _need(req_id not in vpools.get(str(t['vendor_id']), set()), 'match.req_id 不属于该页段厂商的关联条款池（拒绝跨厂商条款）')
        assigned = la.get(req_id)
        _need(bool(assigned) and assigned != str(t['vendor_id']), '该条款当前分派给其他原厂，跨主体证据不得判满足', field='req_id')
        quote = str(m0.get('quote') or '').strip()
        _need(len(compact(quote)) < 4 or compact(quote) not in compact(str(src.get('text') or '')), 'quote 未在指定 file_ref/page 原文中找到（拒绝伪造证据出处）', field='quote')
        vraw = str(m0.get('verdict') or '').strip()
        verdict = _VERDICTS.get(vraw.casefold()) or _VERDICTS.get(vraw)
        _need(verdict is None, 'verdict 仅允许 satisfied/conflict/undetermined（或 满足/冲突/待核）', field='verdict')
        reason = str(m0.get('reason') or '').strip()
        vs_raw = str(m0.get('value_scope') or '').strip()
        vs = _V_SCOPES.get(vs_raw) or _V_SCOPES.get(vs_raw.casefold()) if vs_raw else 'actual_configured'
        _need(len(reason) < 2 or vs is None, 'match.reason 必填（>=2 字）且 value_scope 须合法', field='reason')
        mrec = {'unit_id': t['id'], 'req_id': req_id, 'req_revision': int(term_map[req_id]['revision']), 'file_ref': file_ref, 'file_id': file_ref, 'page': page, 'page_ref': str(src.get('page_ref') or f'第{page}页'), 'quote': quote, 'model': str(m0.get('model') or '').strip(), 'actual': str(m0.get('actual') or '').strip(), 'valid_until': str(m0.get('valid_until') or '').strip(), 'issuer': str(m0.get('issuer') or '').strip(), 'verdict': verdict, 'reason': reason, 'value_scope': vs, 'vendor_id': str(t['vendor_id']), 'source_doc_id': str(src['source_doc_id']), 'unit_pk': int(src.get('unit_pk') or 1), 'material_kind': str(src.get('material_kind') or 'other'), 'status': 'satisfied_pending' if verdict == 'satisfied' else 'pending_human'}
        key = (t['id'], req_id, compact(quote))
        _need(key in seen, '同一页段/条款/引文存在重复 match 条目')
        seen.add(key)
        if verdict == 'satisfied':
            _assert_sat(mrec, term_map[req_id], str(src.get('text') or ''), str(src.get('vendor_name') or ''), str(src.get('material_kind') or 'other'), bool(must_re.get(file_ref)), prof)
        covered.add(t['id'])
        n_matches.append(mrec)
    sk_s, un_s = ({s['unit_id'] for s in n_sk}, set(n_un))
    _need(bool(covered & sk_s) or bool(covered & un_s) or bool(sk_s & un_s) or (covered | sk_s | un_s != expected), 'matches/skipped/unread 须互斥且并集等于本片 targets', details={'missing': sorted(expected - (covered | sk_s | un_s))[:20], 'overlap': sorted(covered & sk_s | covered & un_s | sk_s & un_s)[:20]})
    un_details = [{'unit_id': uid, 'file_id': tmap[uid]['file_ref'], 'vendor_id': tmap[uid]['vendor_id'], 'page': tmap[uid]['page']} for uid in n_un]
    return ([{'unit_id': x['unit_id'], 'req_id': x['req_id'], 'file_ref': x['file_ref'], 'page': x['page'], 'verdict': x['verdict'], 'model': x['model']} for x in n_matches], n_sk, sorted(n_un), {'matches': n_matches, 'unread_details': un_details})
def _ev_pair(x: dict[str, Any], sha: str, new_rev: int, cur_assign: int, base_nb: int, now: str, pid: str, lid: str) -> tuple[tuple, dict[str, Any]]:
    fid, sdoc, vid = (x['file_id'], x['source_doc_id'], x['vendor_id'])
    eid = 'EVD-' + digest({'f': fid, 'sha': sha, 'r': x['req_id'], 'p': x['page'], 'q': compact(x['quote']), 'm': x['model']})[:24].upper()
    loc = {'active': True, 'kind': 'vendor_evidence', 'file_id': fid, 'file_revision': new_rev, 'source_doc_id': sdoc, 'vendor_id': vid, 'req_id': x['req_id'], 'requirement_revision': int(x['req_revision']), 'page': int(x['page']), 'page_ref': x['page_ref'], 'model': x['model'], 'actual': x['actual'], 'valid_until': x['valid_until'], 'issuer': x['issuer'], 'verdict': 'satisfied', 'material_kind': x['material_kind'], 'value_scope': x['value_scope'], 'quote_sha256': digest(x['quote']), 'assignment_revision': cur_assign, 'baseline_revision': base_nb, 'verified_by': 'host_agent_zero_api', 'updated_at': now}
    fact = {'requirement_id': x['req_id'], 'req_id': x['req_id'], 'requirement_revision': int(x['req_revision']), 'page_ref': x['page_ref'], 'page': int(x['page']), 'observed_value': x['actual'] or x['quote'], 'actual': x['actual'], 'model': x['model'], 'source_excerpt': x['quote'], 'source_quote': x['quote'], 'source_anchors': [{'page': int(x['page']), 'quote': x['quote'], 'evidence_id': eid}], 'evidence_id': eid, 'file_id': fid, 'vendor_id': vid, 'valid_until': x['valid_until'] or None, 'issuer': x['issuer'] or None, 'material_kind': x['material_kind']}
    return ((pid, lid, eid, sdoc, int(x['unit_pk']), x['quote'], json_dump(loc)), fact)
def _verify_publish(paths: ProjectPaths, conn: Any, scope: Any, actor: Any, m: dict, recs: dict, *, dry_run: bool, engine: str, operation_key: str, projects_root: Path) -> dict:
    pid, lid = (scope.project_id, scope.lot_id)
    rext = m.get('extra') or {}
    snap_assign = int(rext.get('assignment_revision') or 0)
    cur_assign = int(WorkbenchRepository.state(conn, scope)['assignment_revision'])
    if cur_assign != snap_assign:
        raise StaleRevisionError('分工关系已变更，拒绝按过期分派快照发布回稿证据', details={'snapshot_assignment': snap_assign, 'current_assignment': cur_assign})
    fs_map = rext.get('file_sources') or {}
    matches = [x for p in m['parts'] for x in (recs[p['part']].get('domain_result') or {}).get('matches') or []]
    unreads = [x for p in m['parts'] for x in (recs[p['part']].get('domain_result') or {}).get('unread_details') or []]
    for fid, fs in fs_map.items():
        row = conn.execute('SELECT source_sha256 FROM vendor_files_v11 WHERE project_id=? AND lot_id=? AND file_id=? ORDER BY revision DESC LIMIT 1', (pid, lid, fid)).fetchone()
        srow = conn.execute('SELECT version, sha256 FROM sources WHERE project_id=? AND lot_id=? AND source_doc_id=?', (pid, lid, str(fs.get('source_doc_id') or ''))).fetchone()
        if row is None or str(row['source_sha256']) != str(fs.get('sha256')) or srow is None or (int(srow['version']) != int(fs.get('version') or 0)) or (str(srow['sha256']) != str(fs.get('sha256'))):
            raise StaleRevisionError('回稿版本、来源或摘要已变化，拒绝发布旧快照证据', details={'file_id': fid})
    base_nb = int(WorkbenchRepository.state(conn, scope)['baseline_revision'])
    all_files = sorted(set(fs_map) | {str(x['file_id']) for x in matches} | {str(x['file_id']) for x in unreads})
    if dry_run:
        ok_n = sum(1 for x in matches if x['verdict'] == 'satisfied')
        return {'would_publish': True, 'file_count': len(all_files), 'match_count': len(matches), 'satisfied_count': ok_n, 'pending_count': len(matches) - ok_n, 'unread_count': len(unreads), 'baseline_revision': base_nb}
    prof, (la, rq, av), now = (lot_context(conn, scope), _live_maps(conn, scope), iso())
    ev_rows_all, all_ep = (_evidence_rows(conn, scope), [])
    qualified, risk_files, verified_reqs, conflicts_out, unread_out = ([], [], [], [], [])
    for fid in all_files:
        row = conn.execute(f'SELECT vf.* {_LATEST_VF} AND vf.file_id=?', (pid, lid, fid)).fetchone()
        if row is None:
            continue
        vid, new_rev = (str(row['vendor_id']), int(row['revision']) + 1)
        fm = [x for x in matches if str(x['file_id']) == fid]
        bad, un_f = ([x for x in fm if x['verdict'] != 'satisfied'], [x for x in unreads if str(x['file_id']) == fid])
        pairs = [(x, _stale_reason(vid, x['req_id'], x['valid_until'], x['req_revision'], prof, la, rq, av)) for x in fm if x['verdict'] == 'satisfied']
        bad += [{**x, 'verdict': 'undetermined', 'reason': f'核验后适用性失效({rsn})：{x['reason']}'} for x, rsn in pairs if rsn]
        bad_reqs = {x['req_id'] for x in bad}
        ep = [_ev_pair(x, str(row['source_sha256']), new_rev, cur_assign, base_nb, now, pid, lid) for x in [x for x, rsn in pairs if not rsn and x['req_id'] not in bad_reqs]]
        all_ep.extend(ep)
        if ep:
            conn.executemany('INSERT INTO evidences(project_id,lot_id,evidence_id,source_doc_id,unit_id,source_quote,locator_json,supersedes_evidence_id,operator,created_at) VALUES(?,?,?,?,?,?,?,NULL,?,?) ON CONFLICT(project_id,lot_id,evidence_id) DO UPDATE SET source_doc_id=excluded.source_doc_id,unit_id=excluded.unit_id,source_quote=excluded.source_quote,locator_json=excluded.locator_json', [(*t, actor.operator, now) for t, _ in ep])
        facts = [f for _, f in ep]
        good_eids = {f['evidence_id'] for f in facts}
        conn.executemany('UPDATE evidences SET locator_json=? WHERE project_id=? AND lot_id=? AND evidence_id=?', [(json_dump({**e['loc'], 'active': False, 'invalidated_reason': 'superseded_by_new_verification', 'invalidated_at': now}), pid, lid, e['evidence_id']) for e in ev_rows_all if str(e['loc'].get('file_id') or '') == fid and e['evidence_id'] not in good_eids and bool(e['loc'].get('active', True))])
        cinfo = [{'file_id': fid, 'vendor_id': vid, 'req_id': x['req_id'], 'page': int(x['page']), 'model': x['model'], 'quote': x['quote'], 'reason': x['reason'], 'verdict': x['verdict']} for x in bad]
        uinfo = [{'file_id': fid, 'vendor_id': vid, 'page': int(u['page']), 'unit_id': str(u['unit_id'])} for u in un_f]
        conflicts_out.extend(cinfo)
        unread_out.extend(uinfo)
        risks = [{'code': 'VENDOR_EVIDENCE_CONFLICT' if c['verdict'] in {'conflict', 'unsatisfied'} else 'VENDOR_EVIDENCE_UNDETERMINED', 'req_id': c['req_id'], 'page': c['page'], 'model': c['model'], 'summary': c['reason'][:200]} for c in cinfo]
        risks += [{'code': 'VENDOR_SCAN_UNREAD', 'page': u['page'], 'summary': f'第{u['page']}页为无字扫描页未获得文字证据，待补可读件或人工核对'} for u in uinfo]
        by_req, cov = _group_facts(facts)
        state_file = 'qualified' if facts and (not cinfo) and (not uinfo) else 'risk'
        rsum = None if state_file == 'qualified' else f'存在 {len(cinfo)} 条冲突/待核匹配、{len(uinfo)} 个未读扫描页，需人工判定后方可视为合格'
        vj = {'verification': {'mode': 'agent', 'result': None, 'baseline_revision': base_nb, 'assignment_revision': cur_assign, 'invocation_log_ids': [], 'coverage_refs': cov, 'verified_facts': facts, 'conflicts': cinfo, 'unread': uinfo, 'work_run': m['run']}, 'preview_error': None}
        conn.execute("UPDATE vendor_files_v11 SET state='superseded' WHERE project_id=? AND lot_id=? AND file_id=? AND revision=?", (pid, lid, fid, row['revision']))
        _insert_vf(conn, {**dict(row), 'revision': new_rev, 'state': state_file, 'requirement_ids_json': json_dump(sorted(by_req)), 'risks_json': json_dump(risks), 'risk_summary': rsum, 'operator': actor.operator, 'created_at': now, 'verification_json': json_dump(vj), 'verified_facts_json': json_dump(facts), 'needs_manual_visual_review': 1 if uinfo else 0, 'error_json': None})
        (qualified if state_file == 'qualified' else risk_files).append(fid)
        verified_reqs.extend(sorted(by_req))
    ev_ids_out = sorted({t[2] for t, _ in all_ep})
    ev_refs_out = [{'evidence_id': f['evidence_id'], 'file_id': f['file_id'], 'vendor_id': f['vendor_id'], 'req_id': f['req_id'], 'page': f['page'], 'model': f['model']} for _, f in all_ep]
    sweep = sweep_stale_vendor_facts(conn, scope, actor.operator)
    ledger = lot_evidence_ledger(conn, scope)
    root = str(projects_root)
    return {'baseline_revision': base_nb, 'chapters': [], 'assignment_revision': cur_assign, 'generation_mode': 'agent', 'qualified_file_ids': sorted(set(qualified)), 'verified_file_ids': sorted(set(qualified)), 'risk_file_ids': sorted(set(risk_files)), 'visible_file_ids': sorted(set(all_files)), 'evidence_ids': ev_ids_out, 'evidence_refs': ev_refs_out, 'verified_req_ids': sorted(set(verified_reqs)), 'conflicts_pending_human': conflicts_out, 'unread_gaps': unread_out, 'unread_count': len(unread_out), 'conflict_count': len(conflicts_out), 'swept_invalidated_evidence_ids': sweep.get('invalidated_evidence_ids') or [], 'active_evidence_ids': ledger.get('active_evidence_ids') or [], 'pending_human_confirmation': bool(conflicts_out or unread_out or sweep.get('invalidated_evidence_ids')), 'llm_invocations_added': 0, 'next_actions': [{'type': 'read_back', 'suggested_command': f'tw --root {root} --json vendors verify-report -p {pid} -l {lid} --vendor <原厂ID>'}, {'type': 'reconcile', 'suggested_command': f'tw --root {root} --json vendors reconcile -p {pid} -l {lid}'}]}
def _verify_extra(conn: Any, scope: Any, m: dict) -> dict[str, Any]:
    fr = m.get('last_finish_receipt') or {}
    out = {k: fr[k] for k in ('evidence_ids', 'evidence_refs', 'qualified_file_ids', 'risk_file_ids', 'verified_req_ids', 'conflicts_pending_human', 'unread_gaps', 'assignment_revision') if k in fr}
    led = lot_evidence_ledger(conn, scope)
    out.update({'active_evidence_ids': led['active_evidence_ids'], 'invalidated_evidence_ids': led['invalidated_evidence_ids'], 'active_evidence_count': led['active_count'], 'stale_evidence_count': led['stale_count']})
    return out
register_work_domain(WorkDomain('vendors.match', 'vendors.match/1', dict, source_optional=True, prepare_hook=_match_prepare, packet_hook=_match_packet, check_part=_match_check, publish_domain=_match_publish, read_extra=_match_extra))
register_work_domain(WorkDomain('vendors.verify', 'vendors.verify/1', dict, allow_unread=True, prepare_hook=_verify_prepare, packet_hook=_verify_packet, check_part=_verify_check, publish_domain=_verify_publish, read_extra=_verify_extra))
