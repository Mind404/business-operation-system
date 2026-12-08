# -*- coding: utf-8 -*-
"""测试资产服务（v17.8.9.0）：基础用例、回归套件、需求引用与测试方案锁定。

口径
----
- 基础用例：campaign_id=0、case_kind=baseline，跨版本复用，可按产品/模块维护。
- 需求定制用例：campaign_id=0、case_kind=requirement，挂在公共需求下（沿用 v17.8.8.0）。
- 需求可以引用基础用例；引用只记关系与内容指纹，不复制内容。
- 转测时基础用例按引用复制进任务（case_kind=baseline_ref），执行与快照仍走原口径。
"""
from datetime import datetime

from plugins.quality_testing import qt_db as Q

BASELINE_REQUIRED = ('title', 'precondition', 'steps', 'expected')


def now():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _v(form, key, default=''):
    try:
        value = form.get(key)
    except Exception:
        value = default
    return default if value is None else str(value).strip()


def _req(order):
    import test_design
    return test_design.requirement_for(order)


# ---------------- 基础用例 ----------------
def save_baseline(form, case_id=0, actor=''):
    title = _v(form, 'title')
    if not title:
        return 0, '用例标题必填'
    for key, label in (('precondition', '前置条件'), ('steps', '步骤'), ('expected', '预期结果')):
        if not _v(form, key):
            return 0, '%s必填' % label
    payload = {
        'title': title,
        'priority': _v(form, 'priority', '中') or '中',
        'case_type': _v(form, 'case_type', '手动') or '手动',
        'test_env': _v(form, 'test_env', '内场') or '内场',
        'precondition': _v(form, 'precondition'),
        'steps': _v(form, 'steps'),
        'expected': _v(form, 'expected'),
        'design_method': _v(form, 'design_method'),
        'product_code': _v(form, 'product_code'),
        'module': _v(form, 'module'),
        'maintainer': _v(form, 'maintainer') or actor,
        'status': _v(form, 'status', 'active') or 'active',
    }
    cid = int(case_id or 0)
    if cid:
        row = Q.case_by_id(cid)
        if not row:
            return 0, '用例不存在'
        if (row.get('case_kind') or '') != 'baseline':
            return 0, '只能编辑基础用例'
        Q.run('UPDATE %s SET title=?, priority=?, case_type=?, test_env=?, precondition=?, steps=?, '
              'expected=?, design_method=?, product_code=?, module=?, maintainer=?, status=?, updated_at=? '
              'WHERE id=? AND campaign_id=0' % Q.t('qt_cases'),
              (payload['title'], payload['priority'], payload['case_type'], payload['test_env'],
               payload['precondition'], payload['steps'], payload['expected'], payload['design_method'],
               payload['product_code'], payload['module'], payload['maintainer'], payload['status'],
               now(), cid))
    else:
        code = _v(form, 'code') or Q.next_code('baseline')
        cid = Q.run('INSERT INTO %s(campaign_id, code, title, priority, case_type, test_env, precondition, '
                    'steps, expected, design_method, case_kind, product_code, module, maintainer, status, '
                    'origin, design_status, created_at, updated_at) '
                    'VALUES (0,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)' % Q.t('qt_cases'),
                    (code, payload['title'], payload['priority'], payload['case_type'], payload['test_env'],
                     payload['precondition'], payload['steps'], payload['expected'], payload['design_method'],
                     'baseline', payload['product_code'], payload['module'], payload['maintainer'],
                     payload['status'], 'design', 'locked', now(), now()))
    h = Q.refresh_case_hash(cid)
    return cid, '' if h else '内容指纹生成失败'


def toggle_baseline(case_id, actor=''):
    row = Q.case_by_id(case_id)
    if not row or (row.get('case_kind') or '') != 'baseline':
        return False, '基础用例不存在'
    status = 'disabled' if (row.get('status') or 'active') == 'active' else 'active'
    Q.run('UPDATE %s SET status=?, maintainer=COALESCE(NULLIF(maintainer,""),?), updated_at=? WHERE id=?'
          % Q.t('qt_cases'), (status, actor, now(), case_id))
    return True, ''


# ---------------- 回归套件 ----------------
def save_suite(form, suite_id=0, actor=''):
    name = _v(form, 'name')
    if not name:
        return 0, '套件名称必填'
    sid = int(suite_id or 0)
    values = (name, _v(form, 'product_code'), _v(form, 'module'), _v(form, 'owner') or actor,
              _v(form, 'description'), _v(form, 'status', 'active') or 'active')
    if sid:
        Q.run('UPDATE %s SET name=?, product_code=?, module=?, owner=?, description=?, status=?, updated_at=? '
              'WHERE id=?' % Q.t('qt_case_suites'), values + (now(), sid))
    else:
        sid = Q.run('INSERT INTO %s(code, name, product_code, module, owner, description, status, created_at, updated_at) '
                    'VALUES (?,?,?,?,?,?,?,?,?)' % Q.t('qt_case_suites'),
                    ('' ,) + values + (now(), now()))
        Q.run('UPDATE %s SET code=? WHERE id=?' % Q.t('qt_case_suites'), (Q.next_suite_code(), sid))
    case_ids = form.getlist('case_ids') if hasattr(form, 'getlist') else []
    if case_ids:
        Q.run('DELETE FROM %s WHERE suite_id=?' % Q.t('qt_case_suite_items'), (sid,))
        for seq, cid in enumerate(case_ids):
            row = Q.case_by_id(int(cid))
            if not row or (row.get('case_kind') or '') != 'baseline':
                continue
            Q.run('INSERT OR IGNORE INTO %s(suite_id, case_id, seq, created_at) VALUES (?,?,?,?)'
                  % Q.t('qt_case_suite_items'), (sid, int(cid), seq, now()))
    return sid, ''


def add_suite_case(suite_id, case_id):
    row = Q.case_by_id(case_id)
    if not row or (row.get('case_kind') or '') != 'baseline':
        return False, '只能把基础用例加入套件'
    mx = Q.one('SELECT COALESCE(MAX(seq),0) m FROM %s WHERE suite_id=?' % Q.t('qt_case_suite_items'),
               (suite_id,)) or {}
    Q.run('INSERT OR IGNORE INTO %s(suite_id, case_id, seq, created_at) VALUES (?,?,?,?)'
          % Q.t('qt_case_suite_items'), (suite_id, case_id, int(mx.get('m') or 0) + 1, now()))
    return True, ''


def remove_suite_case(suite_id, case_id):
    Q.run('DELETE FROM %s WHERE suite_id=? AND case_id=?' % Q.t('qt_case_suite_items'), (suite_id, case_id))
    return True, ''


# ---------------- 需求测试方案 ----------------
def plan_summary(order):
    """需求工单 / 版本页共用：定制用例 + 引用基础用例 + 锁定状态。"""
    import test_design
    req = _req(order)
    custom = test_design.cases_for(order) if req else []
    refs = Q.req_links(req['id']) if req else []
    locked_custom = [c for c in custom if (c.get('design_status') or '') == 'locked']
    drift = [r for r in refs if r.get('drift')]
    complete = bool(custom or refs) and len(locked_custom) == len(custom) and not drift
    return {
        'requirement_id': int(req['id']) if req else 0,
        'dev_plan': (req.get('dev_plan') or '') if req else '',
        'change_scope': (req.get('change_scope') or '') if req else '',
        'custom_cases': custom,
        'custom_count': len(custom),
        'locked_count': len(locked_custom),
        'refs': refs,
        'ref_count': len(refs),
        'drift': drift,
        'locked': complete,
    }


def lock_plan(order, actor=''):
    """锁定测试方案：定制用例逐条完整，引用基础用例无内容漂移。"""
    s = plan_summary(order)
    if not s['custom_cases'] and not s['refs']:
        return False, '至少要有一条测试用例或引用的基础用例'
    if s['ref_count'] and s['drift']:
        return False, '有基础用例内容已更新（%s），请先复核再锁定' % '、'.join(r['case_code'] for r in s['drift'][:3])
    for c in s['custom_cases']:
        if not all((c.get(k) or '').strip() for k in ('title', 'steps', 'expected')):
            return False, '用例「%s」缺少标题/步骤/预期，不能锁定' % (c.get('code') or c.get('title') or '')
    import test_design
    test_design.lock_cases(order)
    if s['requirement_id']:
        Q.relock_links(s['requirement_id'], [r['case_id'] for r in s['refs']], actor)
    return True, ''


def relock_plan(order, actor=''):
    """基础用例内容变更后的复核锁定：先按当前内容刷新引用指纹，再走锁定校验。"""
    s = plan_summary(order)
    if s['requirement_id'] and s['refs']:
        Q.relock_links(s['requirement_id'], [r['case_id'] for r in s['refs']], actor)
    return lock_plan(order, actor)


def ensure_round_scope(rid, suite_ids=None, add_case_ids=None):
    """转测时把套件与显式增补的基础用例挂进轮次范围。"""
    for sid in suite_ids or []:
        Q.add_suite_to_round(rid, sid)
    for cid in add_case_ids or []:
        row = Q.case_by_id(cid)
        if row and (row.get('case_kind') or '') == 'baseline':
            Q.run('INSERT OR IGNORE INTO %s(round_id, case_id, created_at) VALUES (?,?,?)'
                  % Q.t('qt_iter_cases'), (rid, cid, now()))


def save_supplement(campaign_id, requirement_id, form, actor='', round_id=0):
    """任务内增补定制用例：先写回需求公共资产，再复制一份进任务并挂到当前轮次。"""
    camp = Q.one('SELECT * FROM %s WHERE id=?' % Q.t('qt_campaigns'), (int(campaign_id),))
    req = Q.one('SELECT * FROM %s WHERE id=? AND deleted_at IS NULL' % Q.t('qt_requirements'),
                (int(requirement_id),))
    if not camp or not req:
        return 0, '任务或需求不存在'
    title = _v(form, 'title')
    if not title:
        return 0, '用例标题必填'
    for key, label in (('steps', '步骤'), ('expected', '预期结果')):
        if not _v(form, key):
            return 0, '%s必填' % label
    payload = dict(
        title=title, priority=_v(form, 'priority', '中') or '中',
        case_type=_v(form, 'case_type', '手动') or '手动',
        test_env=_v(form, 'test_env', '内场') or '内场',
        precondition=_v(form, 'precondition'), steps=_v(form, 'steps'),
        expected=_v(form, 'expected'), design_method=_v(form, 'design_method'),
        demand_no=req.get('demand_no') or '', demand_id=int(req.get('demand_id') or 0))
    shared = Q.one('SELECT * FROM %s WHERE campaign_id=0 AND deleted_at IS NULL AND '
                   '(demand_id=? OR (demand_no<>"" AND demand_no=?)) ORDER BY id DESC LIMIT 1'
                   % Q.t('qt_requirements'), (payload['demand_id'], payload['demand_no']))
    if not shared:
        shared_id = Q.run('INSERT INTO %s(campaign_id, code, title, description, priority, req_type, source, '
                          'system_type, module, developer, tester, acceptance, dev_plan, change_scope, demand_no, '
                          'demand_id, created_at, updated_at) '
                          'VALUES (0,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)' % Q.t('qt_requirements'),
                          (req.get('code') or '', req.get('title') or '', req.get('description') or '',
                           req.get('priority') or '中', req.get('req_type') or '功能',
                           req.get('source') or '', req.get('system_type') or '', req.get('module') or '',
                           req.get('developer') or '', req.get('tester') or '', req.get('acceptance') or '',
                           req.get('dev_plan') or '', req.get('change_scope') or '',
                           payload['demand_no'], payload['demand_id'], now(), now()))
        shared = Q.one('SELECT * FROM %s WHERE id=?' % Q.t('qt_requirements'), (shared_id,))
    code = Q.next_code('case')
    shared_case = Q.run('INSERT INTO %s(campaign_id, code, title, requirement_id, point_id, priority, case_type, '
                        'test_env, precondition, steps, expected, design_method, design_status, case_kind, origin, '
                        'demand_no, demand_id, review_status, product_code, module, created_at, updated_at) '
                        'VALUES (0,?,?,?,0,?,?,?,?,?,?,?,"locked","requirement","test_supplement",?,?,"draft",?,?,?,?)'
                        % Q.t('qt_cases'),
                        (code, title, int(shared['id']), payload['priority'], payload['case_type'],
                         payload['test_env'], payload['precondition'], payload['steps'], payload['expected'],
                         payload['design_method'], payload['demand_no'], payload['demand_id'],
                         (camp.get('product_code') or ''), (req.get('module') or ''), now(), now()))
    Q.refresh_case_hash(shared_case)
    task_case = Q.run('INSERT INTO %s(campaign_id, code, ref_code, title, requirement_id, point_id, priority, '
                      'case_type, test_env, precondition, steps, expected, design_method, design_status, case_kind, '
                      'origin, demand_no, demand_id, review_status, product_code, module, created_at, updated_at) '
                      'VALUES (?,?,?,?,?,0,?,?,?,?,?,?,?,"locked","requirement","test_supplement",?,?,"draft",?,?,?,?)'
                      % Q.t('qt_cases'),
                      (int(campaign_id), Q.next_code('case'), code, title, int(requirement_id),
                       payload['priority'], payload['case_type'], payload['test_env'], payload['precondition'],
                       payload['steps'], payload['expected'], payload['design_method'], payload['demand_no'],
                       payload['demand_id'], (camp.get('product_code') or ''), (req.get('module') or ''),
                       now(), now()))
    Q.refresh_case_hash(task_case)
    target_round = int(round_id or 0)
    if target_round and Q.one('SELECT 1 FROM %s WHERE id=? AND campaign_id=?' % Q.t('qt_rounds'),
                              (target_round, int(campaign_id))):
        pass
    else:
        rounds = Q.q('SELECT id FROM %s WHERE campaign_id=? AND status NOT IN ("已完成","已归档") '
                     'ORDER BY id DESC LIMIT 1' % Q.t('qt_rounds'), (int(campaign_id),))
        target_round = rounds[0]['id'] if rounds else 0
    if target_round:
        Q.run('INSERT OR IGNORE INTO %s(round_id, case_id, created_at) VALUES (?,?,?)'
              % Q.t('qt_iter_cases'), (target_round, task_case, now()))
    return task_case, ''


def scope_rows(rid):
    """执行页按需求聚合：需求 + 有效用例。"""
    reqs = []
    for req_id in sorted(Q.scope_requirement_ids(rid)):
        req = Q.one('SELECT * FROM %s WHERE id=? AND deleted_at IS NULL' % Q.t('qt_requirements'), (req_id,))
        if not req:
            continue
        cids = Q.effective_case_ids(rid, {req_id})
        cases = Q.q('SELECT * FROM %s WHERE deleted_at IS NULL AND id IN (%s) ORDER BY id'
                    % (Q.t('qt_cases'), ','.join(str(int(x)) for x in cids)), ()) if cids else []
        reqs.append({'req': req, 'cases': cases})
    # 未挂需求的基础回归用例
    base = []
    all_ids = Q.effective_case_ids(rid)
    if all_ids:
        for c in Q.q('SELECT * FROM %s WHERE deleted_at IS NULL AND id IN (%s)'
                     % (Q.t('qt_cases'), ','.join(str(int(x)) for x in all_ids)), ()):
            if not int(c.get('requirement_id') or 0):
                base.append(c)
    return reqs, base
