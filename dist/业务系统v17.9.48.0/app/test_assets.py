# -*- coding: utf-8 -*-
"""测试资产服务（v17.9.0.0）：统一公共用例库。

口径
----
- 用例只有一种实体：campaign_id=0 的公共用例。
- 需求工单测试方案写入的用例自动挂 requirement_id；手工新增/导入的用例不挂需求。
- 不再有基础用例、基础回归套件、引用基础用例和内容漂移。
- 模块是字典字段；需求用例与手工用例共用一套校验与导入导出。
"""
from datetime import datetime

from plugins.dept_testing import qt_db as Q

LIBRARY_REQUIRED = ('title',)
# 分类/环境/模块允许先留空；锁定只卡标题、优先级、步骤和预期，避免录草稿时被硬拦。
LOCK_REQUIRED = ('title', 'priority', 'steps', 'expected')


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


# ---------------- 公共用例库 ----------------
def _module_for_form(form, actor=''):
    mid = 0
    try:
        mid = int(form.get('module_id') or 0)
    except (TypeError, ValueError):
        mid = 0
    if mid:
        row = Q.module_by_id(mid)
        if row and (row.get('status') or 'active') == 'active':
            return int(row['id']), row.get('name') or '', ''
        return 0, '', '模块不存在或已停用，请到设置里选择'
    name = _v(form, 'module') or _v(form, 'module_name')
    if not name:
        # 模块只用于筛选/统计，不是录入门槛；不填归入未分模块。
        return 0, '未分模块', ''
    row = Q.module_by_name(name)
    if row and (row.get('status') or 'active') == 'active':
        return int(row['id']), row.get('name') or name, ''
    # 自由填写的模块名先原样保留；模块字典没登记时仍可保存，后续由管理员归档。
    return 0, name, ''


def save_library_case(form, case_id=0, actor='', admin=False):
    """新增/编辑公共用例。管理员可代维挂需求用例并留操作日志。"""
    title = _v(form, 'title')[:300]
    if not title:
        return 0, '用例标题必填'
    product_code = _v(form, 'product_code')[:80]
    priority = _v(form, 'priority', '中') or '中'
    case_type = _v(form, 'case_type')
    test_env = _v(form, 'test_env')
    module_id, module_name, msg = _module_for_form(form, actor)
    if msg:
        return 0, msg
    payload = {
        'title': title,
        'priority': priority,
        'case_type': case_type,
        'test_env': test_env,
        'precondition': _v(form, 'precondition'),
        'steps': _v(form, 'steps'),
        'expected': _v(form, 'expected'),
        'design_method': _v(form, 'design_method'),
        'product_code': product_code,
        'module': module_name,
        'module_id': module_id,
        'maintainer': _v(form, 'maintainer') or actor,
        'status': _v(form, 'status', 'active') or 'active',
    }
    cid = int(case_id or 0)
    if cid:
        row = Q.case_by_id(cid)
        if not row:
            return 0, '用例不存在'
        linked = int(row.get('requirement_id') or 0) > 0 or (row.get('demand_no') or '').strip()
        if linked and not admin:
            return 0, '这条用例关联了需求，请到需求工单测试方案里编辑'
        # 页面已隐藏模块/测试方法：编辑时如果表单没有这两个字段，保留原值，不把历史数据清空。
        if not any(k in form for k in ('module', 'module_id', 'module_name')):
            payload['module'] = row.get('module') or '未分模块'
            payload['module_id'] = int(row.get('module_id') or 0)
        if 'design_method' not in form:
            payload['design_method'] = row.get('design_method') or ''
        Q.run('UPDATE %s SET title=?, priority=?, case_type=?, test_env=?, precondition=?, steps=?, '
              'expected=?, design_method=?, product_code=?, module=?, module_id=?, maintainer=?, status=?, '
              'updated_at=? WHERE id=? AND campaign_id=0' % Q.t('qt_cases'),
              (payload['title'], payload['priority'], payload['case_type'], payload['test_env'],
               payload['precondition'], payload['steps'], payload['expected'], payload['design_method'],
               payload['product_code'], payload['module'], payload['module_id'], payload['maintainer'],
               payload['status'], now(), cid))
    else:
        code = _v(form, 'code') or Q.next_code('case')
        cid = Q.run('INSERT INTO %s(campaign_id, code, title, priority, case_type, test_env, precondition, '
                    'steps, expected, design_method, case_kind, product_code, module, module_id, maintainer, '
                    'status, origin, design_status, created_at, updated_at) '
                    'VALUES (0,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)' % Q.t('qt_cases'),
                    (code, payload['title'], payload['priority'], payload['case_type'], payload['test_env'],
                     payload['precondition'], payload['steps'], payload['expected'], payload['design_method'],
                     'library', payload['product_code'], payload['module'], payload['module_id'],
                     payload['maintainer'], payload['status'], 'library', 'draft', now(), now()))
    h = Q.refresh_case_hash(cid)
    return cid, '' if h else '内容指纹生成失败'


def save_baseline(form, case_id=0, actor=''):
    """兼容旧路由名；统一走公共用例保存。"""
    return save_library_case(form, case_id, actor)


def toggle_library_case(case_id, actor='', admin=False):
    row = Q.case_by_id(case_id)
    if not row:
        return False, '用例不存在'
    if str(row.get('design_status') or '').lower() == 'locked':
        return False, '用例已锁定，不能启停'
    if not admin and (int(row.get('requirement_id') or 0) > 0 or (row.get('demand_no') or '').strip()):
        return False, '需求用例请在需求工单维护'
    status = 'disabled' if (row.get('status') or 'active') == 'active' else 'active'
    Q.run('UPDATE %s SET status=?, maintainer=COALESCE(NULLIF(maintainer,""),?), updated_at=? WHERE id=?'
          % Q.t('qt_cases'), (status, actor, now(), case_id))
    return True, ''


def toggle_baseline(case_id, actor=''):
    return toggle_library_case(case_id, actor)


def delete_library_case(case_id, actor='', admin=False):
    """管理员软删除用例：保留历史执行/关联记录，不物理删库。"""
    row = Q.case_by_id(case_id)
    if not row:
        return False, '用例不存在'
    if not admin:
        return False, '只有管理员可以删除用例'
    if str(row.get('design_status') or '').lower() == 'locked':
        return False, '用例已锁定，不能删除'
    Q.run('UPDATE %s SET deleted_at=?, status="disabled", updated_at=? WHERE id=? AND campaign_id=0'
          % Q.t('qt_cases'), (now(), now(), int(case_id)))
    return True, ''


def case_missing_fields(row):
    """返回用例缺的内容字段：steps / expected。空白字符也算缺失。"""
    missing = []
    if not str((row or {}).get('steps') or '').strip():
        missing.append('steps')
    if not str((row or {}).get('expected') or '').strip():
        missing.append('expected')
    return missing


def is_public_case(row):
    """未挂需求的用例；仅用于兼容旧调用，批量操作不再按类型分组。"""
    row = row or {}
    return (int(row.get('campaign_id') or 0) == 0
            and int(row.get('requirement_id') or 0) == 0
            and not str(row.get('demand_no') or '').strip())


def _clean_case_ids(case_ids, limit=None):
    """去重并取正整数 id；limit 只作为「调用方硬上限」保留，默认不限。"""
    ids = []
    for raw in case_ids or []:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if value > 0 and value not in ids:
            ids.append(value)
    if limit:
        return ids[:limit], len(ids)
    return ids, len(ids)


# SQLite 单条 SQL 的变量上限默认 999，批量 IN(?) 必须分段，否则一次 1000 条以上会直接报错。
_BATCH_CHUNK = 400


def _chunks(items, size=_BATCH_CHUNK):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def delete_library_cases(case_ids, actor='', admin=False, limit=None):
    """批量软删除用例（v17.9.37.0：不再只处理前 200 条）。

    所有库用例都可删；已挂需求的用例由管理员/授权维护人确认后删除，
    锁定用例跳过。按 400 条一段提交，中途失败会明确告诉调用方「已处理多少、还剩多少」，
    而不是整批回滚让人以为已经删了。
    返回 deleted / skipped / linked_deleted / locked_skipped / rows / leftover。
    """
    ids, total_checked = _clean_case_ids(case_ids, limit)
    empty = {'deleted': 0, 'skipped': 0, 'linked_deleted': 0, 'locked_skipped': 0,
             'rows': [], 'leftover': 0}
    if not ids:
        return empty, '请先勾选要删除的用例'
    if limit and total_checked > limit:
        return empty, '单次最多删除 %d 条，请缩小范围' % limit

    stamp = now()
    done, locked_skipped, not_found, linked_blocked = [], 0, 0, 0
    leftover = 0
    for idx, chunk in enumerate(_chunks(ids)):
        rows = Q.q('SELECT * FROM %s WHERE campaign_id=0 AND deleted_at IS NULL AND id IN (%s)'
                   % (Q.t('qt_cases'), ','.join('?' * len(chunk))), tuple(chunk))
        linked = [r for r in rows if int(r.get('requirement_id') or 0) > 0
                  or str(r.get('demand_no') or '').strip()]
        if linked and not admin:
            # 权限问题不逐段吞掉：第一段就拦下，未改动任何数据。
            return empty, '选中的用例包含已挂需求用例，只有管理员或授权维护人可以删除'
        locked_skipped += len([r for r in rows if str(r.get('design_status') or '').lower() == 'locked'])
        not_found += len(chunk) - len(rows)
        deletable = [r for r in rows if str(r.get('design_status') or '').lower() != 'locked']
        if not deletable:
            continue
        con = Q.db()
        try:
            if getattr(con, 'in_transaction', False):
                con.commit()
            con.execute('BEGIN IMMEDIATE')
            for row in deletable:
                cur = con.execute(
                    'UPDATE %s SET deleted_at=?, status="disabled", updated_at=? '
                    'WHERE id=? AND campaign_id=0 AND deleted_at IS NULL '
                    'AND COALESCE(design_status,"")<>"locked"' % Q.t('qt_cases'),
                    (stamp, stamp, int(row['id'])))
                if cur.rowcount:
                    done.append(row)
            con.commit()
        except Exception as exc:
            try:
                con.rollback()
            except Exception:
                pass
            leftover = len(ids) - len(done)
            return {'deleted': len(done), 'skipped': len(ids) - len(done),
                    'linked_deleted': len([r for r in done
                                           if int(r.get('requirement_id') or 0) > 0
                                           or str(r.get('demand_no') or '').strip()]),
                    'locked_skipped': locked_skipped, 'rows': done, 'leftover': leftover}, \
                '批量删除在第 %d 段失败：已删除 %d 条，剩余 %d 条未处理（%s）' % (
                    idx + 1, len(done), leftover, exc)
    deleted_ids = {int(r['id']) for r in done}
    linked_deleted = len([r for r in done if int(r.get('requirement_id') or 0) > 0
                          or str(r.get('demand_no') or '').strip()])
    return {'deleted': len(done), 'skipped': len(ids) - len(done),
            'linked_deleted': linked_deleted, 'locked_skipped': locked_skipped,
            'rows': done, 'leftover': 0}, ''


def link_library_cases(case_ids, requirement_id, actor='', limit=None):
    """把未挂需求的用例批量挂到一个需求上（v17.9.37.0：不再只处理前 200 条）。

    只做 未挂 -> 挂；已挂需求、已锁定、已删除的用例跳过，不静默改绑定。
    同样按 400 条一段提交，失败时报告已处理多少。
    """
    ids, total_checked = _clean_case_ids(case_ids, limit)
    empty = {'linked': 0, 'skipped_linked': 0, 'skipped_locked': 0,
             'skipped_other': 0, 'rows': [], 'requirement': None, 'leftover': 0}
    if not ids:
        return empty, '请先勾选用例'
    if limit and total_checked > limit:
        return empty, '单次最多关联 %d 条，请缩小范围' % limit
    req = Q.one('SELECT * FROM %s WHERE id=? AND campaign_id=0 AND deleted_at IS NULL'
                % Q.t('qt_requirements'), (int(requirement_id or 0),))
    if not req:
        return dict(empty, requirement=None), '目标需求不存在或已删除'
    demand_no = str(req.get('demand_no') or req.get('code') or '').strip()
    demand_id = int(req.get('demand_id') or 0)
    if not demand_no:
        return dict(empty, requirement=req), '目标需求没有需求单号，不能关联'

    is_linked = lambda r: int(r.get('requirement_id') or 0) > 0 or str(r.get('demand_no') or '').strip()
    stamp = now()
    done, skipped_linked, skipped_locked, skipped_other = [], 0, 0, 0
    for idx, chunk in enumerate(_chunks(ids)):
        rows = Q.q('SELECT * FROM %s WHERE campaign_id=0 AND deleted_at IS NULL AND id IN (%s)'
                   % (Q.t('qt_cases'), ','.join('?' * len(chunk))), tuple(chunk))
        skipped_linked += len([r for r in rows if is_linked(r)])
        skipped_locked += len([r for r in rows if not is_linked(r)
                               and str(r.get('design_status') or '').lower() == 'locked'])
        skipped_other += len(chunk) - len(rows)
        candidates = [r for r in rows if not is_linked(r)
                      and str(r.get('design_status') or '').lower() != 'locked']
        if not candidates:
            continue
        con = Q.db()
        try:
            if getattr(con, 'in_transaction', False):
                con.commit()
            con.execute('BEGIN IMMEDIATE')
            for row in candidates:
                cur = con.execute(
                    'UPDATE %s SET requirement_id=?, demand_no=?, demand_id=?, case_kind="requirement", '
                    'updated_at=? WHERE id=? AND campaign_id=0 AND deleted_at IS NULL '
                    'AND COALESCE(requirement_id,0)=0 AND COALESCE(demand_no,"")="" '
                    'AND COALESCE(design_status,"")<>"locked"' % Q.t('qt_cases'),
                    (int(req['id']), demand_no, demand_id, stamp, int(row['id'])))
                if cur.rowcount:
                    done.append(row)
            con.commit()
        except Exception as exc:
            try:
                con.rollback()
            except Exception:
                pass
            leftover = len(ids) - len(done) - skipped_linked - skipped_locked - skipped_other
            return {'linked': len(done), 'skipped_linked': skipped_linked,
                    'skipped_locked': skipped_locked, 'skipped_other': skipped_other,
                    'rows': done, 'requirement': req, 'leftover': max(0, leftover)}, \
                '批量关联在第 %d 段失败：已关联 %d 条，剩余约 %d 条未处理（%s）' % (
                    idx + 1, len(done), max(0, leftover), exc)
    if not done:
        return {'linked': 0, 'skipped_linked': skipped_linked, 'skipped_locked': skipped_locked,
                'skipped_other': skipped_other, 'rows': [], 'requirement': req,
                'leftover': 0}, '选中的用例都已挂需求、已锁定或已删除，没有可关联的用例'
    return {'linked': len(done), 'skipped_linked': skipped_linked,
            'skipped_locked': skipped_locked, 'skipped_other': skipped_other,
            'rows': done, 'requirement': req, 'leftover': 0}, ''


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
    """需求工单 / 版本页共用：需求自建用例 + 用例库引用，统一锁定口径。"""
    import test_design
    req = _req(order)
    custom = test_design.cases_for(order) if req else []
    locked_custom = [c for c in custom if c.get('is_linked') or (c.get('design_status') or '') == 'locked']
    complete = bool(custom) and len(locked_custom) == len(custom)
    return {
        'requirement_id': int(req['id']) if req else 0,
        'dev_plan': (req.get('dev_plan') or '') if req else '',
        'change_scope': (req.get('change_scope') or '') if req else '',
        'custom_cases': custom,
        'custom_count': len(custom),
        'locked_count': len(locked_custom),
        'refs': [],
        'ref_count': 0,
        'drift': [],
        'locked': complete,
    }


def lock_plan(order, actor=''):
    """锁定测试方案：需求用例逐条完整。前置条件允许为空。"""
    s = plan_summary(order)
    if not s['custom_cases']:
        return False, '至少要有一条测试用例'
    for c in s['custom_cases']:
        if not all((c.get(k) or '').strip() for k in LOCK_REQUIRED):
            return False, '用例「%s」缺少标题/优先级/步骤/预期，不能锁定' % (
                c.get('code') or c.get('title') or '')
    import test_design
    test_design.lock_cases(order)
    return True, ''


def relock_plan(order, actor=''):
    return lock_plan(order, actor)


def ensure_round_scope(rid, add_case_ids=None):
    """转测时把显式增补的公共用例挂进轮次范围。"""
    for cid in add_case_ids or []:
        row = Q.case_by_id(cid)
        if row and int(row.get('campaign_id') or 0) == 0:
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
        case_type=_v(form, 'case_type'),
        test_env=_v(form, 'test_env'),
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
    module_name = (req.get('module') or '').strip() or '未分模块'
    module_id = Q.ensure_module(module_name, actor=actor or 'system')
    code = Q.next_code('case')
    shared_case = Q.run('INSERT INTO %s(campaign_id, code, title, requirement_id, point_id, priority, case_type, '
                        'test_env, precondition, steps, expected, design_method, design_status, case_kind, origin, '
                        'demand_no, demand_id, review_status, product_code, module, module_id, maintainer, '
                        'created_at, updated_at) '
                        'VALUES (0,?,?,?,0,?,?,?,?,?,?,?,"locked","requirement","test_supplement",?,?,"draft",?,?,?,?,?,?)'
                        % Q.t('qt_cases'),
                        (code, title, int(shared['id']), payload['priority'], payload['case_type'],
                         payload['test_env'], payload['precondition'], payload['steps'], payload['expected'],
                         payload['design_method'], payload['demand_no'], payload['demand_id'],
                         (camp.get('product_code') or ''), module_name, module_id,
                         actor or req.get('tester') or '', now(), now()))
    Q.refresh_case_hash(shared_case)
    task_case = Q.run('INSERT INTO %s(campaign_id, code, ref_code, title, requirement_id, point_id, priority, '
                      'case_type, test_env, precondition, steps, expected, design_method, design_status, case_kind, '
                      'origin, demand_no, demand_id, review_status, product_code, module, module_id, maintainer, '
                      'created_at, updated_at) '
                      'VALUES (?,?,?,?,?,0,?,?,?,?,?,?,?,"locked","requirement","test_supplement",?,?,"draft",?,?,?,?,?,?)'
                      % Q.t('qt_cases'),
                      (int(campaign_id), Q.next_code('case'), code, title, int(requirement_id),
                       payload['priority'], payload['case_type'], payload['test_env'], payload['precondition'],
                       payload['steps'], payload['expected'], payload['design_method'], payload['demand_no'],
                       payload['demand_id'], (camp.get('product_code') or ''), module_name, module_id,
                       actor or req.get('tester') or '', now(), now()))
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
    try:
        camp = Q.one('SELECT campaign_id FROM %s WHERE id=?' % Q.t('qt_rounds'), (int(rid),))
        if camp:
            Q.backfill_requirement_plans(int(camp.get('campaign_id') or 0))
    except Exception:
        pass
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
