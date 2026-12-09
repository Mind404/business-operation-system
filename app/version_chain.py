# -*- coding: utf-8 -*-
"""v17.8.7 版本全链路服务。

一条版本主线：
需求工单（登记/评审/方案） -> 版本规划（需求范围） -> WBS（需求展开成父任务）
-> 部门测试（转测单/被测文件/执行/缺陷） -> 版本发布评审。

这里只放跨插件读取和“WBS 发起转测”这一段的落库逻辑，路由层负责权限和跳转。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime

from flask import current_app
from plugin_system import get_plugin_db


def _now():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _main_db():
    con = sqlite3.connect(current_app.config['DATABASE'], timeout=5.0)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA busy_timeout = 5000')
    return con


def _rows(cur):
    return [dict(r) for r in cur.fetchall()]


def _chunks(items, n=800):
    items = list(items)
    for i in range(0, len(items), n):
        yield items[i:i + n]


def _demand_db():
    try:
        return get_plugin_db('demand_order')
    except Exception:
        return None


def _ensure_cross_plugin_schema():
    """版本页可能先于需求工单/部门测试被打开：先补齐本版新增列，避免老库 500。"""
    try:
        from plugins.demand_order import routes as demand_routes
        demand_routes._ensure_tables()
    except Exception:
        pass
    try:
        from test_design import ensure as ensure_test_design
        ensure_test_design()
    except Exception:
        pass


def demands_of_version(version_no, product_code='', include_closed=False):
    """版本范围内的需求工单。默认排除“已关闭/评审不做”的需求。"""
    _ensure_cross_plugin_schema()
    con = _demand_db()
    if con is None or not (version_no or '').strip():
        return []
    sql = ('SELECT id, no, title, description, acceptance, status, review_result, priority, '
           'demand_type, source, product_code, lead_group, dev_group, dev_owner, owner, scheme_owner, '
           'version_no, version_product, expected_date, created_at, '
           '(SELECT s.dev_plan FROM demand_order_schemes s WHERE s.order_id=demand_order_orders.id '
           ' AND s.is_current=1 ORDER BY s.id DESC LIMIT 1) AS dev_plan, '
           '(SELECT s.change_scope FROM demand_order_schemes s WHERE s.order_id=demand_order_orders.id '
           ' AND s.is_current=1 ORDER BY s.id DESC LIMIT 1) AS change_scope '
           'FROM demand_order_orders WHERE version_no=?')
    params = [version_no.strip()]
    if (product_code or '').strip():
        # v17.8.20：版本号可能跨产品重复，空 version_product 不能再把所有产品的同号需求
        # 都算进来；只有在需求自身 product_code 也匹配时才按历史数据兼容。
        sql += (" AND (version_product=?"
                " OR (COALESCE(version_product,'')='' AND COALESCE(product_code,'')=?))")
        params.extend([product_code.strip(), product_code.strip()])
    sql += ' ORDER BY id'
    rows = _rows(con.execute(sql, tuple(params)))
    if include_closed:
        return rows
    closed_status = {'已关闭'}
    closed_review = {'不做', '不通过', '驳回', '已拒绝'}
    return [r for r in rows
            if (r.get('status') or '') not in closed_status
            and (r.get('review_result') or '') not in closed_review]


def demand_version_map(demand_nos):
    """按需求单号取它当前所在的版本，供 WBS 任务“跟随需求”使用。"""
    nos = [x for x in dict.fromkeys(demand_nos or []) if x]
    if not nos:
        return {}
    con = _demand_db()
    if con is None:
        return {}
    out = {}
    for part in _chunks(nos):
        marks = ','.join('?' * len(part))
        rows = con.execute(
            'SELECT no, version_no, version_product FROM demand_order_orders WHERE no IN (%s)' % marks,
            tuple(part)).fetchall()
        for r in rows:
            out[r['no']] = {'version_no': r['version_no'] or '',
                            'version_product': r['version_product'] or ''}
    return out


def wbs_tasks_of_demands(demand_nos):
    """按需求单号取 WBS 任务。返回全部层级，调用方自行决定父/叶口径。"""
    nos = [x for x in dict.fromkeys(demand_nos or []) if x]
    if not nos:
        return []
    con = _main_db()
    try:
        out = []
        for part in _chunks(nos):
            marks = ','.join('?' * len(part))
            rows = con.execute(
                'SELECT id, project_id, wbs_code, parent_id, name, owner, collaborators, status, progress, '
                'approval_status, demand_no, version_no, version_product, COALESCE(version_mode,"demand") AS version_mode '
                'FROM wbs_tasks WHERE demand_no IN (%s) ORDER BY project_id, sort_order, id' % marks,
                tuple(part)).fetchall()
            out.extend(dict(r) for r in rows)
        return out
    finally:
        con.close()


def wbs_summary(demand_nos):
    """版本 WBS 进度：按“叶子任务”统计，父任务只是汇总，避免重复计数。"""
    tasks = wbs_tasks_of_demands(demand_nos)
    parents = {t['id'] for t in tasks if any(x.get('parent_id') == t['id'] for x in tasks)}
    leaves = [t for t in tasks if t['id'] not in parents]
    done_status = {'已完成', '已取消'}
    by_demand = {}
    for t in leaves:
        d = by_demand.setdefault(t.get('demand_no') or '', {'total': 0, 'done': 0, 'pending': 0,
                                                            'pending_approval': 0, 'owners': []})
        d['total'] += 1
        if (t.get('status') or '') in done_status:
            d['done'] += 1
        else:
            d['pending'] += 1
            if t.get('owner') and t['owner'] not in d['owners']:
                d['owners'].append(t['owner'])
        if (t.get('approval_status') or '已通过') == '待审批':
            d['pending_approval'] += 1
    total = len(leaves)
    done = sum(1 for t in leaves if (t.get('status') or '') in done_status)
    return {
        'tasks': leaves,
        'all_tasks': tasks,
        'total': total,
        'done': done,
        'pending': total - done,
        'percent': int(round(done * 100.0 / total)) if total else 0,
        'by_demand': by_demand,
        'pending_approval': sum(1 for t in leaves if (t.get('approval_status') or '已通过') == '待审批'),
    }


def test_batches_of_version(version_no, product_code=''):
    try:
        con = get_plugin_db('quality_testing')
        rows = con.execute(
            'SELECT id, batch_no, name, version_no, product_code, status, total, passed, failed, '
            'blocked, conclusion, created_at, completed_at, round_id, campaign_id '
            'FROM dt_batches WHERE version_no=? AND COALESCE(product_code,"")=? ORDER BY id DESC',
            (version_no or '', product_code or '')).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []


def version_snapshot(version_no, product_code=''):
    """版本详情总控台用的四段快照。只读，不改数据。"""
    demands = demands_of_version(version_no, product_code)
    regression_only = False
    regression_reason = ''
    version_meta = {}
    try:
        vcon = get_plugin_db('version_plan')
        vrow = vcon.execute('SELECT * FROM version_plan_versions '
                            'WHERE version_no=? AND COALESCE(product_code,"")=?',
                            (version_no, product_code or '')).fetchone()
        if vrow:
            version_meta = dict(vrow)
            regression_only = bool(int(version_meta.get('regression_only') or 0))
            regression_reason = version_meta.get('regression_reason') or ''
    except Exception:
        version_meta = {}
    wbs = wbs_summary([d['no'] for d in demands])
    batches = test_batches_of_version(version_no, product_code)
    done_batches = [b for b in batches if (b.get('status') or '') in ('测试完成', '已完成')]
    accepted = [d for d in demands if (d.get('status') or '') in ('验收通过', '已发布')]
    published = [d for d in demands if (d.get('status') or '') == '已发布']
    demand_state = {
        'total': len(demands),
        'accepted': len(accepted),
        'published': len(published),
        'percent': int(round(len(accepted) * 100.0 / len(demands))) if demands else 0,
    }
    no_wbs = [d['no'] for d in demands if (wbs['by_demand'].get(d['no']) or {}).get('total', 0) == 0]
    unfinished = []
    for d in demands:
        s = wbs['by_demand'].get(d['no']) or {}
        if s.get('pending', 0):
            unfinished.append({'no': d['no'], 'title': d['title'], 'pending': s.get('pending', 0),
                               'owners': s.get('owners') or []})
    case_total = sum(int(b.get('total') or 0) for b in batches)
    case_executed = sum(int(b.get('passed') or 0) + int(b.get('failed') or 0) + int(b.get('blocked') or 0)
                       for b in batches)
    test_state = {
        'total': len(batches),
        'done': len(done_batches),
        'percent': int(round(case_executed * 100.0 / case_total)) if case_total else 0,
        'done_percent': int(round(len(done_batches) * 100.0 / len(batches))) if batches else 0,
        'case_total': case_total,
        'case_executed': case_executed,
        'latest': batches[0] if batches else None,
        'done_batches': done_batches,
    }
    version_status = (version_meta.get('status') or '').strip()
    version_exists = bool(version_meta)
    scope_ready = (bool(demands) or regression_only) and not no_wbs and not unfinished and not wbs['pending_approval']
    transfer_ready = scope_ready and version_exists and version_status in ('开发中', '测试中')
    if not version_exists:
        transfer_blocker = ('版本规划里找不到 %s · %s；请先在产品版本规划里建立该版本'
                            % (product_code or '未指定产品', version_no or '未选择版本'))
    elif version_status in ('已发布', '已归档'):
        transfer_blocker = ('版本当前是「%s」，已进入发布/归档阶段，不能再发起转测；'
                            '如需补测请新建补测版本' % version_status)
    elif version_status == '待发布评审':
        transfer_blocker = ('版本当前是「待发布评审」，测试已完成并进入发布流程，不再发起新转测；'
                            '如需补测请在已有任务内新建补测迭代')
    elif version_status not in ('开发中', '测试中'):
        transfer_blocker = ('版本当前是「%s」，先在版本规划里流转到「开发中」再发起转测'
                            % (version_status or '未知'))
    elif not demands and not regression_only:
        transfer_blocker = '版本里还没有需求，先在版本规划里加入需求；纯回归版本请在版本元数据里显式标记'
    elif no_wbs:
        transfer_blocker = '%d 条需求还没有 WBS 交付任务' % len(no_wbs)
    elif wbs['pending_approval']:
        transfer_blocker = '%d 个 WBS 执行任务还在待审批' % wbs['pending_approval']
    elif unfinished:
        transfer_blocker = '%d 条需求还有 %d 个 WBS 任务未完成' % (
            len(unfinished), sum(x['pending'] for x in unfinished))
    else:
        transfer_blocker = ''
    return {
        'demands': demands,
        'demand_state': demand_state,
        'wbs': wbs,
        'no_wbs': no_wbs,
        'unfinished': unfinished,
        'test_state': test_state,
        'transfer_ready': transfer_ready,
        'scope_ready': scope_ready,
        'transfer_blocker': transfer_blocker,
        'version_meta': version_meta,
        'version_status': version_status,
        'version_exists': version_exists,
        'regression_only': regression_only,
        'regression_reason': regression_reason,
    }


def _ensure_campaign(version_no, product_code, operator):
    """一个产品+版本尽量只用一个测试任务；归档的测试任务不复用。"""
    Q = _qt()
    rows = Q.q('SELECT * FROM %s WHERE COALESCE(product_code,"")=? AND COALESCE(target_version,"")=? '
               'AND COALESCE(archived_at,"")="" ORDER BY id DESC'
               % Q.t('qt_campaigns'), (product_code or '', version_no or ''))
    if rows:
        return dict(rows[0]), False
    name = '%s · %s 版本转测' % (product_code or '产品', version_no)
    cid = Q.run('INSERT INTO %s(name, product_code, target_version, owner, description, plan_release_date, '
                'status, created_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)'
                % Q.t('qt_campaigns'),
                (name, product_code or '', version_no, operator, '由 WBS 版本交付发起转测自动创建',
                 '', 'active', operator, _now(), _now()))
    return dict(Q.one('SELECT * FROM %s WHERE id=?' % Q.t('qt_campaigns'), (cid,))), True


def _ensure_round(cid, version_no, operator, start_date='', end_date='', pure_regression=0, pure_reason=''):
    Q = _qt()
    rows = Q.q('SELECT * FROM %s WHERE campaign_id=? AND COALESCE(version_no,"")=? ORDER BY id DESC'
               % Q.t('qt_rounds'), (cid, version_no or ''))
    if rows:
        r = dict(rows[0])
        if (r.get('status') or '') in ('已完成', '已归档'):
            raise ValueError('该版本在这个测试任务里已经完成过测试；如需补测，请先在部门测试里新建补测迭代')
        # WBS 自动转测常早于产品负责人补周期；用版本规划的提测日/发布日回填，避免接测门禁永远缺“测试周期”。
        changed = False
        if start_date and not (r.get('start_date') or ''):
            r['start_date'] = start_date; changed = True
        if end_date and not (r.get('end_date') or ''):
            r['end_date'] = end_date; changed = True
        if pure_regression and not int(r.get('pure_regression') or 0):
            r['pure_regression'] = 1; changed = True
            if pure_reason:
                r['pure_regression_reason'] = pure_reason
        if changed:
            Q.run('UPDATE %s SET start_date=?, end_date=?, pure_regression=?, pure_regression_reason=?, '
                  'updated_at=? WHERE id=?'
                  % Q.t('qt_rounds'), (r.get('start_date') or '', r.get('end_date') or '',
                                      int(r.get('pure_regression') or 0), r.get('pure_regression_reason') or '',
                                      _now(), int(r['id'])))
        return r, False
    no = (Q.one('SELECT COALESCE(MAX(iteration_no),0)+1 AS n FROM %s WHERE campaign_id=?' % Q.t('qt_rounds'),
                (cid,)) or {}).get('n') or 1
    rid = Q.run('INSERT INTO %s(campaign_id, name, description, iteration_no, version_no, is_release, '
                'start_date, end_date, pure_regression, pure_regression_reason, status, created_by, created_at, updated_at) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)' % Q.t('qt_rounds'),
                (cid, '%s 转测' % version_no, '由 WBS 版本交付发起转测自动创建', no, version_no, 1,
                 start_date or '', end_date or '', int(pure_regression or 0), pure_reason or '',
                 '准备中', operator, _now(), _now()))
    return dict(Q.one('SELECT * FROM %s WHERE id=?' % Q.t('qt_rounds'), (rid,))), True


def _ensure_requirements(cid, demands, operator):
    Q = _qt()
    ids = []
    for d in demands:
        demand_no = (d.get('no') or '').strip()
        if not demand_no:
            continue
        row = Q.one('SELECT * FROM %s WHERE campaign_id=? AND demand_no=? AND deleted_at IS NULL'
                    % Q.t('qt_requirements'), (cid, demand_no))
        req_type = '性能' if '性能' in (d.get('demand_type') or '') else '功能'
        module = (d.get('lead_group') or d.get('dev_group') or d.get('product_code') or '未分模块').strip()
        values = {
            'title': d.get('title') or demand_no,
            'description': d.get('description') or '',
            'priority': d.get('priority') or '',
            'req_type': req_type,
            'source': (d.get('source') or '需求工单').strip(),
            'system_type': '移动通信',
            'module': module,
            'developer': d.get('dev_owner') or '',
            'acceptance': d.get('acceptance') or '',
            'dev_plan': d.get('dev_plan') or '',
            'change_scope': d.get('change_scope') or '',
            'demand_id': int(d.get('id') or 0),
        }
        if row:
            rid = row['id']
            Q.run('UPDATE %s SET title=?, description=?, priority=?, req_type=?, source=?, system_type=?, '
                  'module=?, developer=?, acceptance=?, dev_plan=?, change_scope=?, demand_id=?, updated_at=? WHERE id=?'
                  % Q.t('qt_requirements'),
                  (values['title'], values['description'], values['priority'], values['req_type'],
                   values['source'], values['system_type'], values['module'], values['developer'],
                   values['acceptance'], values['dev_plan'], values['change_scope'],
                   values['demand_id'], _now(), rid))
        else:
            code = demand_no
            rid = Q.run('INSERT INTO %s(campaign_id, code, title, description, priority, req_type, source, '
                        'system_type, module, developer, tester, acceptance, dev_plan, change_scope, demand_no, '
                        'demand_id, created_at, updated_at) '
                        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)' % Q.t('qt_requirements'),
                        (cid, code, values['title'], values['description'], values['priority'],
                         values['req_type'], values['source'], values['system_type'], values['module'],
                         values['developer'], '', values['acceptance'], values['dev_plan'],
                         values['change_scope'], demand_no, values['demand_id'], _now(), _now()))
        ids.append(int(rid))
    return ids


def _ensure_bundle(cid, rid, version_no, operator):
    Q = _qt()
    row = Q.one('SELECT * FROM %s WHERE round_id=? AND status="有效" ORDER BY id DESC'
                % Q.t('qt_transfer_bundles'), (rid,))
    if row:
        return dict(row), False
    bid = Q.run('INSERT INTO %s(bundle_no, campaign_id, round_id, version_no, status, external_link, '
                'external_note, note, created_by, created_at) VALUES (?,?,?,?,"有效","","",?,?,?)'
                % Q.t('qt_transfer_bundles'),
                (Q.next_bundle_no(cid), cid, rid, version_no,
                 '由 WBS 版本交付发起转测自动创建；请在部门测试上传被测文件', operator, _now()))
    return dict(Q.one('SELECT * FROM %s WHERE id=?' % Q.t('qt_transfer_bundles'), (bid,))), True


def _ensure_transfer(rid, req_ids, bundle_id, version_no, operator):
    Q = _qt()
    old = Q.transfer_of(rid) or {}
    merged = list(dict.fromkeys([int(x) for x in (json.loads(old.get('new_feature_req_ids') or '[]') if old else [])] + req_ids))
    lines = ['需求工单自动带入，共 %d 条：' % len(merged)]
    reqs = Q.q('SELECT code, title FROM %s WHERE id IN (%s)' % (Q.t('qt_requirements'), ','.join('?' * len(merged))),
               tuple(merged)) if merged else []
    lines += ['- %s %s' % (r['code'], r['title']) for r in reqs[:20]]
    if len(reqs) > 20:
        lines.append('- 其余 %d 条见测试范围' % (len(reqs) - 20))
    if old:
        Q.run('UPDATE %s SET bundle_id=?, software_version=?, new_features=?, new_feature_req_ids=?, updated_by=?, updated_at=? '
              'WHERE round_id=?' % Q.t('qt_transfers'),
              (bundle_id, version_no, '\n'.join(lines), json.dumps(merged), operator, _now(), rid))
    else:
        Q.run('INSERT INTO %s(round_id, bundle_id, software_version, hw_sn, download_url, product_manager, test_manager, '
              'new_features, new_feature_req_ids, regression_defects, regression_defect_nos, basic_features, '
              'basic_feature_req_ids, focus_points, sections_json, confirm_status, updated_by, updated_at) '
              'VALUES (?,?,?,"","","","",?,?,"","","","","","",?,?,?)' % Q.t('qt_transfers'),
              (rid, bundle_id, version_no, '\n'.join(lines), json.dumps(merged), '待研发确认', operator, _now()))
    return merged


def _bind_round_requirements(rid, req_ids):
    Q = _qt()
    for rid_req in req_ids:
        exists = Q.one('SELECT id FROM %s WHERE round_id=? AND requirement_id=?' % Q.t('qt_iter_reqs'),
                       (rid, rid_req))
        if not exists:
            Q.run('INSERT INTO %s(round_id, requirement_id, covered, updated_at) VALUES (?,?,0,?)'
                  % Q.t('qt_iter_reqs'), (rid, rid_req, _now()))


def _qt():
    from plugins.quality_testing import qt_db as Q
    return Q


def create_version_transfer(version_no, product_code, operator, confirm=False):
    """WBS 发起版本转测。返回 dict；confirm=False 只做门禁和预览，不落库。"""
    version_no = (version_no or '').strip()
    product_code = (product_code or '').strip()
    if not version_no:
        raise ValueError('请选择要转测的版本')
    snap = version_snapshot(version_no, product_code)
    if not snap['transfer_ready']:
        raise ValueError(snap['transfer_blocker'] or '版本还不满足转测条件')
    vcon = get_plugin_db('version_plan')
    try:
        v = vcon.execute('SELECT * FROM version_plan_versions WHERE version_no=? AND COALESCE(product_code,"")=?',
                         (version_no, product_code)).fetchone()
    except Exception:
        v = None
    if v is None:
        raise ValueError('版本规划里找不到 %s · %s' % (product_code or '未指定产品', version_no))
    v = dict(v)
    if (v.get('status') or '') not in ('开发中', '测试中'):
        raise ValueError('版本当前是「%s」，先流转到「开发中」再发起转测' % (v.get('status') or '未知'))
    if not confirm:
        return {'preview': True, 'snapshot': snap, 'version': v}

    Q = _qt()
    campaign, created_campaign = _ensure_campaign(version_no, product_code, operator)
    test_start = (v.get('test_date') or '').strip()
    test_end = (v.get('release_date') or '').strip()
    if test_start and test_end and test_end < test_start:
        test_end = ''
    rid_row, created_round = _ensure_round(campaign['id'], version_no, operator, test_start, test_end,
                                           1 if v.get('regression_only') else 0,
                                           v.get('regression_reason') or '')
    req_ids = _ensure_requirements(campaign['id'], snap['demands'], operator)
    if not req_ids and not int(v.get('regression_only') or 0):
        raise ValueError('没有把任何需求带入部门测试')
    # 需求工单测试方案里录入的用例，转测时复制成该版本测试任务的快照。
    # 这是跨插件同步而不是二次录入：部门测试直接拿到同一批用例。
    try:
        from test_design import copy_to_campaign
        for demand, req_id in zip(snap['demands'], req_ids):
            copy_to_campaign(demand, campaign['id'], req_id, operator)
            # v17.8.10.0：方案里的定制用例复制到测试任务后，必须同时挂进本轮范围。
            # 否则转测单自动带了用例，执行页却“范围 0 条”，完成迭代也会被拦住。
            for case in Q.q('SELECT id FROM %s WHERE campaign_id=? AND requirement_id=? AND deleted_at IS NULL'
                            % Q.t('qt_cases'), (campaign['id'], req_id)):
                if not Q.one('SELECT 1 FROM %s WHERE round_id=? AND case_id=?' % Q.t('qt_iter_cases'),
                              (rid_row['id'], case['id'])):
                    Q.run('INSERT INTO %s(round_id, case_id, created_at) VALUES (?,?,?)'
                          % Q.t('qt_iter_cases'), (rid_row['id'], case['id'], _now()))
    except Exception as exc:
        raise ValueError('测试用例同步到部门测试失败：%s' % exc)
    # 纯回归版本没有需求，测试方案里也没有可复制的需求用例；默认带入该产品的基础回归套件，
    # 否则接测门禁会因“用例 0 条”卡死，纯回归永远接不了测。
    if int(v.get('regression_only') or 0) and not req_ids:
        try:
            for case in Q.q('SELECT id FROM %s WHERE COALESCE(product_code,"")=? AND case_kind="baseline" '
                            'AND COALESCE(status,"active")="active" AND deleted_at IS NULL ORDER BY id'
                            % Q.t('qt_cases'), (product_code or '',)):
                if not Q.one('SELECT 1 FROM %s WHERE round_id=? AND case_id=?' % Q.t('qt_iter_cases'),
                              (rid_row['id'], case['id'])):
                    Q.run('INSERT INTO %s(round_id, case_id, created_at) VALUES (?,?,?)'
                          % Q.t('qt_iter_cases'), (rid_row['id'], case['id'], _now()))
        except Exception as exc:
            raise ValueError('纯回归基础用例带入失败：%s' % exc)
    bundle, created_bundle = _ensure_bundle(campaign['id'], rid_row['id'], version_no, operator)
    merged = _ensure_transfer(rid_row['id'], req_ids, bundle['id'], version_no, operator)
    _bind_round_requirements(rid_row['id'], merged)
    Q.sync_round(rid_row['id'])

    batch = Q.one('SELECT * FROM %s WHERE round_id=? ORDER BY id DESC' % Q.t('dt_batches'),
                  (rid_row['id'],))
    status_changed = False
    # v17.8.9.0：提交转测只生成转测单，不直接把版本改成「测试中」。
    # 版本状态在测试负责人接测确认后由部门测试写回，保证「未接测不放行」。
    try:
        vcon.execute('INSERT INTO version_plan_logs(obj_type, obj_no, action, detail, operator, created_at) '
                     'VALUES (?,?,?,?,?,?)',
                     ('version', version_no, '提交版本转测',
                      '已生成转测单，等待研发确认与测试接测：%s / 批次 %s'
                      % (campaign['name'], (batch or {}).get('batch_no') or ''),
                      operator, _now()))
    except Exception:
        pass
    vcon.commit()
    return {
        'preview': False,
        'snapshot': snap,
        'campaign': campaign,
        'round': dict(Q.one('SELECT * FROM %s WHERE id=?' % Q.t('qt_rounds'), (rid_row['id'],))),
        'bundle': bundle,
        'batch': dict(batch) if batch else None,
        'created_campaign': created_campaign,
        'created_round': created_round,
        'created_bundle': created_bundle,
        'status_changed': status_changed,
    }
