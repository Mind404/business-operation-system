# -*- coding: utf-8 -*-
"""需求测试方案服务（v17.8.8.0）

设计口径
--------
1. 测试用例只在一个地方录入：需求工单「测试方案」页。
2. 落库位置复用部门测试的公共资产库（dept_testing.qt_requirements / qt_cases，
   campaign_id=0），因此部门测试、测试资产库、需求工单看到的是同一批数据。
3. 版本转测时，把公共资产库里的需求、测试点、用例按版本复制一份快照到测试任务，
   部门测试不需要再次手工录入；复制以 ref_code 幂等，重复转测不会产生重复用例。

本模块不依赖 Flask，只做数据访问；调用方负责权限、状态与提示。
"""
from datetime import datetime

from plugins.dept_testing import qt_db as Q


def now():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _order_value(order, key, default=''):
    if order is None:
        return default
    try:
        value = order[key]
    except Exception:
        value = default
    return default if value is None else value


def ensure():
    """确保部门测试库已建表，并补齐测试方案需要的列。"""
    Q.ensure()
    return Q


def _requirement_row(order):
    order_id = int(_order_value(order, 'id', 0) or 0)
    demand_no = (_order_value(order, 'no', '') or '').strip()
    if not order_id and not demand_no:
        return None
    if order_id:
        row = Q.one('SELECT * FROM %s WHERE campaign_id=0 AND deleted_at IS NULL AND demand_id=? '
                    'ORDER BY id DESC LIMIT 1' % Q.t('qt_requirements'), (order_id,))
        if row:
            return row
    if demand_no:
        return Q.one('SELECT * FROM %s WHERE campaign_id=0 AND deleted_at IS NULL AND demand_no=? '
                     'ORDER BY id DESC LIMIT 1' % Q.t('qt_requirements'), (demand_no,))
    return None


def requirement_for(order):
    """返回需求对应的公共资产需求行；不存在时返回 None。

    v17.11.6.0：需求详情页一个请求里要调 4 次（方案/测试方案/闭环卡各算一遍），
    这里按需求编号在请求内缓存一份，写操作（sync_demand_requirement）会清掉缓存。
    """
    ensure()
    key = None
    try:
        oid = int(_order_value(order, 'id', 0) or 0)
        no = (_order_value(order, 'no', '') or '').strip()
        key = ('req_for', oid, no)
    except Exception:
        key = None
    if not key:
        return _requirement_row(order)
    return _memo(key, lambda: _requirement_row(order))


def _memo(key, fn):
    try:
        from flask import g, has_request_context
        if has_request_context():
            store = getattr(g, '_td_memo', None)
            if store is None:
                store = {}
                g._td_memo = store
            if key in store:
                return store[key]
            val = fn()
            store[key] = val
            return val
    except Exception:
        pass
    return fn()


def memo_clear():
    try:
        from flask import g, has_request_context
        if has_request_context():
            g._td_memo = {}
    except Exception:
        pass


def sync_demand_requirement(order, scheme=None, actor=''):
    """把需求信息与实现方案同步到公共资产库，返回需求 id。
    memo_clear()   # v17.11.6.0：有写操作先作废本请求的只读缓存

    需求工单是需求与方案的唯一编辑入口；这里只做投影，不反向覆盖工单。
    """
    ensure()
    order_id = int(_order_value(order, 'id', 0) or 0)
    demand_no = (_order_value(order, 'no', '') or '').strip()
    title = (_order_value(order, 'title', '') or '').strip() or demand_no or ('需求 #%s' % order_id)
    if not order_id and not demand_no:
        raise ValueError('需求缺少 id/单号，不能同步测试方案')

    row = _requirement_row(order)
    scheme = scheme or {}
    dev_plan = (_order_value(scheme, 'dev_plan', '') or '').strip()
    if not dev_plan and row:
        dev_plan = (row.get('dev_plan') or '').strip()
    change_scope = (_order_value(scheme, 'change_scope', '') or '').strip()
    if not change_scope and row:
        change_scope = (row.get('change_scope') or '').strip()
    test_owner = (_order_value(order, 'test_plan_owner', '') or '').strip()
    req_type = '性能' if '性能' in (_order_value(order, 'demand_type', '') or '') else '功能'
    module = ((_order_value(order, 'lead_group', '') or _order_value(order, 'dev_group', '')
               or _order_value(order, 'product_code', '') or '未分模块').strip())
    values = {
        'code': demand_no or ('DO-%s' % order_id),
        'title': title,
        'description': (_order_value(order, 'description', '') or '').strip(),
        'priority': (_order_value(order, 'priority', '') or '中').strip(),
        'req_type': req_type,
        'source': (_order_value(order, 'source', '') or '需求工单').strip(),
        'system_type': '',
        'module': module[:80],
        'developer': (_order_value(order, 'dev_owner', '') or '').strip(),
        'tester': test_owner,
        'acceptance': (_order_value(order, 'acceptance', '') or '').strip(),
        'dev_plan': dev_plan,
        'change_scope': change_scope,
        'demand_no': demand_no,
        'demand_id': order_id,
    }
    if row:
        Q.run('UPDATE %s SET code=?, title=?, description=?, priority=?, req_type=?, source=?, '
              'system_type=?, module=?, developer=?, tester=?, acceptance=?, dev_plan=?, change_scope=?, '
              'demand_no=?, demand_id=?, updated_at=? WHERE id=? AND campaign_id=0' % Q.t('qt_requirements'),
              (values['code'], values['title'], values['description'], values['priority'],
               values['req_type'], values['source'], values['system_type'], values['module'],
               values['developer'], values['tester'], values['acceptance'], values['dev_plan'],
               values['change_scope'], values['demand_no'], values['demand_id'], now(), row['id']))
        return int(row['id'])
    rid = Q.run('INSERT INTO %s(campaign_id, code, title, description, priority, req_type, source, '
                'system_type, module, developer, tester, acceptance, dev_plan, change_scope, demand_no, demand_id, '
                'created_at, updated_at) VALUES (0,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)'
                % Q.t('qt_requirements'),
                (values['code'], values['title'], values['description'], values['priority'],
                 values['req_type'], values['source'], values['system_type'], values['module'],
                 values['developer'], values['tester'], values['acceptance'], values['dev_plan'],
                 values['change_scope'], values['demand_no'], values['demand_id'], now(), now()))
    return int(rid)


def _case_rows(req_id):
    """本需求自己编写的用例；引用用例单独从 link 表读取。

    v17.11.6.0：需求详情页方案卡与测试方案卡各取一次，按请求缓存（有写操作会清）。
    """
    if not req_id:
        return []
    rows = _memo(('case_rows', int(req_id)), lambda: Q.q(
        'SELECT * FROM %s WHERE requirement_id=? AND campaign_id=0 AND deleted_at IS NULL '
        'ORDER BY id' % Q.t('qt_cases'), (req_id,)))
    return [dict(x) for x in rows]


def _linked_rows(req_id):
    """需求引用的公共用例：只登记关系，不复制用例正文。"""
    rows = _memo(('linked_rows', int(req_id or 0)), lambda: _linked_rows_raw(req_id))
    return [dict(x) for x in rows]


def _linked_rows_raw(req_id):
    if not req_id:
        return []
    rows = Q.q('SELECT l.id AS link_id, l.link_source, c.* FROM %s l JOIN %s c ON c.id=l.case_id '
               'WHERE l.requirement_id=? AND l.deleted_at IS NULL AND c.deleted_at IS NULL '
               'ORDER BY l.id' % (Q.t('qt_req_case_links'), Q.t('qt_cases')), (req_id,))
    out = []
    for row in rows:
        item = dict(row)
        item['is_linked'] = True
        item['source_requirement_id'] = int(item.get('requirement_id') or 0)
        item['requirement_id'] = req_id
        item['ref_code'] = item.get('code') or ''
        out.append(item)
    return out


def linked_case_ids(req_id):
    """当前需求已引用的公共用例 id 集合（v17.11.4.9：列表标「已引用」用）。"""
    if not req_id:
        return set()
    rows = Q.q('SELECT case_id FROM %s WHERE requirement_id=? AND deleted_at IS NULL'
               % Q.t('qt_req_case_links'), (int(req_id),))
    return {int(r['case_id']) for r in rows}


# v17.11.3.1：锁定前的完整性口径只此一处（标题/优先级/步骤/预期，前置条件可空）。
# 原来界面用「已锁定条数」判能否锁定，等于锁定要求自己先锁上，按钮永远点不动。
CASE_REQUIRED = ('title', 'priority', 'steps', 'expected')
CASE_REQUIRED_LABEL = '标题/优先级/步骤/预期'


def case_complete(case):
    return all((case.get(k) or '').strip() for k in CASE_REQUIRED)


def case_missing(case):
    return [k for k in CASE_REQUIRED if not (case.get(k) or '').strip()]


def cases_for(order):
    """返回需求下的用例：自己编写的 + 从用例库引用的。"""
    ensure()
    req = requirement_for(order)
    if not req:
        return []
    own = _case_rows(req['id'])
    own_ids = {int(c['id']) for c in own}
    links = [c for c in _linked_rows(req['id']) if int(c.get('id') or 0) not in own_ids]
    return own + links


def summary_for(order):
    """返回版本规划/详情页需要的只读摘要；引用用例按已锁定资产计入。"""
    ensure()
    req = requirement_for(order)
    cases = cases_for(order) if req else []
    locked = [c for c in cases if c.get('is_linked') or (c.get('design_status') or '') == 'locked']
    return {
        'requirement_id': int(req['id']) if req else 0,
        'dev_plan': (req.get('dev_plan') or '') if req else '',
        'change_scope': (req.get('change_scope') or '') if req else '',
        'test_scope': (req.get('test_scope') or '') if req else '',
        'qa_test_points': (req.get('qa_test_points') or '') if req else '',
        'test_plan_note': (req.get('test_plan_note') or '') if req else '',
        'case_count': len(cases),
        # v17.8.22：需求详情/版本页读的是 custom_count，这里补别名，避免 KPI 显示空白
        'custom_count': len(cases),
        'custom_cases': cases,
        'locked_count': len(locked),
        'locked': bool(cases) and len(locked) == len(cases),
        'cases': cases,
        'refs': [],
        'ref_count': 0,
        'drift': [],
        'case_total': len(cases),
        'complete_count': len([c for c in cases if case_complete(c)]),
        'incomplete_count': len([c for c in cases if not case_complete(c)]),
    }


def _clean(form, key, limit=4000):
    return (form.get(key) or '').strip()[:limit]


def _case_module(order, req, form):
    """需求用例模块：只允许已由管理员启用的模块，不接受表单临时造模块。"""
    product_code = (_order_value(order, 'product_code', '') or '').strip()
    name = _clean(form, 'module', 80)
    if name:
        m = Q.module_by_name(name, product_code) or Q.module_by_name(name)
        if not m:
            raise ValueError('模块「%s」不存在，请先在设置页由测试管理员添加' % name)
        if (m.get('status') or 'active') != 'active':
            raise ValueError('模块「%s」已停用，请选择其他模块或联系管理员' % name)
        return int(m['id']), m['name']
    name = (req.get('module') or '').strip() if req else ''
    if not name:
        name = '未分模块'
    m = Q.module_by_name(name, product_code) or Q.module_by_name(name)
    if not m or (m.get('status') or 'active') != 'active':
        m = Q.module_by_name('未分模块', product_code) or Q.module_by_name('未分模块')
    if not m:
        mid = Q.ensure_module('未分模块', actor='system', approved_by='migration')
        return mid, Q.module_by_id(mid)['name']
    return int(m['id']), m['name']


def save_case(order, form, actor='', case_id=0, allow_locked=False):
    """新增或更新一条需求用例；管理员可强制修改已锁定方案并留痕。"""
    ensure()
    req_id = sync_demand_requirement(order)
    req = Q.one('SELECT * FROM %s WHERE id=?' % Q.t('qt_requirements'), (req_id,))
    title = _clean(form, 'title', 300)
    if not title:
        raise ValueError('用例标题必填')
    priority = _clean(form, 'priority', 20) or '中'
    case_type = _clean(form, 'case_type', 40)
    test_env = _clean(form, 'test_env', 80)
    # 用例分类、测试环境允许自由填写，也允许先留空；固定测试方案时再按需要补。
    old_row = None
    if case_id:
        old_row = Q.one('SELECT * FROM %s WHERE id=? AND requirement_id=? AND campaign_id=0 AND deleted_at IS NULL'
                        % Q.t('qt_cases'), (int(case_id), req_id))
        if not old_row:
            raise ValueError('用例不存在或不属于当前需求')
    if old_row and 'module' not in form:
        # 页面已移除所属模块；编辑时保留原模块，不因隐藏字段被改回未分模块。
        module_id, module_name = int(old_row.get('module_id') or 0), old_row.get('module') or '未分模块'
    else:
        module_id, module_name = _case_module(order, req, form)
    design_method = _clean(form, 'design_method', 300)
    if 'design_method' not in form and old_row:
        design_method = old_row.get('design_method') or ''
    product_code = (_order_value(order, 'product_code', '') or '').strip()
    maintainer = (_order_value(order, 'test_plan_owner', '') or actor or '').strip()
    fields = (
        title,
        design_method,
        priority,
        case_type,
        test_env,
        _clean(form, 'precondition', 4000),
        _clean(form, 'steps', 8000),
        _clean(form, 'expected', 4000),
    )
    demand_no = (_order_value(order, 'no', '') or '').strip()
    order_id = int(_order_value(order, 'id', 0) or 0)
    if case_id:
        row = old_row
        if (row.get('design_status') or '') == 'locked' and not allow_locked:
            raise ValueError('测试方案已锁定，不能修改用例；管理员可使用强制修改')
        Q.run('UPDATE %s SET title=?, design_method=?, priority=?, case_type=?, test_env=?, precondition=?, '
              'steps=?, expected=?, demand_no=?, demand_id=?, product_code=?, module=?, module_id=?, '
              'maintainer=COALESCE(NULLIF(maintainer,""),?), updated_at=? WHERE id=?'
              % Q.t('qt_cases'), fields + (demand_no, order_id, product_code, module_name, module_id,
                                            maintainer, now(), int(case_id)))
        Q.refresh_case_hash(int(case_id))
        return int(case_id)
    code = Q.next_code('case')
    new_id = int(Q.run('INSERT INTO %s(campaign_id, code, ref_code, title, requirement_id, point_id, priority, '
                       'case_type, test_env, precondition, steps, expected, design_method, design_status, '
                       'case_kind, demand_no, demand_id, review_status, product_code, module, module_id, '
                       'maintainer, status, origin, created_at, updated_at) '
                       'VALUES (0,?,?,?,?,0,?,?,?,?,?,?,?,?,"requirement",?,?,"draft",?,?,?,?,"active","design",?,?)'
                       % Q.t('qt_cases'),
                       (code, demand_no, title, req_id, priority, case_type, test_env, fields[5],
                        fields[6], fields[7], fields[1], 'draft', demand_no, order_id, product_code,
                        module_name, module_id, maintainer, now(), now())))
    Q.refresh_case_hash(new_id)
    return new_id


def link_library_case(order, case_id, actor=''):
    """把公共用例库中的一条用例“引用”到当前需求。

    只在 qt_req_case_links 登记关系，不复制 qt_cases 行；因此用例库不会因为
    多个需求选择同一条用例而膨胀。转测时才按版本快照复制到测试任务。
    """
    ensure()
    req = sync_demand_requirement(order)
    src = Q.one('SELECT * FROM %s WHERE id=? AND campaign_id=0 AND deleted_at IS NULL'
                % Q.t('qt_cases'), (int(case_id),))
    if not src:
        return 0, '公共用例不存在或已删除'
    if (src.get('status') or 'active') != 'active':
        return 0, '这条公共用例已停用，不能引用'
    rid = int(req or 0)
    if not rid:
        return 0, '当前需求还没有测试方案，不能引用'
    own_dup = Q.one('SELECT id FROM %s WHERE campaign_id=0 AND requirement_id=? AND deleted_at IS NULL '
                    'AND (COALESCE(ref_code,"")=? AND COALESCE(ref_code,"")<>"" OR title=?) '
                    'ORDER BY id LIMIT 1' % Q.t('qt_cases'),
                    (rid, src.get('code') or '', src.get('title') or ''))
    if own_dup:
        return 0, '当前需求已有这条用例，请在原用例上修改或先删除重复项'
    old = Q.one('SELECT id, deleted_at FROM %s WHERE requirement_id=? AND case_id=?'
                % Q.t('qt_req_case_links'), (rid, int(case_id)))
    if old and not old.get('deleted_at'):
        return 0, '这条用例已经引用，无需重复选择'
    if old:
        # 软删过的引用再次选择时复用原行，避免撞 UNIQUE(requirement_id, case_id)。
        Q.run('UPDATE %s SET deleted_at=NULL, link_source=?, content_hash=?, created_by=?, created_at=? WHERE id=?'
              % Q.t('qt_req_case_links'),
              ('library_ref', Q.case_hash(src), actor or '', now(), int(old['id'])))
        return int(old['id']), ''
    link_id = int(Q.run(
        'INSERT INTO %s(requirement_id, case_id, link_source, content_hash, created_by, created_at) '
        'VALUES (?,?,?,?,?,?)' % Q.t('qt_req_case_links'),
        (rid, int(case_id), 'library_ref', Q.case_hash(src), actor or '', now())))
    return link_id, ''


def unlink_library_case(order, case_id, actor=''):
    """移除需求对公共用例的引用，不删除公共库中的原用例。"""
    ensure()
    req = requirement_for(order)
    if not req:
        raise ValueError('测试方案还不存在')
    row = Q.one('SELECT id FROM %s WHERE requirement_id=? AND case_id=? AND deleted_at IS NULL'
                % Q.t('qt_req_case_links'), (int(req['id']), int(case_id)))
    if not row:
        raise ValueError('这条引用不存在或已移除')
    Q.run('UPDATE %s SET deleted_at=?, created_by=COALESCE(NULLIF(created_by,""),?) WHERE id=?'
          % Q.t('qt_req_case_links'), (now(), actor or '', int(row['id'])))
    return True


def delete_case(order, case_id, allow_locked=False, actor=''):
    ensure()
    req = requirement_for(order)
    if not req:
        raise ValueError('测试方案还不存在')
    row = Q.one('SELECT * FROM %s WHERE id=? AND requirement_id=? AND campaign_id=0 AND deleted_at IS NULL'
                % Q.t('qt_cases'), (int(case_id), req['id']))
    if not row:
        raise ValueError('用例不存在或不属于当前需求')
    if (row.get('design_status') or '') == 'locked' and not allow_locked:
        raise ValueError('测试方案已锁定，不能删除用例；管理员可使用强制删除')
    Q.run('UPDATE %s SET deleted_at=?, deleted_by=? WHERE id=?' % Q.t('qt_cases'),
          (now(), actor or '', int(case_id)))


def lock_cases(order):
    """锁定该需求下全部有效用例，返回锁定数量。"""
    ensure()
    req = requirement_for(order)
    if not req:
        return 0
    rows = _case_rows(req['id'])
    ids = [int(c['id']) for c in rows if (c.get('design_status') or '') != 'locked']
    if ids:
        Q.run('UPDATE %s SET design_status="locked", updated_at=? WHERE id IN (%s)'
              % (Q.t('qt_cases'), ','.join('?' * len(ids))), tuple([now()] + ids))
    for c in rows:
        Q.refresh_case_hash(int(c['id']))
    return len(rows)


def _copy_points(shared_req_id, campaign_id, requirement_id):
    """把公共需求下的测试点复制到测试任务，返回旧 id -> 新 id。"""
    mapping = {}
    for p in Q.q('SELECT * FROM %s WHERE campaign_id=0 AND requirement_id=? AND deleted_at IS NULL ORDER BY id'
                 % Q.t('qt_points'), (shared_req_id,)):
        old = Q.one('SELECT id FROM %s WHERE campaign_id=? AND requirement_id=? AND deleted_at IS NULL '
                    'AND title=? ORDER BY id LIMIT 1' % Q.t('qt_points'),
                    (campaign_id, requirement_id, p.get('title') or ''))
        if old:
            mapping[int(p['id'])] = int(old['id'])
            continue
        new_id = Q.run('INSERT INTO %s(campaign_id, code, requirement_id, title, design_method, expected, '
                       'created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)' % Q.t('qt_points'),
                       (campaign_id, Q.next_code('point'), requirement_id, p.get('title') or '',
                        p.get('design_method') or '', p.get('expected') or '', now(), now()))
        mapping[int(p['id'])] = int(new_id)
    return mapping


def copy_to_campaign(order, campaign_id, requirement_id, actor=''):
    """版本转测时复制需求测试资产快照；幂等，重复调用不重复建用例。"""
    ensure()
    shared = requirement_for(order)
    if not shared:
        return {'points': 0, 'cases': 0}
    point_map = _copy_points(int(shared['id']), int(campaign_id), int(requirement_id))
    copied = 0
    for c in cases_for(order):
        old = Q.one('SELECT id FROM %s WHERE campaign_id=? AND requirement_id=? AND deleted_at IS NULL '
                    'AND (ref_code=? OR title=?) ORDER BY id LIMIT 1' % Q.t('qt_cases'),
                    (campaign_id, requirement_id, c.get('code') or '', c.get('title') or ''))
        if old:
            continue
        point_id = point_map.get(int(c.get('point_id') or 0), 0)
        Q.run('INSERT INTO %s(campaign_id, code, ref_code, title, requirement_id, point_id, priority, '
              'case_type, test_env, precondition, steps, expected, design_method, design_status, '
              'demand_no, demand_id, review_status, product_code, module, module_id, maintainer, status, '
              'origin, origin_case_id, content_hash, created_at, updated_at) '
              'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,"locked",?,?,"draft",?,?,?,?,"active","copy",?,?,?,?)'
              % Q.t('qt_cases'),
              (campaign_id, Q.next_code('case'), c.get('code') or '', c.get('title') or '',
               requirement_id, point_id, c.get('priority') or '中', c.get('case_type') or '',
               c.get('test_env') or '', c.get('precondition') or '', c.get('steps') or '',
               c.get('expected') or '', c.get('design_method') or '',
               c.get('demand_no') or (_order_value(order, 'no', '') or ''),
               int(_order_value(order, 'id', 0) or 0), c.get('product_code') or '',
               c.get('module') or '', int(c.get('module_id') or 0), c.get('maintainer') or '',
               int(c.get('id') or 0), c.get('content_hash') or Q.case_hash(c), now(), now()))
        copied += 1
    return {'points': len(point_map), 'cases': copied}
