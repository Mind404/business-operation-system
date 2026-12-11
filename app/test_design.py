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
    """返回需求对应的公共资产需求行；不存在时返回 None。"""
    ensure()
    return _requirement_row(order)


def sync_demand_requirement(order, scheme=None, actor=''):
    """把需求信息与实现方案同步到公共资产库，返回需求 id。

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
    if not req_id:
        return []
    return Q.q('SELECT * FROM %s WHERE requirement_id=? AND campaign_id=0 AND deleted_at IS NULL '
               'ORDER BY id' % Q.t('qt_cases'), (req_id,))


def cases_for(order):
    """返回需求下未删除的测试用例（公共资产库原始记录）。"""
    ensure()
    req = requirement_for(order)
    return _case_rows(req['id'] if req else 0)


def summary_for(order):
    """返回版本规划/详情页需要的只读摘要。v17.9 起不再有基础用例引用。"""
    ensure()
    req = requirement_for(order)
    cases = _case_rows(req['id'] if req else 0)
    locked = [c for c in cases if (c.get('design_status') or '') == 'locked']
    return {
        'requirement_id': int(req['id']) if req else 0,
        'dev_plan': (req.get('dev_plan') or '') if req else '',
        'change_scope': (req.get('change_scope') or '') if req else '',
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


def save_case(order, form, actor='', case_id=0):
    """新增或更新一条需求用例；只允许在测试方案未锁定时调用（调用方校验状态）。"""
    ensure()
    req_id = sync_demand_requirement(order)
    req = Q.one('SELECT * FROM %s WHERE id=?' % Q.t('qt_requirements'), (req_id,))
    title = _clean(form, 'title', 300)
    if not title:
        raise ValueError('用例标题必填')
    priority = _clean(form, 'priority', 20) or '中'
    case_type = _clean(form, 'case_type', 40)
    test_env = _clean(form, 'test_env', 80)
    if not case_type:
        raise ValueError('用例类型必填')
    if not test_env:
        raise ValueError('测试环境必填')
    module_id, module_name = _case_module(order, req, form)
    product_code = (_order_value(order, 'product_code', '') or '').strip()
    maintainer = (_order_value(order, 'test_plan_owner', '') or actor or '').strip()
    fields = (
        title,
        _clean(form, 'design_method', 300),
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
        row = Q.one('SELECT * FROM %s WHERE id=? AND requirement_id=? AND campaign_id=0 AND deleted_at IS NULL'
                    % Q.t('qt_cases'), (int(case_id), req_id))
        if not row:
            raise ValueError('用例不存在或不属于当前需求')
        if (row.get('design_status') or '') == 'locked':
            raise ValueError('测试方案已锁定，不能修改用例')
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


def copy_library_case(order, case_id, actor=''):
    """把公共库一条用例复制成当前需求的用例；不建立引用，复制后可独立改。"""
    ensure()
    src = Q.one('SELECT * FROM %s WHERE id=? AND campaign_id=0 AND deleted_at IS NULL'
                % Q.t('qt_cases'), (int(case_id),))
    if not src:
        return 0, '公共库用例不存在'
    req_id = sync_demand_requirement(order)
    title = (src.get('title') or '').strip()
    exists = Q.one('SELECT id FROM %s WHERE campaign_id=0 AND requirement_id=? AND title=? AND deleted_at IS NULL'
                   % Q.t('qt_cases'), (req_id, title))
    if exists:
        return 0, '当前需求下已有同名用例「%s」，请在原用例上修改' % title
    module_name = (src.get('module') or '').strip() or '未分模块'
    module_id = int(src.get('module_id') or 0) or Q.ensure_module(module_name, actor='system')
    module_name = Q.module_by_id(module_id)['name']
    demand_no = (_order_value(order, 'no', '') or '').strip()
    order_id = int(_order_value(order, 'id', 0) or 0)
    product_code = ((_order_value(order, 'product_code', '') or '').strip()
                    or (src.get('product_code') or ''))
    maintainer = ((_order_value(order, 'test_plan_owner', '') or actor or '').strip()
                  or (src.get('maintainer') or ''))
    new_id = int(Q.run(
        'INSERT INTO %s(campaign_id, code, ref_code, title, requirement_id, point_id, priority, case_type, '
        'test_env, precondition, steps, expected, design_method, design_status, case_kind, origin, demand_no, '
        'demand_id, review_status, product_code, module, module_id, maintainer, status, created_at, updated_at) '
        'VALUES (0,?,?,?,?,0,?,?,?,?,?,?,?,"draft","requirement","copy_library",?,?,"draft",?,?,?,?,"active",?,?)'
        % Q.t('qt_cases'),
        (Q.next_code('case'), src.get('code') or '', title, req_id, src.get('priority') or '中',
         src.get('case_type') or '手动', src.get('test_env') or '内场', src.get('precondition') or '',
         src.get('steps') or '', src.get('expected') or '', src.get('design_method') or '',
         demand_no, order_id, product_code, module_name, module_id, maintainer, now(), now())))
    Q.refresh_case_hash(new_id)
    return new_id, ''


def delete_case(order, case_id):
    ensure()
    req = requirement_for(order)
    if not req:
        raise ValueError('测试方案还不存在')
    row = Q.one('SELECT * FROM %s WHERE id=? AND requirement_id=? AND campaign_id=0 AND deleted_at IS NULL'
                % Q.t('qt_cases'), (int(case_id), req['id']))
    if not row:
        raise ValueError('用例不存在或不属于当前需求')
    if (row.get('design_status') or '') == 'locked':
        raise ValueError('测试方案已锁定，不能删除用例')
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
    for c in _case_rows(int(shared['id'])):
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
