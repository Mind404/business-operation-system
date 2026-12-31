# -*- coding: utf-8 -*-
"""部门测试精简版页面与动作（v17.8.9.0）。

菜单口径：质量总览 / 测试任务 / 用例库 / 缺陷 / 设置。
流程口径：版本转测 → 双确认 → 执行用例 → 缺陷与报告 → 完成（版本发布评审在版本规划）。
"""
try:
    from timeutil import now_str as _bos_now
    from timeutil import today_str as _bos_today
    from timeutil import fmt as bos_fmt
    from timeutil import TS as BOS_TS
except ImportError:
    from app.timeutil import now_str as _bos_now, today_str as _bos_today, fmt as bos_fmt, TS as BOS_TS

# v17.11.4.0：状态口径统一走 status_rules（缺陷是否关闭、徽章、WBS 完成）
try:
    from status_rules import (defect_badge, defect_label, defect_open,
                              defect_open_where)
except ImportError:  # 兼容以包方式启动
    from app.status_rules import (defect_badge, defect_label, defect_open,
                                  defect_open_where)
import io
import json
import os
import re
import shutil
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from plugins import listkit
from flask import abort, flash, jsonify, redirect, render_template, request, send_file, session, url_for

from plugins.dept_testing import qt_db as D
from plugins.dept_testing import qt_excel
import test_assets
import test_design
from .routes import (blueprint, _ctx, _platform_users, _upload_root,
                       _artifact_root, _legacy_upload_root, _products, _display_user)

CONFIRM_DEV = '待研发确认'
CONFIRM_TEST = '待测试接收'
CONFIRM_OK = '已接收'
CONFIRM_CHANGE = '变更中'
DEFECT_STATUS = D.DEFECT_STATUS  # v17.9.40.0 收敛为 5 态 + 挂起，口径和 qt_db 保持一致
SWCODE_RE = re.compile(r'^[A-Za-z0-9._/\- ]{1,64}$')

_TRANSFER_DEF_PREFIX = 'dept_transfer_c'


def _as_int(value, default=0):
    """网页/表单里的数字参数统一走这里：坏值不让请求 500，按默认值继续做业务校验。"""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError, AttributeError):
        return default


def _terminal_round(rid):
    """已完成/已归档轮次是发布证据，缺陷、执行结果和范围都不能再改。"""
    row = D.one('SELECT status FROM %s WHERE id=?' % D.t('qt_rounds'), (_as_int(rid),))
    return bool(row and (row.get('status') or '') in ('已完成', '已归档'))


def _wf_main_db():
    """流程引擎在平台主库，不能用 get_db()（请求插件库会路由到 dept_testing.db）。"""
    from app import get_db as main_db
    return main_db()


def _wf_instance(instance_id):
    if not instance_id:
        return None
    try:
        from workflow_engine import get_instance
        row = get_instance(_wf_main_db(), instance_id)
        return dict(row) if row else None
    except Exception:
        return None


def _wf_tasks(instance_id):
    if not instance_id:
        return []
    try:
        from workflow_engine import get_tasks
        return [dict(x) for x in (get_tasks(_wf_main_db(), instance_id) or [])]
    except Exception:
        return []


def _wf_pending_count(instance_id):
    """该审批实例还有几个待办任务；查不到实例按 0 处理，避免把业务卡死。"""
    if not instance_id:
        return 0
    try:
        row = _wf_main_db().execute(
            "SELECT COUNT(*) AS n FROM wf_tasks WHERE instance_id=? AND status IN ('pending','pending_sign')",
            (instance_id,)).fetchone()
        return int((row['n'] if row is not None else 0) or 0)
    except Exception:
        return 0


def _wf_user_names():
    users = _platform_users()
    return {u.get('username'): (u.get('display_name') or u.get('username')) for u in users if u.get('username')}


def _approver_names(raw):
    """审批人存 username（流程引擎 record_field 解析用），页面显示 display_name。"""
    labels = _wf_user_names()
    by_label = {v: k for k, v in labels.items()}
    out = []
    for x in re.split(r'[,，;；\s]+', raw or ''):
        x = x.strip()
        if not x:
            continue
        key = x if x in labels else by_label.get(x)
        if key and key not in out:
            out.append(key)
    return out


def _default_transfer_approvers(camp, tr=None):
    # 先取同产品上一张转测单的会签人，避免每次重新选。
    try:
        rows = D.q(
            'SELECT t.dev_approvers FROM %s t JOIN %s r ON r.id=t.round_id '
            'JOIN %s c ON c.id=r.campaign_id WHERE c.product_code=? '
            'AND COALESCE(t.dev_approvers,"")<>"" ORDER BY t.id DESC LIMIT 1'
            % (D.t('qt_transfers'), D.t('qt_rounds'), D.t('qt_campaigns')),
            (camp.get('product_code') or '',))
        if rows:
            names = _approver_names(rows[0].get('dev_approvers') or '')
            if names:
                return names
    except Exception:
        pass
    # 旧三向数据：把原确认人映射为账号，作为默认会签人。
    try:
        data = _load_dev_confirm((tr or {}).get('dev_confirm_json'), '', '')
        raw = ' '.join((data.get('assignees') or {}).values())
        names = _approver_names(raw)
        if names:
            return names
    except Exception:
        pass
    return []


def _ensure_transfer_definition(camp):
    key = '%s%d' % (_TRANSFER_DEF_PREFIX, int(camp['id']))
    db = _wf_main_db()
    from workflow_engine import build_simple_definition, get_current_version, save_definition
    if get_current_version(db, key)[0]:
        return key
    definition = build_simple_definition(
        key, '%s · 转测研发会签' % (camp.get('name') or '测试任务'),
        [{'name': '研发影响面会签', 'assignee_type': 'record_field',
          'assignee_value': 'approvers', 'mode': 'countersign',
          'require_comment': False}],
        action={'key': 'dept_testing.transfer.apply', 'label': '转测试接收',
                'plugin': 'dept_testing'}, category='部门测试',
        description='产品负责人提交转测单后，由指定研发确认人会签；全部同意才进入待测试接收。')
    save_definition(db, key, definition['name'], definition, actor='系统',
                    category='部门测试', description=definition.get('description') or '')
    return key


def _start_transfer_approval(camp, r, tr, approvers):
    labels = _wf_user_names()
    if len(approvers) < 2:
        raise RuntimeError('至少选择 2 名研发确认人')
    bad = [x for x in approvers if x not in labels]
    if bad:
        raise RuntimeError('审批人不是有效账号：%s' % '、'.join(bad))
    key = _ensure_transfer_definition(camp)
    version = (camp.get('target_version') or (r or {}).get('version_no') or '')
    ctx = {
        'approvers': list(approvers),
        'approver_labels': [labels[x] for x in approvers],
        'transfer_id': int(tr['id']),
        'campaign_id': int(camp['id']),
        'round_id': int(r['id']),
        'product_code': camp.get('product_code') or '',
        'version_no': version,
        'software_version_code': tr.get('software_version_code') or '',
        'demand_count': len(D.scope_requirement_ids(r['id'])),
    }
    inst = __import__('workflow_engine').start_instance(
        _wf_main_db(), key, plugin_id='dept_testing', record_type='qt_transfer',
        record_id=str(tr['id']), business_key='QT-T%d' % int(tr['id']),
        title='%s · %s 转测研发会签' % (camp.get('name') or '测试任务',
                                      tr.get('software_version_code') or version or ''),
        context=ctx, initiator_name=D.my_name())
    D.run('UPDATE %s SET dev_approvers=?, wf_instance_id=?, wf_started_at=?, updated_at=? WHERE id=?'
          % D.t('qt_transfers'), (','.join(approvers), inst['id'], _now(), _now(), int(tr['id'])))
    return inst


def _sync_transfer_wf(tr, camp):
    """页面读取时把流程终态同步回转测单；驳回后允许修改并重新发起。"""
    if not tr or not tr.get('wf_instance_id'):
        return {'running': False, 'status': '', 'tasks': [], 'instance_id': '',
                'approvers': _approver_names(tr.get('dev_approvers') or '') if tr else [],
                'rejected': False, 'approved': False}
    inst = _wf_instance(tr['wf_instance_id'])
    tasks = _wf_tasks(tr['wf_instance_id'])
    status = (inst or {}).get('status') or ''
    if not inst:
        status = 'missing'
    approved = status == 'completed'
    rejected = status == 'rejected'
    if rejected and _status_of_transfer(tr) == CONFIRM_DEV:
        D.run('UPDATE %s SET wf_instance_id="", dev_confirm_by="", dev_confirm_at="", updated_at=? WHERE id=?'
              % D.t('qt_transfers'), (_now(), int(tr['id'])))
        try:
            _write_change(tr, '研发会签', '进行中', '已驳回', '研发会签驳回，退回修改后重新发起')
        except Exception:
            pass
        tr['wf_instance_id'] = ''
    return {'running': status == 'running', 'status': status, 'tasks': tasks,
            'instance_id': tr.get('wf_instance_id') or '',
            'approvers': _approver_names(tr.get('dev_approvers') or ''),
            'rejected': rejected, 'approved': approved, 'error': status in ('error', 'missing')}


_SIGNOFF_INST_CN = {'running': '进行中', 'waiting': '待处理', 'completed': '已通过',
                     'rejected': '已驳回', 'cancelled': '已取消', 'withdrawn': '已撤回',
                     'error': '执行异常', 'missing': '实例缺失'}
_SIGNOFF_TASK_CN = {'approved': '同意', 'pending': '待确认', 'pending_sign': '待确认',
                    'rejected': '驳回', 'cancelled': '已取消'}


def transfer_signoff_history(tr):
    """这张转测单的全部会签轮次（含已作废轮次），供转测单页面/测试报告/导出共用。

    v17.11.5.0：会签意见原本只存在独立审批页，会签结束或退回后业务侧就看不到了。
    这里按 record_type + record_id 直接读审批引擎的历史实例，不动数据库结构。
    """
    if not tr:
        return []
    try:
        tid = str(int(tr.get('id') or 0))
    except Exception:
        return []
    current = (tr.get('wf_instance_id') or '').strip()
    try:
        db = _wf_main_db()
        instances = db.execute(
            "SELECT id, status, created_at, ended_at FROM wf_instances "
            "WHERE record_type='qt_transfer' AND record_id=? ORDER BY created_at, id", (tid,)).fetchall()
    except Exception:
        return []
    out = []
    for idx, inst in enumerate(instances, 1):
        try:
            tasks = db.execute("SELECT * FROM wf_tasks WHERE instance_id=? ORDER BY id",
                               (inst['id'],)).fetchall()
        except Exception:
            tasks = []
        status = inst['status'] or ''
        is_current = bool(current) and inst['id'] == current
        # 会签通过后被接测人退回修改 → 该轮作废（仍然保留在记录里）
        voided = (status == 'completed') and (not current or not is_current)
        rows = [{
            'assignee': t['assignee_name'] or str(t['assignee_id'] or ''),
            'status_text': _SIGNOFF_TASK_CN.get(t['status'] or '', t['status'] or ''),
            'status': t['status'] or '',
            'comment': (t['comment'] or '').strip(),
            'completed_at': t['completed_at'] or '',
            'is_sign': bool(t['is_sign']),
        } for t in tasks]
        out.append({
            'no': idx,
            'instance_id': inst['id'],
            'status': status,
            'status_text': _SIGNOFF_INST_CN.get(status, status),
            'created_at': inst['created_at'] or '',
            'ended_at': inst['ended_at'] or '',
            'is_current': is_current,
            'voided': voided,
            'tasks': rows,
        })
    return out


def transfer_workflow_action(ctx):
    """内置审批引擎动作：全部会签同意后把转测单推进到「待测试接收」。"""
    inst = ctx.get('instance') or {}
    if (inst.get('record_type') or '') != 'qt_transfer':
        return {'ok': True}
    try:
        tid = int(inst.get('record_id') or 0)
    except Exception:
        tid = 0
    tr = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_transfers'), (tid,))
    if not tr:
        return {'ok': False, 'message': '转测单不存在'}
    r = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_rounds'), (int(tr['round_id']),))
    camp = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_campaigns'),
                 (int(r['campaign_id']),)) if r else None
    if not camp or not r:
        return {'ok': False, 'message': '转测单所属任务/轮次不存在'}
    if _status_of_transfer(tr) != CONFIRM_DEV:
        return {'ok': True, 'message': '转测单已推进，跳过重复写回'}
    names = _approver_names(tr.get('dev_approvers') or '')
    labels = _wf_user_names()
    name_text = '；'.join(labels.get(x, x) for x in names) or (ctx.get('actor_name') or '研发会签')
    D.run('UPDATE %s SET confirm_status=?, dev_confirm_by=?, dev_confirm_at=?, '
          'scope_snapshot=?, updated_at=? WHERE id=?'
          % D.t('qt_transfers'), (CONFIRM_TEST, name_text, _now(), _scope_snapshot(r['id']),
                                _now(), int(tr['id'])))
    try:
        _write_change(tr, '确认状态', CONFIRM_DEV, CONFIRM_TEST, '研发会签全部通过')
    except Exception:
        pass
    _sync_campaign_confirm(camp['id'], CONFIRM_TEST)
    _sync_batch_confirm(camp['id'], CONFIRM_TEST, '', r['id'])
    return {'ok': True, 'message': '研发会签通过，已转测试接收'}


def _now():
    return _bos_now()


def _defect_return_url(default_url, bid):
    """返回缺陷列表时保留筛选/页码，并高亮刚编辑的缺陷。

    只接受本站部门测试内的相对路径，避免开放重定向；无 return_to 时回退默认页。
    """
    raw = (request.values.get('return_to') or '').strip()
    if raw:
        parts = urlsplit(raw)
        if not parts.scheme and not parts.netloc and parts.path.startswith('/dept_testing/'):
            default_url = raw
    parts = urlsplit(default_url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query['highlight'] = str(bid)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _same(a, b):
    return bool(a) and bool(b) and (a or '').strip() == (b or '').strip()


def _task(cid):
    # v17.11.6.0：一页里 _task 被反复读，按请求缓存（有写操作自动失效）。
    return dict(D.memo(('lean_task', int(cid)),
                       lambda: D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_campaigns'), (int(cid),)) or {}))


def _rounds(cid):
    return list(D.memo(('lean_rounds', int(cid)),
                       lambda: D.q('SELECT * FROM %s WHERE campaign_id=? ORDER BY id DESC' % D.t('qt_rounds'), (int(cid),))))


def _round(cid, rid=0):
    rows = _rounds(cid)
    if not rows:
        return None
    if rid:
        for r in rows:
            if int(r['id']) == int(rid):
                return r
        return None
    return rows[0]


def _task_back(cid, tab):
    """回跳精简版任务页时保留当前迭代，避免错误/提示后跳回最新一轮。"""
    try:
        rid = _as_int(request.form.get('round_id') or request.args.get('rid') or 0)
    except (TypeError, ValueError):
        rid = 0
    return url_for('dept_testing.task_detail', cid=cid, tab=tab, rid=rid or None)


def _round_for(cid):
    """POST 必须使用页面当前迭代，不能默认取最新一轮。"""
    try:
        rid = _as_int(request.form.get('round_id') or request.args.get('rid') or 0)
    except (TypeError, ValueError):
        rid = 0
    return _round(cid, rid)


def _product_owner(code):
    try:
        from plugin_system import get_plugin_db
        con = get_plugin_db('version_plan')
        row = con.execute('SELECT owner FROM version_plan_products WHERE code=?', (code or '',)).fetchone()
        return (row['owner'] if row else '') or ''
    except Exception:
        return ''


def _is_product_owner(code):
    if D.is_admin():
        return True
    owner = _product_owner(code)
    return bool(owner) and (_same(D.my_name(), owner) or _same(D.me(), owner))


def _is_test_owner(camp):
    return bool(camp) and (D.is_admin() or _same(D.my_name(), camp.get('owner')) or _same(D.me(), camp.get('owner')))


def _transfer(cid, rid=0):
    tr = D.transfer_of(rid) if rid else {}
    return tr or {}


def _status_of_transfer(tr):
    # 没有转测单的新迭代是「待研发确认」，不是「已接收」；否则第一次保存会被自己的状态拦截。
    if not tr:
        return CONFIRM_DEV
    return (tr.get('confirm_status') or '').strip() or CONFIRM_DEV


def _task_progress(cid):
    """任务列表口径：跨迭代并集，避免只显示最新一轮。"""
    p = D.campaign_progress(cid)
    return {
        'case_total': p['case_total'], 'executed': p['executed_case_count'],
        'pass': p['pass_count'], 'fail': p['fail_count'], 'blocked': p['blocked_count'],
        'notrun': max(p['case_total'] - p['executed_case_count'], 0),
        'progress': p['exec_rate'], 'rate': p['pass_rate'], 'defects': p.get('open_defects', 0),
        'iterations': p.get('iterations_total', 0), 'reqs_total': p.get('requirement_count', 0),
    }


# ---------------- 执行页：筛选下推 SQL + 分段渲染 ----------------
# 口径：筛选与命中总数都在库上算（WHERE / COUNT(*)），分段只决定先渲染哪一段；
# 搜索、下拉候选、批量动作都作用于整个迭代，不受当前这段限制。
EXEC_FILTERS = ('q', 'result', 'req', 'priority', 'case_type', 'test_env')
SCOPE_REQ_PAGE = 10          # 测试范围页每页多少个需求分组
SCOPE_CASES_PER_REQ = 60     # 单个需求分组内最多渲染多少条用例
SCOPE_BASE_CAP = 100         # 公共用例区最多渲染多少条
EXEC_PAGE_SIZE = 200

_EXEC_SELECT = ('SELECT cs.*, CASE WHEN r.demand_no IS NULL OR length(r.demand_no)=0 THEN r.code ELSE r.demand_no END AS _req_code, '
                'r.title AS _req_title FROM %s cs LEFT JOIN %s r ON r.id=cs.requirement_id '
                'LEFT JOIN %s p ON p.id=cs.point_id LEFT JOIN %s e ON e.case_id=cs.id AND e.round_id=?')

_EXEC_FROM = lambda: _EXEC_SELECT % (D.t('qt_cases'), D.t('qt_requirements'), D.t('qt_points'), D.t('qt_executions'))


def _exec_where(filters, ids):
    if not ids:
        return None, []
    parts = ['cs.deleted_at IS NULL', 'cs.id IN (%s)' % ','.join('?' * len(ids))]
    args = list(ids)
    kw = (filters.get('q') or '').strip()
    if kw:
        like = '%' + kw.replace('%', '').replace('_', '') + '%'
        parts.append('(cs.code LIKE ? OR cs.title LIKE ? OR COALESCE(r.demand_no, r.code, "") LIKE ?)')
        args += [like, like, like]
    result = (filters.get('result') or '').strip()
    if result in ('pass', 'fail', 'blocked', 'notrun'):
        parts.append('COALESCE(e.result, "notrun") = ?')
        args.append(result)
    for key, col in (('req', 'cs.requirement_id'),):
        v = str(filters.get(key) or '').strip()
        if v.isdigit():
            parts.append('%s = ?' % col)
            args.append(int(v))
    for key, col in (('priority', 'cs.priority'), ('case_type', 'cs.case_type'), ('test_env', 'cs.test_env')):
        v = (filters.get(key) or '').strip()
        if v:
            parts.append('%s = ?' % col)
            args.append(v)
    return ' AND '.join(parts), args


def _exec_group(rows):
    """按需求分组（保持需求顺序），未挂需求的进公共用例组。"""
    order, bucket = [], {}
    for c in rows:
        rid_ = int(c.get('requirement_id') or 0)
        if rid_ not in bucket:
            bucket[rid_] = []
            order.append(rid_)
        bucket[rid_].append(c)
    groups, base = [], []
    for rid_ in order:
        cases = bucket[rid_]
        if not rid_:
            base = cases
            continue
        req = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_requirements'), (rid_,)) or {}
        req = dict(req)
        req.setdefault('id', rid_)
        req['demand_no'] = req.get('demand_no') or ''
        req['code'] = req.get('code') or ('REQ-%s' % rid_)
        groups.append({'req': req, 'cases': cases})
    return groups, base


def _exec_page(rid, filters, raw_page, per=EXEC_PAGE_SIZE):
    """返回 (命中总数, 需求分组, 公共用例, 总段数, 当前段号)。"""
    ids = sorted(D.effective_case_ids(rid))
    where, args = _exec_where(filters, ids)
    if not where:
        return 0, [], [], 1, 1
    base = _EXEC_FROM()
    total = D.scalar('SELECT COUNT(*) FROM (%s WHERE %s)' % (base, where), tuple([rid] + args)) or 0
    pages = max(1, int((total + per - 1) // per))
    page = min(max(_as_int(raw_page, 1) or 1, 1), pages)
    rows = D.q(base + ' WHERE ' + where + ' ORDER BY cs.requirement_id, cs.id LIMIT ? OFFSET ?',
               tuple([rid] + args + [per, (page - 1) * per]))
    for row in rows:
        row.pop('_req_code', None)
        row.pop('_req_title', None)
    groups, base_cases = _exec_group(rows)
    return total, groups, base_cases, pages, page


def _exec_filter_options(rid):
    """下拉候选取全库字典，不由当前这段数据推导。"""
    ids = sorted(D.effective_case_ids(rid))
    if not ids:
        return {'priorities': [], 'types': [], 'envs': []}
    rows = D.q('SELECT DISTINCT priority, case_type, test_env FROM %s WHERE deleted_at IS NULL AND id IN (%s)'
               % (D.t('qt_cases'), ','.join('?' * len(ids))), tuple(ids))
    return {'priorities': sorted({x['priority'] for x in rows if x.get('priority')}),
            'types': sorted({x['case_type'] for x in rows if x.get('case_type')}),
            'envs': sorted({x['test_env'] for x in rows if x.get('test_env')})}


def _exec_req_options(rid):
    """需求下拉取本轮全部范围需求，不受分段影响。"""
    out = []
    for rid_ in sorted(D.scope_requirement_ids(rid)):
        req = D.one('SELECT * FROM %s WHERE id=? AND deleted_at IS NULL' % D.t('qt_requirements'), (rid_,))
        if not req:
            continue
        out.append({'id': req['id'],
                    'label': '%s %s' % (req.get('demand_no') or req.get('code') or '', req.get('title') or '')})
    return out



def _round_analysis(r):
    """本轮分析（原老转测页「本迭代分析」页签搬过来）：按范围需求算通过率、列失败用例、给结论。"""
    if not r:
        return None
    rid = int(r['id'])
    src = D.scope_source_map(rid)
    exmap = _case_exec_map(rid)
    req_rows = {}
    if src:
        marks = ','.join('?' * len(src))
        for x in D.q('SELECT * FROM %s WHERE id IN (%s)' % (D.t('qt_requirements'), marks), tuple(src.keys())):
            req_rows[int(x['id'])] = x
    reqs_out, failed = [], []
    for req_id, source in src.items():
        req = req_rows.get(int(req_id)) or {}
        ids = D.effective_case_ids(rid, {int(req_id)})
        if not ids:
            continue
        marks = ','.join('?' * len(ids))
        cases = D.q('SELECT id, code, title, priority FROM %s WHERE id IN (%s) ORDER BY code, id'
                    % (D.t('qt_cases'), marks), tuple(ids))
        cnt = {'pass': 0, 'fail': 0, 'blocked': 0, 'notrun': 0}
        for cs in cases:
            ex = exmap.get(int(cs['id'])) or {}
            res = (ex.get('result') or 'notrun')
            if res not in cnt:
                res = 'notrun'
            cnt[res] += 1
            if res == 'fail':
                failed.append({'case': cs, 'req': req, 'exec': ex})
        total = len(cases)
        reqs_out.append({'req': req, 'total': total, 'pass': cnt['pass'], 'fail': cnt['fail'],
                         'blocked': cnt['blocked'], 'notrun': cnt['notrun'],
                         'rate': round(cnt['pass'] * 100.0 / total, 0) if total else 0,
                         'source': source})
    reqs_out.sort(key=lambda x: (x['req'].get('code') or '', x['req'].get('id') or 0))
    return {'reqs': reqs_out, 'failed': failed,
            'conclusion': (r.get('conclusion') or '').strip(),
            'completed_by': r.get('completed_by') or '',
            'completed_at': r.get('completed_at') or '',
            'done': (r.get('status') or '') in ('已完成', '已归档')}

def _case_exec_map(rid):
    rows = D.q('SELECT * FROM %s WHERE round_id=?' % D.t('qt_executions'), (int(rid),))
    return {int(x['case_id']): x for x in rows}


def _exec_attachment_map(rid):
    rows = D.q('SELECT a.*, e.case_id FROM %s a JOIN %s e ON e.id=a.exec_id WHERE e.round_id=? ORDER BY a.id'
               % (D.t('qt_exec_attachments'), D.t('qt_executions')), (int(rid),))
    out = {}
    for a in rows:
        out.setdefault(int(a['case_id']), []).append(a)
    return out


def _bundle_context(rid):
    bundle = D.active_bundle(rid) if rid else None
    files = D.bundle_files(bundle['id']) if bundle else []
    history = D.q('SELECT * FROM %s WHERE round_id=? ORDER BY id DESC' % D.t('qt_transfer_bundles'), (rid,)) if rid else []
    primary = next((x for x in files if x.get('is_primary')), files[0] if files else None)
    return bundle, files, history, primary


def _task_defects(cid, extra_ids=None):
    """本任务台账缺陷；extra_ids 用来把本轮勾选进来的外部缺陷一起取出来（复验清单用）。"""
    extra = [int(x) for x in (extra_ids or []) if str(x).isdigit()]
    where = 'd.campaign_id=?'
    args = (int(cid),)
    if extra:
        where += ' OR d.id IN (%s)' % ','.join('?' * len(extra))
        args = (int(cid),) + tuple(extra)
    sql = (
        'SELECT d.*, c.name AS campaign_name, c.target_version, rd.name AS round_name, '
        'COALESCE(NULLIF(d.product_code,""), NULLIF(c.product_code,""), NULLIF(cs.product_code,""), "") AS prod_code, '
        'rd.version_no AS round_version, CASE WHEN r.demand_no IS NULL OR length(r.demand_no)=0 THEN r.code ELSE r.demand_no END AS req_code, r.title AS req_title, '
        'p.code AS point_code, p.title AS point_title, cs.code AS case_code, cs.title AS case_title, '
        'e.result AS exec_result, e.remark AS exec_remark '
        'FROM {dd} d LEFT JOIN {cc} c ON c.id=d.campaign_id '
        'LEFT JOIN {rr} rd ON rd.id=d.round_id '
        'LEFT JOIN {rq} r ON r.id=d.requirement_id '
        'LEFT JOIN {pp} p ON p.id=d.point_id '
        'LEFT JOIN {cs} cs ON cs.id=d.case_id '
        'LEFT JOIN {ee} e ON e.id=d.exec_id '
        'WHERE ' + where + ' '
        'ORDER BY CASE d.status WHEN "已关闭" THEN 2 WHEN "已解决" THEN 2 ELSE 0 END, d.id DESC'
    ).format(dd=D.t('qt_defects'), cc=D.t('qt_campaigns'), rr=D.t('qt_rounds'),
             rq=D.t('qt_requirements'), pp=D.t('qt_points'), cs=D.t('qt_cases'),
             ee=D.t('qt_executions'))
    rows = D.q(sql, args)
    for d in rows:
        d['display_no'] = d.get('bug_no') or D.defect_no(d)
    return rows


def _version_info(product, version):
    def _load():
        try:
            from plugin_system import get_plugin_db
            con = get_plugin_db('version_plan')
            row = con.execute('SELECT * FROM version_plan_versions WHERE version_no=? AND COALESCE(product_code,"")=?',
                              (version or '', product or '')).fetchone()
            return dict(row) if row else {}
        except Exception:
            return {}
    return dict(D.memo(('lean_version', (product or '', version or '')), _load))


DEV_DIRECTIONS = [('protocol', '协议栈'), ('iot', '物联网'), ('platform', '平台侧')]


def _parse_dev_confirm(form, old=None):
    """兼容旧入口：只解析三个方向的文本；确认状态/确认人沿用旧数据。"""
    old = old or {}
    data = {}
    for key, _label in DEV_DIRECTIONS:
        text = (form.get('dev_' + key) or '').strip()
        items = [x.strip(' -•') for x in text.splitlines() if x.strip(' -•')]
        prev = old.get(key) or {}
        data[key] = {'rows': items,
                     'confirmed': bool(prev.get('confirmed')),
                     'by': prev.get('by') or '',
                     'at': prev.get('at') or ''}
    data['assignees'] = dict(old.get('assignees') or {})
    return data


def _load_dev_confirm(raw, fallback_by='', fallback_at=''):
    try:
        data = json.loads(raw or '{}')
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    # v17.8.17：研发三方向从「协议栈 / 物理层 / 平台」改为「协议栈 / 物联网 / 平台侧」。
    # 老数据里的 physical 迁到 iot，页面和确认门禁才能继续识别。
    if data.get('physical') and not data.get('iot'):
        data['iot'] = data.get('physical')
    out = {'assignees': {}}
    raw_assignees = data.get('assignees') or {}
    if isinstance(raw_assignees, dict):
        for key, _label in DEV_DIRECTIONS:
            val = (raw_assignees.get(key) or '').strip()
            if val:
                out['assignees'][key] = val
    for key, _label in DEV_DIRECTIONS:
        item = data.get(key) or {}
        if isinstance(item, list):
            item = {'rows': item, 'confirmed': False}
        item = item if isinstance(item, dict) else {}
        rows = (item.get('rows') if isinstance(item, dict) else []) or (item.get('items') if isinstance(item, dict) else [])
        out[key] = {
            'rows': [str(x) for x in (rows or []) if str(x).strip()],
            'confirmed': bool(item.get('confirmed')) if isinstance(item, dict) else False,
            'by': (item.get('by') or fallback_by or '').strip() if isinstance(item, dict) else '',
            'at': (item.get('at') or fallback_at or '').strip() if isinstance(item, dict) else '',
        }
    return out


def _dev_assignee(data, key):
    """返回某方向的确认人；未指定时由产品负责人兜底，保证演示/单负责人场景可流转。"""
    val = ((data.get('assignees') or {}).get(key) or '').strip()
    return val


def _dev_confirm_ready(data):
    return all((data.get(k) or {}).get('rows') and (data.get(k) or {}).get('confirmed')
               for k, _ in DEV_DIRECTIONS)


def _accept_gate(r, tr, bundle, bundle_files, req_count, case_total):
    """接测前的六项事实门禁，不能只靠一个勾选框。

    v17.8.18：纯回归/纯补丁版本允许 0 条版本规划需求，但必须显式标记，
    避免“忘了挂需求”被误放行。
    """
    r = r or {}
    tr = tr or {}
    bundle = bundle or {}
    pure_regression = bool(int(r.get('pure_regression') or 0))
    req_ok = int(req_count or 0) >= 1 or pure_regression
    checks = [
        {'key': 'change', 'label': '版本改动点', 'ok': bool((r.get('description') or '').strip()),
         'hint': '本迭代修改点为空，请先在「编辑当前迭代」补充'},
        {'key': 'swcode', 'label': '软件版本编号', 'ok': bool((tr.get('software_version_code') or '').strip()),
         'hint': '转测单缺少全公司唯一的软件版本编号'},
        {'key': 'files', 'label': '被测文件', 'ok': bool(bundle_files or (bundle.get('external_link') or '').strip()),
         'hint': '还没有上传主包/配套文件，也没有外部获取链接'},
        {'key': 'period', 'label': '测试周期', 'ok': bool((r.get('start_date') or '').strip() and (r.get('end_date') or '').strip()),
         'hint': '迭代开始/结束日期未填，测试周期无法约束'},
        {'key': 'reqs', 'label': '版本规划需求', 'ok': req_ok,
         'hint': '本迭代没有带入版本规划需求；纯回归/纯补丁版本请在迭代设置里勾选「纯回归」，并写明原因'},
        {'key': 'cases', 'label': '测试用例', 'ok': int(case_total or 0) >= 1,
         'hint': '用例范围为 0，请先从用例库增补或新增需求用例'},
    ]
    return {'checks': checks, 'ok': all(x['ok'] for x in checks),
            'missing': [x['label'] for x in checks if not x['ok']]}


def _parse_sections(raw):
    out = []
    for line in (raw or '').splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split('|')]
        out.append({'section': parts[0] if parts else '', 'item': parts[1] if len(parts) > 1 else '',
                    'note': parts[2] if len(parts) > 2 else ''})
    return out


def _scope_snapshot(rid):
    req_ids = sorted(D.scope_requirement_ids(rid))
    case_ids = sorted(D.effective_case_ids(rid))
    snap = {'requirements': req_ids, 'cases': case_ids,
            'requirement_count': len(req_ids), 'case_count': len(case_ids)}
    # 转测范围同时记下版本规划已确认的“版本构成”指纹，后续查转测依据不用回翻版本页。
    try:
        row = D.one('SELECT c.product_code, r.version_no FROM %s r JOIN %s c ON c.id=r.campaign_id '
                    'WHERE r.id=?' % (D.t('qt_rounds'), D.t('qt_campaigns')), (int(rid),))
        if row and row.get('version_no'):
            from plugin_system import get_plugin_db
            con = get_plugin_db('version_plan')
            v = con.execute(
                'SELECT composition_hash, composition_confirmed_at, composition_confirmed_by, composition_snapshot '
                'FROM version_plan_versions WHERE version_no=? AND COALESCE(product_code,"")=? LIMIT 1',
                (row['version_no'], row.get('product_code') or '')).fetchone()
            if v:
                snap['version_scope'] = {
                    'version_no': row['version_no'], 'product_code': row.get('product_code') or '',
                    'confirmed': bool(v['composition_hash']),
                    'hash': v['composition_hash'] or '',
                    'confirmed_at': v['composition_confirmed_at'] or '',
                    'confirmed_by': v['composition_confirmed_by'] or '',
                }
            con.close()
    except Exception:
        pass
    return json.dumps(snap, ensure_ascii=False)


def _selected_req_ids(form, cid):
    """转测单勾选的需求：只接受当前任务下的有效需求，去重保序。"""
    valid = {int(x['id']): x for x in D.q(
        'SELECT * FROM %s WHERE campaign_id=? AND deleted_at IS NULL' % D.t('qt_requirements'), (int(cid),))}
    out = []
    for raw in form.getlist('new_feature_req_ids'):
        try:
            rid = int(raw)
        except (TypeError, ValueError):
            continue
        if rid in valid and rid not in out:
            out.append(rid)
    codes = [str(x).strip() for x in form.getlist('new_feature_codes') if str(x).strip()]
    for code in codes:
        for rid, req in valid.items():
            if (req.get('code') or '') == code and rid not in out:
                out.append(rid)
    return out, valid


def _write_change(transfer, field, old, new, reason=''):
    D.run('INSERT INTO %s(transfer_id, field, old_value, new_value, reason, operator, created_at) '
          'VALUES (?,?,?,?,?,?,?)' % D.t('qt_transfer_changes'),
          (int(transfer['id']), field, str(old or '')[:2000], str(new or '')[:2000], reason or '',
           D.my_name(), _now()))


def _sync_campaign_confirm(cid, status, code=''):
    D.run('UPDATE %s SET confirm_status=?, software_version_code=CASE WHEN ?<>"" THEN ? ELSE software_version_code END, '
          'updated_at=? WHERE id=?' % D.t('qt_campaigns'), (status, code or '', code or '', _now(), int(cid)))


def _sync_batch_confirm(cid, status, code='', rid=0):
    sql = 'SELECT id FROM %s WHERE campaign_id=?' % D.t('dt_batches')
    args = [int(cid)]
    if rid:
        sql += ' AND round_id=?'
        args.append(int(rid))
    for b in D.q(sql, tuple(args)):
        D.run('UPDATE %s SET confirm_status=?, software_version_code=CASE WHEN ?<>"" THEN ? ELSE software_version_code END, '
              'test_owner=COALESCE(NULLIF(test_owner,""),?), updated_at=? WHERE id=?'
              % D.t('dt_batches'),
              (status, code or '', code or '', (_task(cid) or {}).get('owner') or '', _now(), b['id']))


def _set_version_status(product, version, status):
    try:
        from plugin_system import get_plugin_db
        con = get_plugin_db('version_plan')
        con.execute('UPDATE version_plan_versions SET status=?, updated_at=? WHERE version_no=? AND COALESCE(product_code,"")=?',
                    (status, _now(), version or '', product or ''))
        con.commit()
    except Exception:
        pass


# ---------------- 总览 ----------------
def _home_payload():
    camps = D.q('SELECT * FROM %s ORDER BY CASE status WHEN "active" THEN 0 ELSE 1 END, id DESC'
                % D.t('qt_campaigns'))
    rows = []
    pending_confirm = 0
    independent_count = 0
    for c in camps:
        r = _round(c['id'])
        # v17.11.4.0：总览与任务列表同一口径（跨迭代累计），不再只取最新一轮
        p = _task_progress(c['id'])
        tr = _transfer(c['id'], (r or {}).get('id', 0))
        st = _status_of_transfer(tr)
        if st in (CONFIRM_DEV, CONFIRM_TEST):
            pending_confirm += 1
        kind = D.task_kind_of(c)
        if kind == D.TASK_KIND_INDEPENDENT:
            independent_count += 1
        rows.append({'camp': c, 'stats': p, 'confirm': st, 'round': r, 'transfer': tr, 'kind': kind})
    open_defects = D.scalar('SELECT COUNT(*) FROM %s WHERE %s'
                            % (D.t('qt_defects'), defect_open_where('status')))
    baseline_count = D.scalar('SELECT COUNT(*) FROM %s WHERE campaign_id=0 AND deleted_at IS NULL'
                              % D.t('qt_cases'))
    case_total = D.scalar('SELECT COUNT(*) FROM %s WHERE deleted_at IS NULL' % D.t('qt_cases'))
    return {'tasks': rows, 'open_defects': open_defects, 'pending_confirm': pending_confirm,
            'baseline_count': baseline_count, 'case_total': case_total, 'camps': len(camps),
            'independent_count': independent_count}


@blueprint.route('/home')
def home():
    data = D.cached_short('lean_home', _home_payload)
    return render_template('qt_lean_home.html', **_ctx(page='overview', **data))


# ---------------- 测试任务 ----------------
TASKS_PAGE_SIZE = 20


def _tasks_payload(filters=None):
    """测试任务列表：搜索 + 分页 + 批量取轮次/转测单（v17.9.37.0）。

    上一版把全部任务一次读出来，每行再单独查 4 次（轮次数、发布轮、当前轮、转测单），
    任务一多就是 N+1。现在筛选、总数都下推到 SQL，只对本页 20 条补统计，
    轮次/转测单改成按本页 id 一次 IN 查回来。
    """
    filters = filters or {}
    where, args = [], []
    kw = (filters.get('q') or '').strip()
    if kw:
        cond, cond_args = listkit.like_any(kw, ['c.name', 'c.product_code', 'c.target_version',
                                               'c.software_version_code', 'c.owner'])
        where.append('(%s)' % cond)
        args.extend(cond_args)
    status = (filters.get('status') or '').strip()
    if status:
        where.append('c.status=?')
        args.append(status)
    # v17.9.54.0 任务类型筛选：不传时行为与以前完全一致（全部任务）
    kind = (filters.get('kind') or '').strip()
    if kind in (D.TASK_KIND_VERSION, D.TASK_KIND_INDEPENDENT):
        where.append('COALESCE(c.task_kind,"版本转测")=?')
        args.append(kind)
    clause = (' WHERE ' + ' AND '.join(where)) if where else ''
    total = D.scalar('SELECT COUNT(*) FROM %s c%s' % (D.t('qt_campaigns'), clause), tuple(args))
    page, size = listkit.parse_page(filters, TASKS_PAGE_SIZE)
    pages = max(1, (int(total) + size - 1) // size)
    page = min(page, pages)
    offset = (page - 1) * size
    camps = D.q('SELECT c.* FROM %s c%s ORDER BY CASE c.status WHEN "active" THEN 0 ELSE 1 END, c.id DESC '
                'LIMIT ? OFFSET ?' % (D.t('qt_campaigns'), clause), tuple(args) + (size, offset))

    cids = [int(c['id']) for c in camps]
    rounds_by_camp, round_count, release_round = {}, {}, {}
    if cids:
        marks = ','.join('?' * len(cids))
        for r in D.q('SELECT * FROM %s WHERE campaign_id IN (%s) ORDER BY iteration_no, id'
                     % (D.t('qt_rounds'), marks), tuple(cids)):
            cid = int(r['campaign_id'])
            rounds_by_camp.setdefault(cid, []).append(r)
            round_count[cid] = round_count.get(cid, 0) + 1
            if int(r.get('is_release') or 0):
                release_round[cid] = r          # ORDER BY id 升序，后者覆盖前者 = 最新发布轮
    current_round = {cid: (rows[-1] if rows else None) for cid, rows in rounds_by_camp.items()}
    transfer_by_round = {}
    rids = [int(r['id']) for r in current_round.values() if r]
    if rids:
        for tr in D.q('SELECT * FROM %s WHERE round_id IN (%s)'
                      % (D.t('qt_transfers'), ','.join('?' * len(rids))), tuple(rids)):
            transfer_by_round[int(tr['round_id'])] = tr

    rows = []
    for c in camps:
        cid = int(c['id'])
        r = current_round.get(cid)
        tr = transfer_by_round.get(int(r['id'])) if r else None
        rows.append({'camp': c, 'round': r, 'stats': _task_progress(cid),
                     'round_count': round_count.get(cid, 0),
                     'release_round': release_round.get(cid),
                     'kind': D.task_kind_of(c),
                     'confirm': _status_of_transfer(tr or {})})
    return {'rows': rows, 'total': int(total), 'cur_page': page, 'page_count': pages,
            'page_size': size, 'kw': kw, 'status': status, 'kind': kind,
            'qs': listkit.pager_qs(request.query_string)}


@blueprint.route('/tasks')
def tasks():
    filters = request.args.to_dict()
    cache_key = 'lean_tasks:%s' % request.query_string.decode('utf-8', 'ignore')
    data = D.cached_short(cache_key, lambda: _tasks_payload(filters))
    return render_template('qt_lean_tasks.html', **_ctx(page='tasks', **data))


# ---------------- 独立测试（v17.9.54.0） ----------------
# 有版本走版本转测；没有版本的验证需求/缺陷，走独立测试单独留证据，不进版本发布门禁。
INDEPENDENT_DEMAND_LIMIT = 50
INDEPENDENT_DEFECT_LIMIT = 200
INDEPENDENT_DEMAND_STATUS = ('方案已定', '交付中', '待验收确认')


def _demand_query(sql, args=()):
    """跨插件只读需求工单库；任何异常都当“没有数据”处理，不影响独立测试页面打开。"""
    try:
        from plugin_system import get_plugin_db
        con = get_plugin_db('demand_order')
        try:
            return [dict(x) for x in con.execute(sql, args).fetchall()]
        finally:
            con.close()
    except Exception:
        return []


INDEPENDENT_LIST_LIMIT = 300      # 单次渲染上限（只管展示，搜索永远搜全库）


def _uniq_ints(values):
    """勾选 id 去重保序：页面用隐藏域提交，重复值会把“单次最多 N 条”算错。"""
    out = []
    for x in values or []:
        s = str(x).strip()
        if s.isdigit() and int(s) not in out:
            out.append(int(s))
    return out


def _ind_demand_where(product='', kw=''):
    """候选需求的公共条件：没进任何版本、状态在可测区间。

    测试方案是否已固定不再作为 WHERE 条件（v17.11.0.1）：条件写进 SQL 会让“差一步”的需求
    整条消失，用户只看到空列表。现在全部列出来，能不能勾由 _ind_demand_ready() 逐行判定，
    做不到的行给出原因和去处。
    """
    sql = (" FROM demand_order_orders "
           "WHERE COALESCE(version_no,'')='' AND COALESCE(status,'') IN ('方案已定','交付中','待验收确认') "
           "AND COALESCE(review_result,'') NOT IN ('不做','不通过','驳回','已拒绝')")
    args = []
    if product:
        sql += " AND COALESCE(product_code,'')=?"
        args.append(product)
    if kw:
        sql += " AND (no LIKE ? OR title LIKE ?)"
        args += ['%' + kw + '%', '%' + kw + '%']
    return sql, args


def _ind_demand_ready(row):
    """一条需求能不能进独立测试：测试方案必须已固定（否则带不出用例快照）。"""
    return bool(((row or {}).get('test_plan_locked_at') or '').strip())


def _ind_demand_meta(rows):
    """补“已固定方案里的用例数”“是否已被别的独立测试占用”“不能选的原因”。"""
    counts, used = {}, {}
    if rows:
        ids = [int(r['id']) for r in rows]
        marks = ','.join('?' * len(ids))
        for x in D.q('SELECT r.demand_id, COUNT(cs.id) AS n FROM %s r LEFT JOIN %s cs '
                     'ON cs.requirement_id=r.id AND cs.deleted_at IS NULL '
                     'WHERE r.campaign_id=0 AND r.deleted_at IS NULL AND r.demand_id IN (%s) '
                     'GROUP BY r.demand_id' % (D.t('qt_requirements'), D.t('qt_cases'), marks), tuple(ids)):
            counts[int(x['demand_id'] or 0)] = int(x['n'] or 0)
        for x in D.q('SELECT r.demand_id, r.campaign_id, c.name FROM %s r JOIN %s c ON c.id=r.campaign_id '
                     'WHERE r.demand_id>0 AND r.deleted_at IS NULL AND COALESCE(c.task_kind,"")=?'
                     % (D.t('qt_requirements'), D.t('qt_campaigns')), (D.TASK_KIND_INDEPENDENT,)):
            used[int(x['demand_id'])] = {'campaign_id': int(x['campaign_id']), 'name': x['name']}
    for r in rows:
        r['case_count'] = counts.get(int(r['id']), 0)
        r['used'] = used.get(int(r['id']))
        r['plan_locked'] = _ind_demand_ready(r)
        r['blocked_reason'] = '' if r['plan_locked'] else '测试方案未固定'
    return rows


def _independent_demand_rows(product='', kw=''):
    """候选需求（按展示上限截断）+ 全库命中总数 + 可建单/还差一步的条数。

    排序把“方案已固定”的排前面，避免 300 条截断把可选项挤掉。
    """
    where, args = _ind_demand_where(product, kw)
    rows = _demand_query('SELECT *' + where +
                         ' ORDER BY (COALESCE(test_plan_locked_at,"")<>"") DESC, id DESC LIMIT %d'
                         % INDEPENDENT_LIST_LIMIT, tuple(args))
    total, ready = 0, 0
    cnt = _demand_query('SELECT COUNT(*) AS n, '
                        'SUM(CASE WHEN COALESCE(test_plan_locked_at,"")<>"" THEN 1 ELSE 0 END) AS r'
                        + where, tuple(args))
    if cnt:
        total = int(cnt[0].get('n') or 0)
        ready = int(cnt[0].get('r') or 0)
    stats = {'total': total, 'ready': ready, 'blocked': max(0, total - ready)}
    return _ind_demand_meta(rows), stats


def _independent_demands_by_ids(ids, product=''):
    """按 id 取回勾选的需求：建单校验不能只看“当前页渲染出来的行”，否则搜索后勾选会被判无效。"""
    ids = [int(x) for x in ids if str(x).isdigit()]
    if not ids:
        return {}
    where, args = _ind_demand_where(product, '')
    where += ' AND id IN (%s)' % ','.join('?' * len(ids))
    rows = _demand_query('SELECT *' + where, tuple(args + ids))
    _ind_demand_meta(rows)
    return {int(r['id']): r for r in rows}


def _ind_defect_where(kw='', product='', scope='product'):
    sql = (' FROM %s d LEFT JOIN %s c ON c.id=d.campaign_id '
           'WHERE %s'
           % (D.t('qt_defects'), D.t('qt_campaigns'), defect_open_where('d.status')))
    args = []
    if scope != 'all':
        # 已归属任务：只留本产品的；未归任务的独立缺陷（campaign_id=0）与历史无产品码的一律保留，避免漏选
        sql += ' AND (COALESCE(d.campaign_id,0)=0 OR COALESCE(c.product_code,"")=? OR COALESCE(c.product_code,"")="")'
        args.append(product or '')
    if kw:
        sql += ' AND (d.bug_no LIKE ? OR d.title LIKE ? OR d.description LIKE ? OR d.found_version LIKE ?)'
        args += ['%' + kw + '%'] * 4
    return sql, args


def _ind_defect_fill(rows):
    for r in rows:
        r['display_no'] = D.defect_no(r)
        r['status_label'] = D.status_label(r.get('status'))
        r['camp_label'] = r.get('camp_name') or '独立缺陷（未归任务）'
    return rows


def _independent_defect_rows(kw='', product='', scope='product'):
    """候选缺陷（未关闭即可复验）+ 全库命中总数。"""
    sql, args = _ind_defect_where(kw, product, scope)
    rows = D.q('SELECT d.*, c.name AS camp_name, COALESCE(c.task_kind,"") AS camp_kind, '
               'c.target_version AS camp_version, COALESCE(c.product_code,"") AS camp_product'
               + sql + ' ORDER BY d.id DESC LIMIT %d' % INDEPENDENT_LIST_LIMIT, tuple(args))
    total = 0
    cnt = D.q('SELECT COUNT(*) AS n' + sql, tuple(args))
    if cnt:
        total = int(cnt[0].get('n') or 0)
    return _ind_defect_fill(rows), total


def _independent_defects_by_ids(ids):
    ids = [int(x) for x in ids if str(x).isdigit()]
    if not ids:
        return {}
    rows = D.q('SELECT d.*, c.name AS camp_name, COALESCE(c.task_kind,"") AS camp_kind, '
               'c.target_version AS camp_version, COALESCE(c.product_code,"") AS camp_product '
               'FROM %s d LEFT JOIN %s c ON c.id=d.campaign_id '
               'WHERE COALESCE(d.status,"")<>"已关闭" AND d.id IN (%s)'
               % (D.t('qt_defects'), D.t('qt_campaigns'), ','.join('?' * len(ids))), tuple(ids))
    return {int(r['id']): r for r in _ind_defect_fill(rows)}


@blueprint.route('/tasks/independent/new', methods=['GET', 'POST'])
def task_independent_new():
    """新建独立测试：选需求/缺陷 → 测试单 → 建任务并带出用例。"""
    if D.role() not in ('admin', 'user'):
        flash('当前账号是访客，不能新建测试任务', 'error')
        return redirect(url_for('dept_testing.tasks'))
    products = _products()
    product = (request.values.get('product') or '').strip()
    kw_d = (request.values.get('dq') or '').strip()
    kw_b = (request.values.get('bq') or '').strip()
    scope = 'all' if (request.values.get('dscope') or '').strip() == 'all' else 'product'
    demands, demand_stats = _independent_demand_rows(product, kw_d) if product else ([], {})
    demand_total = int((demand_stats or {}).get('total') or 0)
    defects, defect_total = _independent_defect_rows(kw_b, product, scope) if product else ([], 0)
    users = _platform_users()

    # 片段请求：搜索 / 换产品 / 换缺陷范围只刷两块候选列表，不重载整页
    # —— 页面已填的测试单与已勾选的需求/缺陷都不会被冲掉（v17.9.54.1）
    if request.method == 'GET' and (request.args.get('frag') or '') == '1':
        frag_ctx = dict(product=product, scope=scope, demand_limit=INDEPENDENT_DEMAND_LIMIT,
                        defect_limit=INDEPENDENT_DEFECT_LIMIT, list_limit=INDEPENDENT_LIST_LIMIT)
        return jsonify({
            'ok': True, 'product': product, 'scope': scope,
            'demand': {'html': render_template('qt_ind_demand_body.html', demands=demands,
                                               demand_total=demand_total, demand_stats=demand_stats,
                                               kw=kw_d, **frag_ctx),
                       'total': demand_total, 'shown': len(demands), 'stats': demand_stats},
            'defect': {'html': render_template('qt_ind_defect_body.html', defects=defects,
                                               defect_total=defect_total, kw=kw_b, **frag_ctx),
                       'total': defect_total, 'shown': len(defects)},
        })
    valid_users = set()
    for u in users:
        for x in ((u.get('username') or ''), (u.get('display_name') or '')):
            if x:
                valid_users.add(x)

    form_state = {
        'product': product, 'subject': (request.values.get('subject') or '').strip(),
        'owner': (request.values.get('owner') or D.my_name() or '').strip(),
        'start': (request.values.get('start') or '').strip(),
        'end': (request.values.get('end') or '').strip(),
        'note': (request.values.get('note') or '').strip(),
        'focus': (request.values.get('focus') or '').strip(),
        'demand_ids': _uniq_ints(request.values.getlist('demand_ids')),
        'defect_ids': _uniq_ints(request.values.getlist('defect_ids')),
        'scope': scope,
    }

    if request.method == 'POST':
        errs = []
        if not product:
            errs.append('请先选择产品')
        if not form_state['subject']:
            errs.append('请填写被测对象（如 NB3 9.9.15 已发布版本、NB2 样机+9.9.16）')
        if not form_state['owner'] or form_state['owner'] not in valid_users:
            errs.append('测试负责人「%s」不是系统里的有效账号或姓名，请从人员中选择' % form_state['owner'])
        if form_state['start'] and form_state['end'] and form_state['start'] > form_state['end']:
            errs.append('测试结束日期不能早于开始日期')
        if not form_state['demand_ids'] and not form_state['defect_ids']:
            errs.append('请至少选择一条需求或一条缺陷')
        if len(form_state['demand_ids']) > INDEPENDENT_DEMAND_LIMIT:
            errs.append('单次最多选 %d 条需求，请分批建立' % INDEPENDENT_DEMAND_LIMIT)
        if len(form_state['defect_ids']) > INDEPENDENT_DEFECT_LIMIT:
            errs.append('单次最多选 %d 条缺陷，请分批建立' % INDEPENDENT_DEFECT_LIMIT)
        # 勾选的项按 id 回库校验：搜索只影响列表展示，不能因为“当前没渲染出来”就把有效勾选判无效
        picked = _independent_demands_by_ids(form_state['demand_ids'], product)
        orders = []
        for oid in form_state['demand_ids']:
            row = picked.get(oid)
            if not row:
                errs.append('需求 #%s 不在可测范围里（可能已纳入版本或测试方案未固定）' % oid)
                continue
            if not row.get('plan_locked'):
                errs.append('需求 %s 的测试方案还没固定，带不出用例快照；先去需求工单固定测试方案' % row.get('no'))
                continue
            if row.get('used'):
                errs.append('需求 %s 已在独立测试「%s」中，请直接进入该任务' % (row.get('no'), row['used']['name']))
                continue
            orders.append(row)
        picked_defects = _independent_defects_by_ids(form_state['defect_ids'])
        chosen_defects = [picked_defects[i] for i in form_state['defect_ids'] if i in picked_defects]
        if form_state['defect_ids'] and len(chosen_defects) != len(form_state['defect_ids']):
            errs.append('部分缺陷已关闭或不存在，请重新选择')
        if errs:
            for e in errs[:6]:
                flash(e, 'error')
        else:
            try:
                cid, rid = D.create_independent_campaign(
                    D.my_name(), product, form_state['subject'], form_state['owner'],
                    form_state['start'], form_state['end'], form_state['note'], form_state['focus'],
                    form_state['subject'])
                # 需求：建任务内需求副本 + 复制已固定的需求用例快照（与版本转测同一套机制）
                import version_chain
                req_ids = version_chain._ensure_requirements(cid, orders, D.my_name()) if orders else []
                for order, req_id in zip(orders, req_ids):
                    test_design.copy_to_campaign(order, cid, req_id, D.my_name())
                    for case in D.q('SELECT id FROM %s WHERE campaign_id=? AND requirement_id=? '
                                    'AND deleted_at IS NULL' % D.t('qt_cases'), (cid, req_id)):
                        D.run('INSERT OR IGNORE INTO %s(round_id, case_id, created_at) VALUES (?,?,?)'
                              % D.t('qt_iter_cases'), (rid, int(case['id']), D.now()))
                if req_ids:
                    version_chain._bind_round_requirements(rid, req_ids)
                # v17.9.54.3：缺陷不再生成「验证缺陷」用例，只纳入本轮缺陷复验清单
                for defect in chosen_defects:
                    D.link_independent_defect(cid, rid, int(defect['id']),
                                              defect.get('display_no') or defect.get('bug_no') or '',
                                              '复验', 0, D.my_name())
                # 首轮范围生成后同步批次投影，需求详情可以立刻看到“已进入独立测试”
                D.sync_round(rid)
                flash('独立测试已创建：%s。已带入 %d 条需求、%d 条缺陷（缺陷走「缺陷复验」，不占用例）；'
                      '测试单已确认，可直接开始执行。'
                      % ('独立测试 · ' + form_state['subject'], len(orders), len(chosen_defects)), 'success')
                return redirect(url_for('dept_testing.task_detail', cid=cid, tab='scope', rid=rid))
            except Exception as exc:
                flash('创建独立测试失败：%s' % exc, 'error')

    return render_template('qt_lean_task_independent.html', **_ctx(
        page='tasks', products=products, product=product, demands=demands, defects=defects,
        users=users, form=form_state, scope=scope,
        demand_total=demand_total, demand_stats=demand_stats, defect_total=defect_total, kw_d=kw_d, kw_b=kw_b,
        demand_limit=INDEPENDENT_DEMAND_LIMIT, defect_limit=INDEPENDENT_DEFECT_LIMIT,
        list_limit=INDEPENDENT_LIST_LIMIT, can_create=True))


@blueprint.route('/tasks/<int:cid>/independent/round/new', methods=['POST'])
def task_independent_round_new(cid):
    """独立测试再开一轮验证：沿用上一轮范围，可补新缺陷，免会签。"""
    camp = _task(cid)
    if not camp:
        flash('测试任务不存在', 'error')
        return redirect(url_for('dept_testing.tasks'))
    if not D.is_independent_task(camp):
        flash('只有独立测试可以在本页新开验证轮；版本任务请到版本规划发起回归', 'error')
        return redirect(url_for('dept_testing.task_detail', cid=cid))
    if not (_is_test_owner(camp) or D.can_edit(camp)):
        flash('只有测试负责人或测试管理员可以新开验证轮', 'error')
        return redirect(url_for('dept_testing.task_detail', cid=cid))
    prev = _round(cid)
    rid = D.create_independent_round(cid, (request.form.get('description') or '').strip(),
                                     (request.form.get('start_date') or '').strip(),
                                     (request.form.get('end_date') or '').strip(),
                                     (request.form.get('focus') or '').strip(), D.my_name())
    if not rid:
        flash('新开验证轮失败', 'error')
        return redirect(url_for('dept_testing.task_detail', cid=cid))
    # 沿用上一轮范围：需求与用例整段继承，避免复测还要重新勾一遍
    if prev:
        for r in D.q('SELECT requirement_id FROM %s WHERE round_id=?' % D.t('qt_iter_reqs'), (prev['id'],)):
            D.run('INSERT OR IGNORE INTO %s(round_id, requirement_id, updated_at) VALUES (?,?,?)'
                  % D.t('qt_iter_reqs'), (rid, int(r['requirement_id']), D.now()))
        for r in D.q('SELECT case_id FROM %s WHERE round_id=?' % D.t('qt_iter_cases'), (prev['id'],)):
            D.run('INSERT OR IGNORE INTO %s(round_id, case_id, created_at) VALUES (?,?,?)'
                  % D.t('qt_iter_cases'), (rid, int(r['case_id']), D.now()))
    # 追加要复验的缺陷（按 id 回库取，不受列表展示与产品范围影响）
    picked = _independent_defects_by_ids([int(x) for x in request.form.getlist('defect_ids') if str(x).isdigit()])
    added = 0
    for did in [int(x) for x in request.form.getlist('defect_ids') if str(x).isdigit()]:
        defect = picked.get(did)
        if not defect:
            continue
        D.link_independent_defect(cid, rid, did, defect.get('display_no') or '', '复验', 0, D.my_name())
        added += 1
    D.sync_round(rid)
    flash('验证轮已创建：本轮 %d 条用例、%d 条待复验缺陷。免会签，可直接执行。'
          % (D.round_stats(rid)['case_total'], added or len(D.independent_links(rid))),
          'success')
    return redirect(url_for('dept_testing.task_detail', cid=cid, tab='scope', rid=rid))


def _delete_in(con, table, column, ids):
    ids = [int(x) for x in ids]
    if not ids:
        return
    marks = ','.join('?' * len(ids))
    con.execute('DELETE FROM %s WHERE %s IN (%s)' % (table, column, marks), tuple(ids))


@blueprint.route('/tasks/<int:cid>/delete', methods=['POST'])
def task_delete(cid):
    """平台管理员删除错误创建的测试任务。

    测试任务的数据边界相对封闭：迭代、需求/用例快照、执行记录、缺陷、报告、批次投影
    和附件都归这个任务所有，可以整体清理，不影响需求工单和版本规划的主数据。
    """
    if not D.is_platform_admin():
        flash('只有平台管理员可以删除测试任务', 'error')
        return redirect(url_for('dept_testing.tasks'))
    camp = _task(cid)
    if not camp:
        flash('测试任务不存在或已删除', 'error')
        return redirect(url_for('dept_testing.tasks'))
    done_round = D.one("SELECT id FROM %s WHERE campaign_id=? AND status IN ('已完成','已归档') LIMIT 1"
                       % D.t('qt_rounds'), (cid,))
    if done_round:
        flash('这个任务已经有完成的测试轮次，执行记录、缺陷和报告是发布证据，不能整任务删除。'
              '如果发布后发现问题，请在任务页新建回归轮登记；误建的任务请先联系平台管理员走数据纠错。',
              'error')
        return redirect(url_for('dept_testing.task_detail', cid=cid, tab='exec'))

    con = D.db()
    try:
        round_ids = [int(x['id']) for x in D.q(
            'SELECT id FROM %s WHERE campaign_id=?' % D.t('qt_rounds'), (cid,))]
        req_ids = [int(x['id']) for x in D.q(
            'SELECT id FROM %s WHERE campaign_id=?' % D.t('qt_requirements'), (cid,))]
        case_ids = [int(x['id']) for x in D.q(
            'SELECT id FROM %s WHERE campaign_id=?' % D.t('qt_cases'), (cid,))]
        exec_ids = []
        if round_ids:
            marks = ','.join('?' * len(round_ids))
            exec_ids = [int(x['id']) for x in D.q(
                'SELECT id FROM %s WHERE round_id IN (%s)' % (D.t('qt_executions'), marks),
                tuple(round_ids))]
            transfer_ids = [int(x['id']) for x in D.q(
                'SELECT id FROM %s WHERE round_id IN (%s)' % (D.t('qt_transfers'), marks),
                tuple(round_ids))]
        else:
            transfer_ids = []
        batch_ids = [int(x['id']) for x in D.q(
            'SELECT id FROM %s WHERE campaign_id=?' % D.t('dt_batches'), (cid,))]

        con.execute('BEGIN IMMEDIATE')
        _delete_in(con, D.t('dt_items'), 'batch_id', batch_ids)
        _delete_in(con, D.t('dt_batches'), 'campaign_id', [cid])
        _delete_in(con, D.t('qt_defect_mutes'), 'exec_id', exec_ids)
        _delete_in(con, D.t('qt_exec_attachments'), 'exec_id', exec_ids)
        _delete_in(con, D.t('qt_executions'), 'round_id', round_ids)
        _delete_in(con, D.t('qt_round_fix_defects'), 'round_id', round_ids)
        _delete_in(con, D.t('qt_transfer_changes'), 'transfer_id', transfer_ids)
        _delete_in(con, D.t('qt_transfers'), 'round_id', round_ids)
        _delete_in(con, D.t('qt_reports'), 'round_id', round_ids)
        _delete_in(con, D.t('qt_iter_reqs'), 'round_id', round_ids)
        _delete_in(con, D.t('qt_iter_cases'), 'round_id', round_ids)
        _delete_in(con, D.t('qt_iter_exclusions'), 'round_id', round_ids)
        _delete_in(con, D.t('qt_case_suite_items'), 'case_id', case_ids)
        _delete_in(con, D.t('qt_case_reviewers'), 'case_id', case_ids)
        _delete_in(con, D.t('qt_case_review_logs'), 'case_id', case_ids)
        _delete_in(con, D.t('qt_req_case_links'), 'case_id', case_ids)
        _delete_in(con, D.t('qt_req_case_links'), 'requirement_id', req_ids)
        _delete_in(con, D.t('qt_defects'), 'campaign_id', [cid])
        _delete_in(con, D.t('qt_defect_mute_rules'), 'campaign_id', [cid])
        _delete_in(con, D.t('qt_points'), 'campaign_id', [cid])
        _delete_in(con, D.t('qt_cases'), 'campaign_id', [cid])
        _delete_in(con, D.t('qt_requirements'), 'campaign_id', [cid])
        _delete_in(con, D.t('qt_rounds'), 'campaign_id', [cid])
        _delete_in(con, D.t('qt_transfer_bundles'), 'campaign_id', [cid])
        _delete_in(con, D.t('qt_artifacts'), 'campaign_id', [cid])
        _delete_in(con, D.t('qt_campaign_reports'), 'campaign_id', [cid])
        _delete_in(con, D.t('qt_release_notes'), 'campaign_id', [cid])
        _delete_in(con, D.t('qt_release_note_drafts'), 'campaign_id', [cid])
        _delete_in(con, D.t('qt_feedbacks'), 'campaign_id', [cid])
        _delete_in(con, D.t('qt_campaigns'), 'id', [cid])
        con.commit()
    except Exception as exc:
        try:
            con.rollback()
        except Exception:
            pass
        flash('删除测试任务失败，数据未改动：%s' % exc, 'error')
        return redirect(url_for('dept_testing.task_detail', cid=cid))

    # 数据删掉后再清文件；文件清理失败不回滚业务数据，只留孤儿文件。
    try:
        shutil.rmtree(os.path.join(_artifact_root(), str(cid)), ignore_errors=True)
    except Exception:
        pass
    for rid in round_ids:
        try:
            shutil.rmtree(os.path.join(_upload_root(), str(rid)), ignore_errors=True)
            shutil.rmtree(os.path.join(_legacy_upload_root(), str(rid)), ignore_errors=True)
        except Exception:
            pass
    try:
        from plugin_system import log_operation
        log_operation('dept_testing', 'admin_delete',
                      '平台管理员删除测试任务 #%s（%s）' % (cid, camp.get('name') or ''),
                      operator=D.my_name())
    except Exception:
        pass
    flash('测试任务「%s」已删除，任务下的迭代、用例快照、执行记录、缺陷、报告和附件已一并清理。'
          % (camp.get('name') or ('#' + str(cid))), 'success')
    return redirect(url_for('dept_testing.tasks'))


@blueprint.route('/tasks/<int:cid>')
def task_detail(cid):
    camp = _task(cid)
    if not camp:
        flash('测试任务不存在', 'error')
        return redirect(url_for('dept_testing.tasks'))
    rid = _as_int(request.args.get('rid') or 0)
    r = _round(cid, rid)
    if rid and not r:
        flash('迭代不存在或不属于当前任务', 'error')
        return redirect(url_for('dept_testing.task_detail', cid=cid))
    tab = (request.args.get('tab') or 'transfer').strip()
    if tab not in ('transfer', 'scope', 'exec', 'report', 'defects'):
        tab = 'transfer'
    tr = _transfer(cid, (r or {}).get('id', 0))
    st = _status_of_transfer(tr)
    # 版本上下文按任务所属版本；选中回归迭代（如 2.0.1-REG）时不能拿它覆盖 2.0.0，
    # 否则任务页的发布评审卡会看错版本状态。
    version = (camp.get('target_version') or (r or {}).get('version_no') or '')
    # v17.9.54.0 独立测试：没有目标版本，跳过所有版本维度的读取，页面按独立测试渲染。
    independent = D.is_independent_task(camp)
    snap = {}
    vinfo = {}
    version_comp = {}
    if version:
        try:
            import version_chain
            version_chain.reconcile_version_status(version, camp.get('product_code') or '')
            snap = version_chain.version_snapshot(version, camp.get('product_code') or '')
        except Exception:
            snap = {}
        vinfo = _version_info(camp.get('product_code'), version)
        try:
            from plugins.version_plan.routes import _version_composition
            version_comp = _version_composition(version, camp.get('product_code') or '') if version else {}
        except Exception:
            version_comp = {}
    stats = D.round_stats(r['id']) if r else {'total': 0, 'executed': 0}
    task_stats = D.campaign_progress(cid)
    reqs, base_cases = test_assets.scope_rows(r['id']) if r else ([], [])
    # 测试范围页分段渲染（v17.9.37.0）：1600 条用例整页渲染约 350KB，首屏又慢又卡。
    # 范围口径与总数仍按全量算（reqs/base_cases 不动，KPI 和下拉候选都用全量），
    # 分段只决定「先渲染哪一段」；导出 Excel 仍走全量。
    scope_reqs, scope_req_total, scope_req_page, scope_req_pages = reqs, len(reqs), 1, 1
    scope_base, scope_base_total = base_cases, len(base_cases)
    if tab == 'scope':
        scope_req_total = len(reqs)
        scope_req_pages = max(1, (scope_req_total + SCOPE_REQ_PAGE - 1) // SCOPE_REQ_PAGE)
        scope_req_page = min(max(_as_int(request.args.get('spage') or 1), 1), scope_req_pages)
        lo = (scope_req_page - 1) * SCOPE_REQ_PAGE
        scope_reqs = [{'req': x['req'], 'cases': x['cases'][:SCOPE_CASES_PER_REQ],
                       'more': max(0, len(x['cases']) - SCOPE_CASES_PER_REQ)}
                      for x in reqs[lo:lo + SCOPE_REQ_PAGE]]
        scope_base_total = len(base_cases)
        scope_base = base_cases[:SCOPE_BASE_CAP]
    exec_map = _case_exec_map(r['id']) if r and tab == 'exec' else {}
    exec_atts = _exec_attachment_map(r['id']) if r and tab == 'exec' else {}
    # 执行页：筛选在库上算、总数用 COUNT(*)、每段 200 条渲染
    exec_filters = {k: (request.args.get(k) or '').strip() for k in EXEC_FILTERS}
    exec_total, exec_reqs, exec_base, exec_pages, exec_page = (0, [], [], 1, 1)
    exec_options = {'priorities': [], 'types': [], 'envs': []}
    exec_req_options = []
    exec_qs = ''
    if r and tab == 'exec':
        exec_total, exec_reqs, exec_base, exec_pages, exec_page = _exec_page(
            r['id'], exec_filters, request.args.get('page'))
        exec_options = _exec_filter_options(r['id'])
        exec_req_options = _exec_req_options(r['id'])
        exec_qs = urlencode([('tab', 'exec'), ('rid', r['id'])] +
                            [(k, v) for k, v in exec_filters.items() if v]) + '&'
    fix_defects = D.round_fix_defects(r['id']) if r else []
    fix_ids = [int(x['id']) for x in fix_defects]
    # v17.11.0.1：本轮缺陷口径唯一——本任务台账 + 本轮带入复验的外部缺陷。
    # 以前 KPI 只算台账号，带进来的缺陷在范围页/执行页看得到、KPI 却是 0，数字互相打架。
    linked_defects = D.independent_links(r['id']) if (independent and r) else []
    linked_ids = {int(x['defect_id']) for x in (linked_defects or [])}
    defects_all = _task_defects(cid, linked_ids) if linked_ids else _task_defects(cid)
    defect_total = len(defects_all)
    # v17.11.8.1 产品口径：缺陷台账与复验区都能按产品筛（独立缺陷/跨任务带入的缺陷产品可能不同）
    prod = (request.args.get('prod') or '').strip()
    prod_names = D.product_name_map()
    prod_opts = sorted({(d.get('prod_code') or '').strip() for d in defects_all})

    def _prod_match(d):
        if not prod:
            return True
        v = (d.get('prod_code') or '').strip()
        return v == '' if prod == '__blank__' else v == prod

    defects_view = [d for d in defects_all if _prod_match(d)]
    defect_view_total = len(defects_view)
    defect_open_total = len([d for d in defects_all if defect_open(d.get('status'))])
    for _d in defects_all:
        _d['linked_in'] = int(_d['id']) in linked_ids
    # v17.11.4.7：台账/首页缺陷卡片也按轮次读复验结论，避免和执行页各说一套
    _round_retest_all = D.round_retests(r['id']) if r else {}
    for _d in defects_all:
        _rr = _round_retest_all.get(int(_d['id'])) or {}
        if _rr.get('retest_result'):
            _d['retest_result'] = _rr['retest_result']
            _d['retest_note'] = _rr.get('retest_note') or ''
            _d['retest_at'] = _rr.get('retest_at') or ''
            _d['retest_by'] = _rr.get('retest_by') or ''
    # 缺陷台账每页 50 条；其他页签只取表头需要的计数和最近选择项，避免把百条缺陷全塞进转测页。
    try:
        defect_page = max(1, _as_int(request.args.get('dpage') or 1, 1))
    except Exception:
        defect_page = 1
    defect_pages = max(1, (defect_view_total + 49) // 50)
    defect_page = min(defect_page, defect_pages)
    if tab == 'defects':
        defects = defects_view[(defect_page - 1) * 50:defect_page * 50]
    else:
        defects = defects_all
    # v17.11.4.4：报告与报告页缺陷卡片统一口径——本轮登记 + 独立测试复验带入 + 执行挂接，
    # 含已关闭缺陷（关闭了也要在报告里留记录，不能变成 0 项）
    report_defects = []
    report_defect_stat = {}
    if r:
        for d in D.round_defects(r['id']):
            # v17.11.8.2：报告页的复验列改按轮次读（与执行页同一份 qt_task_defect_links），
            # 以前只读缺陷自身的复验列，执行页已经「已复验」、报告页还显示「未复验」。
            _rr = _round_retest_all.get(int(d['id'])) or {}
            if _rr.get('retest_result'):
                d['retest_result'] = _rr['retest_result']
                d['retest_note'] = _rr.get('retest_note') or ''
                d['retest_at'] = _rr.get('retest_at') or ''
                d['retest_by'] = _rr.get('retest_by') or ''
            report_defects.append(d)
            ds = (d.get('status') or '未填').strip() or '未填'
            report_defect_stat[ds] = report_defect_stat.get(ds, 0) + 1
    report_defect_open = len([d for d in report_defects if defect_open(d.get('status'))])
    # v17.9.54.3：执行页「缺陷复验」清单——本轮登记/被勾选带入的缺陷，一行一条
    # v17.11.4.7：关闭后不再消失，改成只读历史行留在本轮（证明这条缺陷在本轮被复验跟踪过），
    # 复验结论按轮次读（qt_task_defect_links 上那份优先，回退缺陷自身的复验列）
    retest_rows, retest_seen = [], set()
    if r:
        _links = D.independent_links(r['id']) if independent else []
        linked_ids = {int(x['defect_id']) for x in (_links or [])}
        _round_retest = _round_retest_all
        pool = _task_defects(cid, linked_ids) if linked_ids else defects_all
        for d in pool:
            did = int(d['id'])
            try:
                in_round = int(d.get('round_id') or 0) == int(r['id'])
            except (TypeError, ValueError):
                in_round = False
            if not (in_round or did in linked_ids):
                continue
            if did in retest_seen:
                continue
            retest_seen.add(did)
            d['linked_in'] = did in linked_ids
            _rr = _round_retest.get(did) or {}
            d['retest_result'] = (_rr.get('retest_result') or d.get('retest_result') or '未复验')
            d['retest_note'] = _rr.get('retest_note') or d.get('retest_note') or ''
            d['retest_at'] = _rr.get('retest_at') or d.get('retest_at') or ''
            d['retest_by'] = _rr.get('retest_by') or d.get('retest_by') or ''
            d['closed'] = not defect_open(d.get('status'))
            retest_rows.append(d)
        # 未关闭未复验 → 未关闭已复验 → 已关闭（历史留痕排最后）
        retest_rows.sort(key=lambda x: (1 if x['closed'] else 0,
                                        0 if x.get('retest_result') != '已复验' else 1,
                                        -int(x['id'])))
    retest_total = len(retest_rows)
    retest_view = [x for x in retest_rows if _prod_match(x)]
    retest_closed = len([x for x in retest_rows if x.get('closed')])
    retest_done = len([x for x in retest_rows if x.get('retest_result') == '已复验'])
    retest_pending = len([x for x in retest_rows
                          if not x.get('closed') and x.get('retest_result') != '已复验'])
    transfer_pick_defects = []
    if tab == 'transfer':
        for d in defects_all:
            # v17.11.4.0：与缺陷台账同一口径——待验证（已解决）也算未关闭，可以带入回归
            if defect_open(d.get('status')):
                transfer_pick_defects.append(d)
            elif int(d['id']) in set(fix_ids):
                transfer_pick_defects.append(d)
            if len(transfer_pick_defects) >= 500:
                break
        # 保证当前已选中但排在 500 条之外的缺陷仍能被取消勾选。
        existing = {int(d['id']) for d in transfer_pick_defects}
        for d in defects_all:
            if int(d['id']) in set(fix_ids) and int(d['id']) not in existing:
                transfer_pick_defects.append(d)
    regression_selected_ids = []
    if tr:
        for x in D.jloads(tr.get('regression_defect_nos'), []):
            m = re.match(r'^BUG-(\d+)$', str(x or '').strip(), re.I)
            if m:
                regression_selected_ids.append(int(m.group(1)))
    if not regression_selected_ids:
        regression_selected_ids = list(fix_ids)
    # 已选缺陷可能不在前 500 条里；单独带出，页面用“已选”标签保留，不因搜索丢失。
    selected_defect_rows = []
    selected_id_set = set(int(x) for x in regression_selected_ids)
    for d in defects_all:
        if int(d['id']) in selected_id_set:
            selected_defect_rows.append({'id': int(d['id']), 'display_no': d.get('display_no') or '',
                                         'description': d.get('description') or '',
                                         'status': d.get('status') or '',
                                         'found_version': d.get('found_version') or ''})
    # 新增设计：优先用结构化需求 ID；老数据回退到文本里的需求编号。
    transfer_reqs = D.q('SELECT * FROM %s WHERE campaign_id=? AND deleted_at IS NULL '
                        'ORDER BY COALESCE(NULLIF(module,""),"未分模块"), id'
                        % D.t('qt_requirements'), (cid,))
    new_req_ids = []
    if tr:
        new_req_ids = [int(x) for x in D.jloads(tr.get('new_feature_req_ids'), []) if str(x).isdigit()]
        if not new_req_ids:
            text = (tr.get('new_features') or '')
            for req in transfer_reqs:
                if req.get('code') and re.search(r'\b%s\b' % re.escape(req['code']), text):
                    new_req_ids.append(int(req['id']))
    try:
        transfer_scope = json.loads((tr or {}).get('scope_snapshot') or '{}')
    except Exception:
        transfer_scope = {}
    transfer_wf = _sync_transfer_wf(tr, camp) if tr and tab == 'transfer' else {
        'running': False, 'status': '', 'tasks': [], 'instance_id': '',
        'approvers': [], 'rejected': False, 'approved': False, 'error': False}
    default_approvers = _default_transfer_approvers(camp, tr)
    if not (transfer_wf.get('approvers') or []):
        transfer_wf['approvers'] = default_approvers
    my_wf_task = None
    if tab == 'transfer' and transfer_wf.get('running'):
        uid = str(session.get('user_id') or '')
        my_wf_task = next((t for t in transfer_wf.get('tasks') or []
                           if str(t.get('assignee_id') or '') == uid and t.get('status') == 'pending'), None)
    # v17.11.5.0：审批卡要能自己完成审批，必须带上本节点的附件/检查项要求
    my_wf_req = {'attachment': 0, 'checklist': [], 'require_comment': 0}
    if my_wf_task:
        try:
            my_wf_req['checklist'] = json.loads(my_wf_task.get('checklist_json') or '[]')
        except Exception:
            my_wf_req['checklist'] = []
        my_wf_req['attachment'] = int(my_wf_task.get('require_attachment') or 0)
        my_wf_req['require_comment'] = int(my_wf_task.get('require_comment') or 0)
    # 会签记录：每一轮都留痕，会签结束后仍然保留（页面/测试报告/导出同源）
    signoff_history = transfer_signoff_history(tr) if (tab == 'transfer' and tr) else []
    bundle, bundle_files, bundle_history, bundle_primary = _bundle_context(r['id'] if r and tab == 'transfer' else 0)
    accept_gate = _accept_gate(r, tr, bundle, bundle_files,
                               len(D.scope_requirement_ids(r['id'])) if r else 0,
                               (stats or {}).get('case_total') or 0)
    round_cards = [{'row': x, 'stats': D.round_stats(x['id']),
                    'fix_count': D.scalar('SELECT COUNT(*) FROM %s WHERE round_id=?'
                                          % D.t('qt_round_fix_defects'), (x['id'],)),
                    'confirm': _status_of_transfer(_transfer(cid, x['id']))} for x in _rounds(cid)]
    points = D.q('SELECT p.*, CASE WHEN r.demand_no IS NULL OR length(r.demand_no)=0 THEN r.code ELSE r.demand_no END AS req_code, r.title AS req_title FROM %s p '
                 'LEFT JOIN %s r ON r.id=p.requirement_id WHERE p.deleted_at IS NULL '
                 'AND (p.campaign_id=? OR p.campaign_id=0) ORDER BY p.requirement_id, p.id'
                 % (D.t('qt_points'), D.t('qt_requirements')), (cid,)) if tab == 'defects' else []
    case_options = []
    if tab == 'defects':
        for x in reqs:
            for cs in x['cases']:
                case_options.append({'id': cs['id'], 'label': '%s · %s' % (cs.get('code') or '', cs.get('title') or ''),
                                     'req_id': x['req']['id']})
        for cs in base_cases:
            case_options.append({'id': cs['id'], 'label': '%s · %s（公共）' % (cs.get('code') or '', cs.get('title') or ''),
                                 'req_id': 0})
    baseline_q = (request.args.get('baseline_q') or '').strip()
    baseline_type = (request.args.get('baseline_type') or '').strip()
    baseline_env = (request.args.get('baseline_env') or '').strip()
    baseline_page = max(1, _as_int(request.args.get('baseline_page') or 1))
    baseline_per = 20
    baseline_total = 0
    baseline_pages = 1
    baseline = []
    if tab == 'scope':
        baseline_total = D.library_case_stats(product_code=camp.get('product_code') or '',
                                              keyword=baseline_q, case_type=baseline_type,
                                              test_env=baseline_env, demand_filter='no')['total']
        baseline_pages = max(1, (baseline_total + baseline_per - 1) // baseline_per)
        baseline_page = min(baseline_page, baseline_pages)
        baseline = D.library_cases(product_code=camp.get('product_code') or '', keyword=baseline_q,
                                   case_type=baseline_type, test_env=baseline_env,
                                   demand_filter='no', limit=baseline_per,
                                   offset=(baseline_page - 1) * baseline_per)
    extra = []
    try:
        extra = json.loads(tr.get('sections_json') or '[]')
    except Exception:
        extra = []
    extra_text = '\n'.join('%s|%s|%s' % (x.get('section') or '', x.get('item') or '', x.get('note') or '')
                            for x in extra if isinstance(x, dict))
    changes = D.q('SELECT * FROM %s WHERE transfer_id=? ORDER BY id DESC LIMIT 12'
                  % D.t('qt_transfer_changes'), (int(tr.get('id') or 0),)) if tr else []
    can_dev = bool(_is_product_owner(camp.get('product_code')) and st == CONFIRM_DEV
                   and not transfer_wf.get('running') and not transfer_wf.get('error')
                   and not independent)
    can_accept = _is_test_owner(camp) and st == CONFIRM_TEST and not independent
    if independent:
        # 独立测试没有研发会签：负责人可在完成前直接维护测试单内容（范围、周期、重点）
        can_edit_transfer = bool(_is_test_owner(camp) and r and r['status'] not in ('已完成', '已归档'))
    else:
        can_edit_transfer = bool((_is_test_owner(camp) or _is_product_owner(camp.get('product_code'))
                                  or D.can_edit(camp)) and st == CONFIRM_DEV
                                 and not transfer_wf.get('running') and not transfer_wf.get('error'))
    can_exec = st in (CONFIRM_OK, '已完成') and _is_test_owner(camp) and r and r['status'] not in ('已完成', '已归档')
    can_prepare = bool(D.can_edit(camp) or _is_test_owner(camp) or _is_product_owner(camp.get('product_code')))
    can_scope = bool(_is_test_owner(camp) and r and r['status'] not in ('已完成', '已归档'))
    round_done = bool(r and r['status'] in ('已完成', '已归档'))
    # v17.11.4.4：每轮固定「测试报告 + 完成时原始报告」各一份，历史上重复生成的记录不再堆在页面里
    report_rows, _rep_seen = [], set()
    if r:
        for rp in D.q('SELECT * FROM %s WHERE round_id=? ORDER BY id DESC LIMIT 30' % D.t('qt_reports'), (r['id'],)):
            url = rp.get('url') or ''
            if url.startswith('local:'):
                key = 'raw' if '_raw.html' in url else 'local'
            else:
                key = 'ext:%s' % rp['id']
            if key in _rep_seen:
                continue
            _rep_seen.add(key)
            report_rows.append(rp)
            if len(report_rows) >= 8:
                break
    report_count = len(report_rows)
    has_report = bool(report_count)
    notrun_cases = D.round_notrun_cases(r['id']) if (r and tab == 'report') else []
    product_label = (camp.get('product_code') or (camp.get('name') or '').split(' ')[0] or '—')
    analysis = _round_analysis(r) if (r and tab == 'report') else None
    if r and int(r.get('pure_regression') or 0):
        status_label = ('回归已完成' if round_done else
                        ('回归执行中' if (r.get('status') or '') == '测试中' else '回归准备中'))
    else:
        status_label = '已完成' if round_done else st
    accepted = st in (CONFIRM_OK, '测试中', '测试完成', '已完成') or round_done
    return render_template('qt_lean_task.html', **_ctx(
        page='tasks', camp=camp, round=r, rounds=_rounds(cid), round_cards=round_cards, tab=tab,
        independent=independent, linked_defects=linked_defects,
        transfer=tr, confirm_status=st, status_label=status_label, accepted=accepted,
        version=version, vinfo=vinfo, version_comp=version_comp, snap=snap, stats=stats, task_stats=task_stats, report_count=report_count, report_rows=report_rows, reqs=reqs, base_cases=base_cases,
        open_defects=D.open_defect_count(cid) if not round_done else int((r or {}).get('open_defects_at_complete') or 0),
        exec_map=exec_map, exec_atts=exec_atts, exec_reqs=exec_reqs, exec_base=exec_base,
        exec_total=exec_total, exec_pages=exec_pages, exec_page=exec_page, exec_filters=exec_filters,
        exec_options=exec_options, exec_req_options=exec_req_options, exec_qs=exec_qs,
        exec_scope_total=len(D.effective_case_ids(r['id'])) if r else 0,
        retest_rows=retest_view, retest_view_total=len(retest_view), retest_done=retest_done, retest_total=retest_total,
        prod=prod, prod_opts=prod_opts, prod_names=prod_names, defect_view_total=defect_view_total,
        products=D.product_options(),
        retest_closed=retest_closed, retest_pending=retest_pending, defects=defects, defect_total=defect_total, defect_open_total=defect_open_total, defect_page=defect_page, defect_pages=defect_pages, defect_status=DEFECT_STATUS, defect_resolution=D.DEFECT_RESOLUTION, defect_close_reason=D.DEFECT_CLOSE_REASON,
        analysis=analysis,
        report_defects=report_defects, report_defect_stat=report_defect_stat,
        report_defect_open=report_defect_open,
        fix_defects=fix_defects, fix_ids=fix_ids, regression_selected_ids=regression_selected_ids, transfer_pick_defects=transfer_pick_defects,
        selected_defect_rows=selected_defect_rows,
        transfer_reqs=transfer_reqs, new_req_ids=new_req_ids,
        transfer_wf=transfer_wf, my_wf_task=my_wf_task, my_wf_req=my_wf_req,
        signoff_history=signoff_history,
        transfer_scope=transfer_scope, dev_users=_platform_users(),
        users=_defect_users(), user_names={u['username']: u['label'] for u in _defect_users()},
        default_dev_owner=transfer_wf.get('approvers') or [],
        scope_sources=D.scope_source_map(r['id']) if r else {},
        defect_severity=D.DEFECT_SEVERITY, defect_priority=D.DEFECT_PRIORITY, defect_type=D.DEFECT_TYPE,
        suites=[], baseline=baseline, baseline_q=baseline_q, baseline_total=baseline_total,
        baseline_page=baseline_page, baseline_pages=baseline_pages,
        baseline_type=baseline_type, baseline_env=baseline_env,
        case_types=D.case_type_options(), test_envs=D.test_env_options(),
        changes=changes, extra_text=extra_text, points=points, case_options=case_options,
        bundle=bundle, bundle_files=bundle_files, bundle_history=bundle_history, bundle_primary=bundle_primary,
        accept_gate=accept_gate,
        can_dev=can_dev, can_accept=can_accept, can_edit_transfer=can_edit_transfer, can_exec=can_exec,
        scope_reqs=scope_reqs, scope_req_total=scope_req_total,
        scope_req_page=scope_req_page, scope_req_pages=scope_req_pages,
        scope_base=scope_base, scope_base_total=scope_base_total,
        can_scope=can_scope, can_manage_round=can_prepare, has_report=has_report, notrun_cases=notrun_cases, product_label=product_label,
        is_test_owner=_is_test_owner(camp), is_product_owner=_is_product_owner(camp.get('product_code'))))


@blueprint.route('/tasks/<int:cid>/defect-picker')
def task_defect_picker(cid):
    """转测页缺陷勾选搜索：按缺陷号/描述/状态/发现版本返回，避免百条缺陷只能看最近一屏。"""
    camp = _task(cid)
    if not camp:
        return jsonify({'ok': False, 'error': '任务不存在'}), 404
    q = (request.args.get('q') or '').strip().lower()
    show_all = (request.args.get('all') or '') == '1'
    all_rows = _task_defects(cid)
    if q:
        matched = [d for d in all_rows if q in ' '.join([
            str(d.get('display_no') or ''), str(d.get('bug_no') or ''),
            str(d.get('description') or ''), str(d.get('status') or ''),
            str(d.get('found_version') or '')]).lower()]
    else:
        matched = [d for d in all_rows if defect_open(d.get('status'))]
    total = len(all_rows)
    open_total = len([d for d in all_rows if defect_open(d.get('status'))])
    limit = 500 if show_all else 50
    items = [{'id': int(d['id']), 'display_no': d.get('display_no') or '', 'description': d.get('description') or '',
              'status': d.get('status') or '', 'found_version': d.get('found_version') or ''}
             for d in matched[:limit]]
    return jsonify({'ok': True, 'total': total, 'open_total': open_total, 'matched': len(matched),
                    'shown': len(items), 'all': show_all,
                    'truncated': len(matched) > limit, 'items': items})


@blueprint.route('/tasks/<int:cid>/transfer/save', methods=['POST'])
def transfer_save(cid):
    camp = _task(cid)
    r = _round_for(cid)
    if not camp or not r:
        flash('任务或轮次不存在', 'error')
        return redirect(url_for('dept_testing.tasks'))
    tr = _transfer(cid, r['id'])
    if _status_of_transfer(tr) != CONFIRM_DEV:
        flash('转测单已提交，修改关键字段请先退回研发确认', 'error')
        return redirect(_task_back(cid, 'transfer'))
    # v17.11.5.0：闸门从「有 wf_instance_id 就拦」改为「该实例真的还有待办才拦」。
    # 老口径下会签走完后实例永远留着 id，一旦接测人退回修改，产品负责人连普通保存都做不了，
    # 还会被提示“正在等待确认人处理”（其实没有任何待办），重新发起会签也被永久挡住。
    if tr and tr.get('wf_instance_id') and _wf_pending_count(tr.get('wf_instance_id')):
        flash('研发会签正在进行中（%d 人未确认）；如需修改请先让发起人撤回会签' % _wf_pending_count(tr.get('wf_instance_id')), 'info')
        return redirect(_task_back(cid, 'transfer'))
    if not (_is_test_owner(camp) or _is_product_owner(camp.get('product_code')) or D.can_edit(camp)):
        flash('只有产品负责人、任务负责人或测试管理员可以填写转测单', 'error')
        return redirect(_task_back(cid, 'transfer'))
    f = request.form
    code = (f.get('software_version_code') or '').strip()
    if not code:
        flash('软件版本编号必填（公司规则人工填写，全公司唯一）', 'error')
        return redirect(_task_back(cid, 'transfer'))
    if not SWCODE_RE.match(code):
        flash('软件版本编号只能包含字母、数字和 - _ . / 空格，长度 1–64', 'error')
        return redirect(_task_back(cid, 'transfer'))
    owner = D.swcode_owner(code, int(tr.get('id') or 0))
    if owner:
        flash('软件版本编号「%s」已被转测单 %s 使用，全公司不能重复' % (code, owner.get('software_version') or owner.get('id')),
              'error')
        return redirect(_task_back(cid, 'transfer'))
    approvers = _approver_names(' '.join(f.getlist('dev_approvers')))
    start = bool(f.get('start_approval'))
    # 发起会签的全部前置条件必须在任何落库之前校验完；否则第一次点击会先写草稿，
    # 第二次再点就被 wf_instance_id 挡住，看起来像“第一次没反应”。
    if start:
        if not _is_product_owner(camp.get('product_code')):
            flash('只有产品负责人可以发起研发会签', 'error')
            return redirect(_task_back(cid, 'transfer'))
        if len(approvers) < 2:
            flash('发起会签前请至少选择 2 名研发确认人；本次未保存任何内容，请补选后再提交', 'error')
            return redirect(_task_back(cid, 'transfer'))
        labels = _wf_user_names()
        bad = [x for x in approvers if x not in labels]
        if bad:
            flash('以下确认人不是有效账号：%s；本次未保存，请重新选择' % '、'.join(bad), 'error')
            return redirect(_task_back(cid, 'transfer'))
    # 本迭代修复/回归缺陷：从台账多选，转成 BUG 编号存入转测单；范围推导直接复用。
    if f.get('regression_present'):
        defect_ids = []
        raw_ids = list(f.getlist('regression_defect_ids')) + \
            [x for x in (f.get('regression_keep_ids') or '').split(',') if x.strip()]
        for raw in raw_ids:
            try:
                did = int(raw)
            except (TypeError, ValueError):
                continue
            if did and did not in defect_ids:
                defect_ids.append(did)
    else:
        defect_ids = [int(x['id']) for x in D.round_fix_defects(r['id'])]
    defect_rows = D.q('SELECT * FROM %s WHERE campaign_id=? AND id IN (%s)'
                      % (D.t('qt_defects'), ','.join('?' * len(defect_ids))),
                      (cid,) + tuple(defect_ids)) if defect_ids else []
    bug_nos = [D.defect_no(d) for d in defect_rows]
    D.set_round_fix_defects(r['id'], defect_ids)
    new_ids, req_map = _selected_req_ids(f, cid)
    new_note = (f.get('new_features') or '').strip()
    regression_note = (f.get('regression_defects') or '').strip()
    new_text = '\n'.join('- %s %s' % (req_map[x].get('code') or '', req_map[x].get('title') or '')
                          for x in new_ids if x in req_map)
    if new_note:
        new_text = (new_text + '\n' if new_text else '') + '临时新增/说明：' + new_note
    regression_text = '\n'.join('- %s %s' % (D.defect_no(d), (d.get('description') or '')[:120])
                                 for d in defect_rows)
    if regression_note:
        regression_text = (regression_text + '\n' if regression_text else '') + '说明：' + regression_note

    approvers_store = (','.join(approvers) if (_is_product_owner(camp.get('product_code'))
                        and f.getlist('dev_approvers')) else ((tr or {}).get('dev_approvers') or ''))
    fields = {
        'confirm_status': CONFIRM_DEV,
        'software_version_code': code,
        'download_url': (f.get('download_url') or '').strip(),
        'product_manager': (f.get('product_manager') or '').strip() or _product_owner(camp.get('product_code')),
        'test_manager': (f.get('test_manager') or '').strip() or (camp.get('owner') or ''),
        'new_features': new_text,
        'new_feature_req_ids': json.dumps(new_ids),
        'new_feature_note': new_note,
        'regression_defects': regression_text,
        'regression_defect_nos': json.dumps(bug_nos, ensure_ascii=False),
        'regression_note': regression_note,
        'basic_features': (f.get('basic_features') or '').strip(),
        'focus_points': (f.get('focus_points') or '').strip(),
        'sections_json': json.dumps(_parse_sections(f.get('extra_items')), ensure_ascii=False),
        'dev_approvers': approvers_store,
        'updated_by': D.my_name(), 'updated_at': _now(),
    }
    if tr:
        old = tr
        sets = ', '.join('%s=?' % k for k in fields)
        D.run('UPDATE %s SET %s WHERE id=?' % (D.t('qt_transfers'), sets),
              tuple(fields[k] for k in fields) + (int(tr['id']),))
        for key in ('software_version_code', 'download_url', 'test_manager'):
            if (old.get(key) or '') != fields[key]:
                _write_change(tr, key, old.get(key), fields[key], '转测单修改')
    else:
        cols = ', '.join(fields.keys())
        marks = ','.join('?' * len(fields))
        D.run('INSERT INTO %s(round_id, %s) VALUES (?, %s)' % (D.t('qt_transfers'), cols, marks),
              (int(r['id']),) + tuple(fields[k] for k in fields))
        tr = D.transfer_of(r['id'])
    if start:
        try:
            _start_transfer_approval(camp, r, tr, approvers)
        except Exception as exc:
            flash('发起研发会签失败：%s' % exc, 'error')
            return redirect(_task_back(cid, 'transfer'))
        _sync_campaign_confirm(cid, CONFIRM_DEV, code)
        _sync_batch_confirm(cid, CONFIRM_DEV, code, r['id'])
        flash('转测单已提交研发会签；已通知 %d 名确认人，全部同意后自动进入待测试接收'
              % len(approvers), 'success')
    else:
        _sync_campaign_confirm(cid, CONFIRM_DEV, code)
        _sync_batch_confirm(cid, CONFIRM_DEV, code, r['id'])
        flash('转测单草稿已保存；确认无误后点「提交研发会签」', 'success')
    return redirect(url_for('dept_testing.task_detail', cid=cid, tab='transfer', rid=r['id']))


def _advance_after_dev_confirm(camp, r, tr, dev_data):
    """三个方向都确认后自动转测试接测；任何一方未确认都停在待研发确认。"""
    if not _dev_confirm_ready(dev_data):
        D.run('UPDATE %s SET dev_confirm_json=?, updated_at=? WHERE id=?'
              % D.t('qt_transfers'), (json.dumps(dev_data, ensure_ascii=False), _now(), int(tr['id'])))
        return False
    names = '；'.join('%s %s' % (label, dev_data[key].get('by') or '已确认')
                     for key, label in DEV_DIRECTIONS)
    D.run('UPDATE %s SET confirm_status=?, dev_confirm_json=?, dev_confirm_by=?, dev_confirm_at=?, '
          'scope_snapshot=?, updated_at=? WHERE id=?'
          % D.t('qt_transfers'), (CONFIRM_TEST, json.dumps(dev_data, ensure_ascii=False), names,
                                  _now(), _scope_snapshot(r['id']), _now(), int(tr['id'])))
    _write_change(tr, '确认状态', CONFIRM_DEV, CONFIRM_TEST, '研发三方向确认')
    _sync_campaign_confirm(camp['id'], CONFIRM_TEST)
    _sync_batch_confirm(camp['id'], CONFIRM_TEST, '', r['id'])
    return True


@blueprint.route('/tasks/<int:cid>/transfer/dev-confirm', methods=['POST'])
def transfer_dev_confirm(cid):
    """汇总入口（兼容旧页面）：只检查三个方向是否已经各自确认，不再由产品负责人一键代确认。"""
    camp = _task(cid)
    r = _round_for(cid)
    tr = _transfer(cid, (r or {}).get('id', 0))
    if not camp or not r or not tr:
        flash('转测单不存在', 'error')
        return redirect(_task_back(cid, 'transfer'))
    if not _is_product_owner(camp.get('product_code')):
        flash('只有产品负责人可以提交研发确认汇总', 'error')
        return redirect(_task_back(cid, 'transfer'))
    if _status_of_transfer(tr) != CONFIRM_DEV:
        flash('当前状态不是「待研发确认」', 'error')
        return redirect(_task_back(cid, 'transfer'))
    if tr.get('wf_instance_id'):
        flash('本单已接入研发会签，请到审批详情处理；不再使用旧三向确认', 'error')
        return redirect(_task_back(cid, 'transfer'))
    dev_data = _load_dev_confirm(tr.get('dev_confirm_json'))
    if not _dev_confirm_ready(dev_data):
        missing = [label for key, label in DEV_DIRECTIONS if not dev_data[key]['confirmed']]
        flash('还有方向没有由确认人确认：%s' % '、'.join(missing), 'error')
        return redirect(_task_back(cid, 'transfer'))
    if _advance_after_dev_confirm(camp, r, tr, dev_data):
        flash('三个方向都已确认，已转测试负责人接测', 'success')
    return redirect(_task_back(cid, 'transfer'))


@blueprint.route('/tasks/<int:cid>/transfer/dev-confirm-direction', methods=['POST'])
def transfer_dev_confirm_direction(cid):
    """同一页面内按方向确认：协议栈、物联网、平台侧各自留痕，最后由系统自动汇总。"""
    camp = _task(cid)
    r = _round_for(cid)
    tr = _transfer(cid, (r or {}).get('id', 0))
    if not camp or not r or not tr:
        flash('转测单不存在', 'error')
        return redirect(_task_back(cid, 'transfer'))
    if _status_of_transfer(tr) != CONFIRM_DEV:
        flash('当前状态不是「待研发确认」', 'error')
        return redirect(_task_back(cid, 'transfer'))
    if tr.get('wf_instance_id'):
        flash('本单已接入研发会签，请到审批详情处理；不再使用旧三向确认', 'error')
        return redirect(_task_back(cid, 'transfer'))
    key = (request.form.get('direction') or '').strip()
    labels = {k: str(v) for k, v in DEV_DIRECTIONS}
    label = labels.get(key, '')
    if key not in labels:
        flash('未知的研发方向', 'error')
        return redirect(_task_back(cid, 'transfer'))
    dev_data = _load_dev_confirm(tr.get('dev_confirm_json'))
    # v17.8.20：没有指定确认人时不能回退到产品负责人，否则一个人可以把三个方向全确认，
    # “三方向独立确认”形同虚设。必须先在转测单里给每个方向指定不同的确认人。
    owner = _dev_assignee(dev_data, key)
    if not owner:
        flash('「%s」还没有指定研发确认人；请产品负责人先保存转测单，给三个方向各指定一名不同的确认人'
              % label, 'error')
        return redirect(_task_back(cid, 'transfer'))
    if not (_same(D.my_name(), owner) or _same(D.me(), owner) or D.is_admin()):
        flash('「%s」由 %s 确认；当前账号不能代确认。请让确认人登录，或由产品负责人先改确认人。'
              % (label, owner), 'error')
        return redirect(_task_back(cid, 'transfer'))
    if dev_data[key]['confirmed']:
        flash('「%s」已经确认，无需重复提交' % label, 'error')
        return redirect(_task_back(cid, 'transfer'))
    text = (request.form.get('dev_' + key) or '').strip()
    rows = [x.strip(' -•') for x in text.splitlines() if x.strip(' -•')]
    if not rows:
        flash('「%s」至少要写 1 条修改边界' % label, 'error')
        return redirect(_task_back(cid, 'transfer'))
    if not request.form.get('dev_ok_' + key):
        flash('请勾选「我确认%s的修改方向与边界」' % label, 'error')
        return redirect(_task_back(cid, 'transfer'))
    dev_data[key] = {'rows': rows, 'confirmed': True, 'by': D.my_name(), 'at': _now()}
    advanced = _advance_after_dev_confirm(camp, r, tr, dev_data)
    if advanced:
        flash('「%s」已确认；三个方向全部确认，已自动转测试负责人接测' % label, 'success')
    else:
        waiting = [label for k, label in DEV_DIRECTIONS if not dev_data[k]['confirmed']]
        flash('「%s」已确认并留痕；等待 %s 确认' % (label, '、'.join(waiting)), 'success')
    return redirect(_task_back(cid, 'transfer'))


@blueprint.route('/tasks/<int:cid>/transfer/dev-reset', methods=['POST'])
def transfer_dev_reset(cid):
    """产品负责人撤回某个方向的确认（例如确认人换人），不影响另外两个方向。"""
    camp = _task(cid)
    r = _round_for(cid)
    tr = _transfer(cid, (r or {}).get('id', 0))
    if not camp or not r or not tr or _status_of_transfer(tr) != CONFIRM_DEV:
        flash('当前不能撤回研发确认', 'error')
        return redirect(_task_back(cid, 'transfer'))
    if tr.get('wf_instance_id'):
        flash('本单已接入研发会签，不能使用旧三向撤回', 'error')
        return redirect(_task_back(cid, 'transfer'))
    if not _is_product_owner(camp.get('product_code')):
        flash('只有产品负责人可以撤回研发方向确认', 'error')
        return redirect(_task_back(cid, 'transfer'))
    key = (request.form.get('direction') or '').strip()
    if key not in dict(DEV_DIRECTIONS):
        flash('未知的研发方向', 'error')
        return redirect(_task_back(cid, 'transfer'))
    dev_data = _load_dev_confirm(tr.get('dev_confirm_json'))
    dev_data[key]['confirmed'] = False
    dev_data[key]['by'] = ''
    dev_data[key]['at'] = ''
    D.run('UPDATE %s SET dev_confirm_json=?, updated_at=? WHERE id=?'
          % D.t('qt_transfers'), (json.dumps(dev_data, ensure_ascii=False), _now(), int(tr['id'])))
    flash('已撤回「%s」确认，可重新指定确认人后再次确认' % dict(DEV_DIRECTIONS)[key], 'success')
    return redirect(_task_back(cid, 'transfer'))


@blueprint.route('/tasks/<int:cid>/transfer/test-accept', methods=['POST'])
def transfer_test_accept(cid):
    camp = _task(cid)
    r = _round_for(cid)
    tr = _transfer(cid, (r or {}).get('id', 0))
    if not camp or not r or not tr:
        flash('转测单不存在', 'error')
        return redirect(_task_back(cid, 'transfer'))
    if not _is_test_owner(camp):
        flash('只有任务负责人（测试负责人）可以接测确认', 'error')
        return redirect(_task_back(cid, 'transfer'))
    if _status_of_transfer(tr) != CONFIRM_TEST:
        flash('当前状态不是「待测试接收」', 'error')
        return redirect(_task_back(cid, 'transfer'))
    # 接测不是点一下按钮：测试负责人要核对版本改动点、被测文件、周期、需求与用例范围，
    # 并至少带入 1 条用例；否则接测后执行页是空的，问题会拖到下一环节才暴露。
    if not request.form.get('accept_check'):
        flash('请先勾选「我已核对版本改动点、被测文件、测试周期与用例范围」', 'error')
        return redirect(_task_back(cid, 'transfer'))
    bundle, bundle_files, _history, _primary = _bundle_context(r['id'])
    gate = _accept_gate(r, tr, bundle, bundle_files,
                        len(D.scope_requirement_ids(r['id'])),
                        (D.round_stats(r['id']) or {}).get('case_total') or 0)
    if not gate['ok']:
        flash('接测前核对未通过：%s。请逐项补齐后再接测。' % '、'.join(gate['missing']), 'error')
        target = 'scope' if all(x['ok'] or x['key'] == 'cases' for x in gate['checks']) else 'transfer'
        return redirect(_task_back(cid, target))
    D.run('UPDATE %s SET confirm_status=?, test_accept_by=?, test_accept_at=?, updated_at=? WHERE id=?'
          % D.t('qt_transfers'), (CONFIRM_OK, D.my_name(), _now(), _now(), int(tr['id'])))
    D.run('UPDATE %s SET status="测试中", started_at=COALESCE(NULLIF(started_at,""),?), updated_at=? WHERE id=?'
          % D.t('qt_rounds'), (_now(), _now(), int(r['id'])))
    _write_change(tr, '确认状态', CONFIRM_TEST, CONFIRM_OK, '测试侧接测确认')
    _sync_campaign_confirm(cid, CONFIRM_OK)
    _sync_batch_confirm(cid, CONFIRM_OK, '', r['id'])
    _set_version_status(camp.get('product_code'), camp.get('target_version') or r.get('version_no'), '测试中')
    D.sync_round(r['id'])
    flash('已接测，任务可以开始执行', 'success')
    return redirect(url_for('dept_testing.task_detail', cid=cid, tab='exec', rid=r['id']))


@blueprint.route('/tasks/<int:cid>/transfer/reopen', methods=['POST'])
def transfer_reopen(cid):
    camp = _task(cid)
    r = _round_for(cid)
    tr = _transfer(cid, (r or {}).get('id', 0))
    if not camp or not r or not tr:
        flash('转测单不存在', 'error')
        return redirect(_task_back(cid, 'transfer'))
    if not (_is_test_owner(camp) or _is_product_owner(camp.get('product_code'))):
        flash('只有产品负责人或任务负责人可以发起变更', 'error')
        return redirect(_task_back(cid, 'transfer'))
    st = _status_of_transfer(tr)
    if st == CONFIRM_DEV:
        flash('研发侧还未提交确认，不需要退回', 'error')
        return redirect(_task_back(cid, 'transfer'))
    reason = (request.form.get('reason') or '').strip()
    if not reason:
        flash('请填写变更原因', 'error')
        return redirect(_task_back(cid, 'transfer'))
    # v17.11.5.0：会签还在跑的时候不许退回，先撤回，否则旧实例的待办会和退回后的新单打架。
    if tr.get('wf_instance_id') and _wf_pending_count(tr.get('wf_instance_id')):
        flash('研发会签还在进行中，请先撤回会签再退回修改', 'error')
        return redirect(_task_back(cid, 'transfer'))
    D.run('UPDATE %s SET confirm_status=?, change_version=COALESCE(change_version,0)+1, '
          'wf_instance_id="", dev_confirm_by="", dev_confirm_at="", updated_at=? WHERE id=?'
          % D.t('qt_transfers'), (CONFIRM_DEV, _now(), int(tr['id'])))
    # 旧会签实例保留在 wf_instances 里作为历史（引擎对已完成实例不能取消），
    # 从转测单上解绑，才能重新发起新一轮会签。
    if tr.get('wf_instance_id'):
        _write_change(tr, '研发会签', '已通过', '作废', '接测前退回修改：本轮会签作废（%s），需重新发起' % reason)
    _write_change(tr, '确认状态', _status_of_transfer(tr), CONFIRM_DEV, reason)
    _sync_campaign_confirm(cid, CONFIRM_DEV)
    _sync_batch_confirm(cid, CONFIRM_DEV, '', r['id'])
    flash('已退回研发侧修改，修改后需重新发起研发会签再交测试接测', 'warning')
    return redirect(url_for('dept_testing.task_detail', cid=cid, tab='transfer', rid=r['id']))


# ---------------- 执行 ----------------
def _sync_exec_bug_nos(exec_id):
    """一条用例可以挂多条缺陷；执行记录里汇总成“BUG-…、BUG-…”便于列表扫视。"""
    if not exec_id:
        return
    rows = D.q('SELECT bug_no FROM %s WHERE exec_id=? AND COALESCE(bug_no,"")!="" ORDER BY id'
               % D.t('qt_defects'), (int(exec_id),))
    text = '、'.join([(x.get('bug_no') or '').strip() for x in rows if (x.get('bug_no') or '').strip()])
    D.run('UPDATE %s SET bug_no=?, updated_at=? WHERE id=?' % D.t('qt_executions'), (text, _now(), int(exec_id)))


def _save_exec_one(camp, r, case_id, result, actual, remark, cid):
    """保存一条执行结果；执行页单条保存和批量保存共用。

    v17.9.54.2 起执行页只记结果：
    - 不再自动生成缺陷、不再自动关闭缺陷（缺陷统一在缺陷台账登记与闭环），
    - 不再写缺陷号，避免两个来源互相覆盖，
    - 实际结果统一落到 actual，remark 同步一份兼容历史读取。
    """
    case_id = _as_int(case_id or 0)
    if case_id not in D.effective_case_ids(r['id']):
        return None, '用例不在本任务测试范围内'
    case = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_cases'), (case_id,)) or {}
    result = (result or 'notrun').strip()
    if result not in D.RESULTS:
        # v17.11.4.2：以前非法结果会被静默改成“未执行”，接口还回 ok，
        # 手工构造请求/旧客户端传了脏值时，用户看到“已保存”但结果没落地。
        return None, '执行结果不合法：只能是未执行 / 通过 / 不通过 / 阻塞'
    text = (actual or remark or '').strip()
    old = D.one('SELECT * FROM %s WHERE round_id=? AND case_id=?' % D.t('qt_executions'),
                (r['id'], case_id))
    values = (result, text, D.my_name(), D.today(), text, _now())
    if old:
        D.run('UPDATE %s SET result=?, actual=?, executor=?, exec_date=?, remark=?, updated_at=? WHERE id=?'
              % D.t('qt_executions'), values + (old['id'],))
    else:
        D.run('INSERT INTO %s(round_id, case_id, result, actual, executor, exec_date, remark, updated_at) '
              'VALUES (?,?,?,?,?,?,?,?)' % D.t('qt_executions'), (r['id'], case_id) + values)
    D.recompute_round_status(r['id'])
    D.sync_round(r['id'])
    return case, ''


def _round_for_id(cid, rid):
    """按页面传入的 round_id 取轮次；老链接没带时退回当前轮次，避免批量保存写错迭代。"""
    try:
        rid = int(rid or 0)
    except Exception:
        rid = 0
    if rid:
        row = D.one('SELECT * FROM %s WHERE id=? AND campaign_id=?' % D.t('qt_rounds'), (rid, cid))
        if row:
            return row
    return _round_for(cid)


@blueprint.route('/tasks/<int:cid>/exec/save', methods=['POST'])
def task_exec_save(cid):
    camp = _task(cid)
    f = request.form
    r = _round_for_id(cid, f.get('round_id'))
    if not camp or not r:
        flash('任务或轮次不存在', 'error')
        return redirect(url_for('dept_testing.tasks'))
    if _status_of_transfer(_transfer(cid, r['id'])) not in (CONFIRM_OK, '已完成'):
        flash('转测单还没完成双确认，不能执行', 'error')
        return redirect(_task_back(cid, 'transfer'))
    if r['status'] in ('已完成', '已归档') and not D.is_admin():
        flash('轮次已完成，不能修改执行结果', 'error')
        return redirect(_task_back(cid, 'exec'))
    if not _is_test_owner(camp):
        flash('只有这个版本的测试负责人或测试管理员可以填写执行结果', 'error')
        return redirect(_task_back(cid, 'exec'))
    ajax = (request.headers.get('X-Requested-With') or '') == 'bos-exec'
    case, msg = _save_exec_one(camp, r, f.get('case_id'), f.get('result'), f.get('actual'),
                               f.get('remark'), cid)
    if msg:
        if ajax:
            return jsonify(ok=False, message=msg), 400
        flash(msg, 'error')
        return redirect(_task_back(cid, 'exec'))
    result = (f.get('result') or 'notrun').strip()
    label = D.RESULT_LABEL.get(result, result)
    if ajax:
        # v17.9.54.2：行内保存只回本行结果，不整页重载，其他行已填内容不再被刷掉
        # v17.11.4.0：顺带回本轮统计，顶部 KPI / 步骤条 / 完成按钮就地刷新
        st = D.round_stats(r['id'])
        payload = {'ok': True, 'case_id': int(_as_int(f.get('case_id') or 0)), 'result': result,
                   'label': label, 'code': case.get('code') or '',
                   'stats': {'executed': st.get('executed', 0), 'case_total': st.get('case_total', 0),
                             'pass': st.get('pass', 0), 'fail': st.get('fail', 0),
                             'blocked': st.get('blocked', 0), 'progress': st.get('progress', 0),
                             'rate': st.get('rate', 0), 'notrun': st.get('notrun', 0),
                             'reqs': st.get('reqs', 0), 'points': st.get('points', 0)}}
        return jsonify(payload)
    flash('已保存：%s / %s' % (case.get('code') or f.get('case_id'), label), 'success')
    back = url_for('dept_testing.task_detail', cid=cid, tab='exec', rid=r['id'])
    keep_args = [(k, request.form.get(k) or request.args.get(k) or '')
                 for k in ('q', 'result', 'req', 'priority', 'case_type', 'test_env', 'page')]
    keep = [(k, v) for k, v in keep_args if v]
    if keep:
        back += ('&' if '?' in back else '?') + urlencode(keep)
    return redirect(back)


@blueprint.route('/tasks/<int:cid>/retest/save', methods=['POST'])
def task_retest_save(cid):
    """v17.9.54.3：执行页只记「已复验/未复验 + 说明」，不改缺陷状态，关闭仍在缺陷详情做。"""
    camp = _task(cid)
    f = request.form
    r = _round_for_id(cid, f.get('round_id'))
    ajax = (request.headers.get('X-Requested-With') or '') == 'bos-retest'
    if not camp or not r:
        if ajax:
            return jsonify(ok=False, message='任务或轮次不存在'), 404
        flash('任务或轮次不存在', 'error')
        return redirect(url_for('dept_testing.tasks'))
    if not _is_test_owner(camp):
        msg = '只有这个版本的测试负责人或测试管理员可以填写复验结果'
        if ajax:
            return jsonify(ok=False, message=msg), 403
        flash(msg, 'error')
        return redirect(_task_back(cid, 'exec'))
    if r['status'] in ('已完成', '已归档') and not D.is_admin():
        msg = '轮次已完成，不能再改复验结果'
        if ajax:
            return jsonify(ok=False, message=msg), 400
        flash(msg, 'error')
        return redirect(_task_back(cid, 'exec'))
    did = _as_int(f.get('defect_id') or 0)
    # 兼容两种来源：本轮自己登记的缺陷（campaign_id 是本任务），
    # 以及建独立测试时勾选进来的外部缺陷（只建了本轮关联，原归属不动）
    defect = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_defects'), (int(did),))
    linked = D.one('SELECT 1 AS ok FROM %s WHERE round_id=? AND defect_id=?'
                   % D.t('qt_task_defect_links'), (int(r['id']), int(did)))
    if not defect or (int(defect.get('campaign_id') or 0) != int(cid) and not linked):
        msg = '缺陷不在本任务内'
        if ajax:
            return jsonify(ok=False, message=msg), 404
        flash(msg, 'error')
        return redirect(_task_back(cid, 'exec'))
    if not defect_open(defect.get('status')):
        msg = '缺陷已关闭，不需要复验'
        if ajax:
            return jsonify(ok=False, message=msg), 400
        flash(msg, 'error')
        return redirect(_task_back(cid, 'exec'))
    val = '已复验' if (f.get('retest') or '').strip() == '已复验' else '未复验'
    # v17.11.4.7：结论按轮次落库（本轮登记的缺陷写缺陷自身，外部带入的写轮次关联行）
    D.save_round_retest(cid, r['id'], did, defect.get('round_id') or 0, val,
                        (f.get('note') or '').strip()[:500], D.my_name())
    if ajax:
        return jsonify(ok=True, defect_id=int(did), result=val, label=val)
    flash('已记录复验：%s / %s' % (defect.get('bug_no') or did, val), 'success')
    return redirect(_task_back(cid, 'exec'))


@blueprint.route('/tasks/<int:cid>/exec/batch', methods=['POST'])
def task_exec_batch(cid):
    """本轮全部结果一次保存；逐条复用单条保存逻辑，失败项不阻断其他项。"""
    camp = _task(cid)
    payload = request.get_json(silent=True) or {}
    r = _round_for_id(cid, payload.get('round_id') if isinstance(payload, dict) else 0)
    if not camp or not r:
        return jsonify(ok=False, message='任务或轮次不存在'), 404
    if _status_of_transfer(_transfer(cid, r['id'])) not in (CONFIRM_OK, '已完成'):
        return jsonify(ok=False, message='转测单还没完成双确认，不能执行'), 400
    if r['status'] in ('已完成', '已归档') and not D.is_admin():
        return jsonify(ok=False, message='轮次已完成，不能修改执行结果'), 400
    if not _is_test_owner(camp):
        return jsonify(ok=False, message='只有这个版本的测试负责人或测试管理员可以填写执行结果'), 403
    items = payload.get('results') if isinstance(payload, dict) else None
    if not isinstance(items, list) or not items:
        return jsonify(ok=False, message='没有可保存的用例结果'), 400
    saved, errors = 0, []
    for it in items:
        if not isinstance(it, dict):
            continue
        case, msg = _save_exec_one(camp, r, it.get('case_id'), it.get('result'), it.get('actual'),
                                   it.get('remark'), cid)
        if msg:
            errors.append('%s：%s' % (it.get('case_id') or '用例', msg))
        else:
            saved += 1
    return jsonify(ok=True, saved=saved, total=len(items), errors=errors)


@blueprint.route('/tasks/<int:cid>/scope/cases', methods=['POST'])
def scope_add_cases(cid):
    camp = _task(cid)
    r = _round_for(cid)
    if not camp or not r or not _is_test_owner(camp):
        flash('测试范围由这个版本的测试负责人维护；产品负责人只准备转测材料', 'error')
        return redirect(_task_back(cid, 'exec'))
    if r['status'] in ('已完成', '已归档'):
        flash('轮次已结束，不能再调整测试范围', 'error')
        return redirect(_task_back(cid, 'exec'))
    n = 0
    for raw in request.form.getlist('case_ids'):
        try:
            cid2 = int(raw)
        except (TypeError, ValueError):
            continue
        row = D.case_by_id(cid2)
        if row and int(row.get('campaign_id') or 0) == 0 and (row.get('status') or 'active') == 'active':
            req_id = int(row.get('requirement_id') or 0)
            if req_id:
                D.run('INSERT OR IGNORE INTO %s(round_id, requirement_id, updated_at) VALUES (?,?,?)'
                      % D.t('qt_iter_reqs'), (r['id'], req_id, _now()))
            D.run('INSERT OR IGNORE INTO %s(round_id, case_id, created_at) VALUES (?,?,?)'
                  % D.t('qt_iter_cases'), (r['id'], cid2, _now()))
            n += 1
    flash('已从用例库增补 %d 条用例' % n, 'success')
    return redirect(url_for('dept_testing.task_detail', cid=cid, tab='exec', rid=r['id']))


@blueprint.route('/tasks/<int:cid>/scope/custom', methods=['POST'])
def scope_add_custom(cid):
    camp = _task(cid)
    r = _round_for(cid)
    if not camp or not r or not _is_test_owner(camp):
        flash('测试范围由这个版本的测试负责人维护；产品负责人只准备转测材料', 'error')
        return redirect(_task_back(cid, 'exec'))
    if r['status'] in ('已完成', '已归档'):
        flash('轮次已结束，不能再新增用例', 'error')
        return redirect(_task_back(cid, 'exec'))
    req_id = _as_int(request.form.get('requirement_id') or 0)
    if not req_id:
        flash('请选择这条用例对应的需求', 'error')
        return redirect(_task_back(cid, 'exec'))
    cid2, msg = test_assets.save_supplement(cid, req_id, request.form, D.my_name(), round_id=r['id'])
    if msg:
        flash(msg, 'error')
    else:
        flash('已增补定制用例并回写需求工单测试方案（标记：测试补充）', 'success')
    return redirect(url_for('dept_testing.task_detail', cid=cid, tab='exec', rid=r['id']))


# ---------------- 缺陷 ----------------
def _can_edit_defect(row):
    """缺陷编辑权限：任务内跟任务负责人；独立缺陷归登记人，管理员可代管。"""
    cid = int(row.get('campaign_id') or 0)
    if cid:
        camp = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_campaigns'), (cid,))
        if not camp:
            return False
        if D.can_edit(camp):
            return True
        return bool(_same(D.my_name(), (row.get('assignee') or '').strip())
                    or _same(D.me(), (row.get('assignee') or '').strip()))
    if D.role() not in ('admin', 'user'):
        return False
    return bool(D.is_admin() or (row.get('created_by') or '') == D.my_name())


def _demand_con():
    """需求工单库连接：仅用于缺陷与需求的轻量互链，不在这里改需求流程。"""
    try:
        from plugin_system import get_plugin_db
        return get_plugin_db('demand_order')
    except Exception:
        return None


def _demand_order(ref):
    """按需求 id 或需求编号读取需求，供缺陷页只读展示。"""
    ref = (str(ref or '')).strip()
    if not ref:
        return None
    con = _demand_con()
    if con is None:
        return None
    try:
        if ref.isdigit():
            row = con.execute('SELECT id, no, title, status, version_no, version_product, source, customer_name, source_ref '
                              'FROM demand_order_orders WHERE id=?',
                              (int(ref),)).fetchone()
        else:
            row = con.execute('SELECT id, no, title, status, version_no, version_product, source, customer_name, source_ref '
                              'FROM demand_order_orders WHERE no=?',
                              (ref,)).fetchone()
        return dict(row) if row else None
    except Exception:
        return None


def _demand_index():
    """一次读出需求索引：按 id、按编号、按来源缺陷编号。

    缺陷列表既要看 source_ref 的显式关联，也要看测试任务里 requirement_id
    已经带出的需求归属，避免同一人看到“关联需求”后又被提示“转需求”。
    """
    by_id, by_no, by_bug = {}, {}, {}
    con = _demand_con()
    if con is None:
        return by_id, by_no, by_bug
    try:
        rows = con.execute('SELECT id, no, title, status, source_ref FROM demand_order_orders').fetchall()
    except Exception:
        return by_id, by_no, by_bug
    for row in rows:
        item = {'id': row['id'], 'no': row['no'], 'title': row['title'], 'status': row['status']}
        by_id[row['id']] = item
        if row['no']:
            by_no[row['no']] = item
        for token in (row['source_ref'] or '').replace('，', ',').split(','):
            token = token.strip()
            if token.startswith('BUG-'):
                by_bug.setdefault(token, []).append(item)
    return by_id, by_no, by_bug



def _demand_lookup(demand_ids=None, demand_nos=None, bug_nos=None):
    """只按当前页缺陷需要的 id/编号/缺陷号取需求，避免每页都扫需求全表。"""
    by_id, by_no, by_bug = {}, {}, {}
    demand_ids = [int(x) for x in (demand_ids or []) if int(x)]
    demand_nos = [str(x).strip() for x in (demand_nos or []) if str(x).strip()]
    bug_nos = [str(x).strip() for x in (bug_nos or []) if str(x).strip().startswith('BUG-')]
    if not (demand_ids or demand_nos or bug_nos):
        return by_id, by_no, by_bug
    con = _demand_con()
    if con is None:
        return by_id, by_no, by_bug
    try:
        conds, args = [], []
        if demand_ids:
            conds.append('id IN (%s)' % ','.join('?' * len(demand_ids)))
            args.extend(demand_ids)
        if demand_nos:
            conds.append('no IN (%s)' % ','.join('?' * len(demand_nos)))
            args.extend(demand_nos)
        for bug_no in bug_nos:
            _bc, _ba = listkit.like_any(bug_no, ['source_ref'])
            conds.append(_bc)
            args.extend(_ba)
        rows = con.execute(
            'SELECT id, no, title, status, source_ref FROM demand_order_orders WHERE '
            + ' OR '.join(conds), tuple(args)).fetchall()
    except Exception:
        return by_id, by_no, by_bug
    finally:
        try:
            con.close()
        except Exception:
            pass
    for row in rows:
        item = {'id': row['id'], 'no': row['no'], 'title': row['title'], 'status': row['status']}
        by_id[row['id']] = item
        if row['no']:
            by_no[row['no']] = item
        refs = [x.strip() for x in (row['source_ref'] or '').replace('，', ',').split(',') if x.strip()]
        for token in refs:
            if token in bug_nos:
                by_bug.setdefault(token, []).append(item)
    return by_id, by_no, by_bug

def _linked_demands_map():
    """兼容旧调用：只返回按缺陷编号建立的显式互链。"""
    return _demand_index()[2]


def _assignee_options():
    """缺陷负责人候选：平台用户优先，取不到就退回任务/成员里出现过的名字。"""
    names = []
    try:
        from plugin_system import get_plugin_db
        con = get_plugin_db(None)
        names = [r['username'] for r in con.execute('SELECT username FROM users ORDER BY username')]
        con.close()
    except Exception:
        names = []
    if not names:
        names = [r['name'] for r in D.q('SELECT DISTINCT assignee name FROM %s WHERE COALESCE(assignee,"")<>""' % D.t('qt_defects'))]
    return [n for n in names if n]


def _qt_guest_names():
    """部门测试里被设为“访客”的账号：他们看得见但干不了活。

    v17.10.0.0：缺陷原来可以把活派给访客，接手人点进详情只有一句“你不在这一单的流转里”，
    活就停在一个人手上不动。候选列表统一不给派访客。
    """
    try:
        rows = D.q('SELECT username, qt_role FROM %s' % D.t('qt_members'))
    except Exception:
        return set()
    return {r['username'] for r in rows
            if (r.get('username') or '').strip()
            and D.normalize_qt_role(r.get('qt_role')) == 'guest'}


def _defect_users(keep=None):
    """缺陷处理人候选：姓名（账号），选人而不是手打账号，避免填错静默保存。

    keep：当前这条缺陷原来的处理人，即便是访客也保留在列表里，
    否则下拉框会把“已在处理的人”吞掉，看着像没有负责人。
    """
    keep = [(x or '').strip() for x in (keep or []) if (x or '').strip()]
    guests = _qt_guest_names()
    out, seen = [], set()
    for u in _platform_users():
        name = (u.get('username') or '').strip()
        if not name or name in seen:
            continue
        if name in guests and name not in keep:
            continue
        seen.add(name)
        label = (u.get('display_name') or '').strip() or name
        dept = (u.get('department') or '').strip()
        out.append({'username': name, 'label': label,
                    'text': '%s（%s）' % (label, name) if label != name else name,
                    'dept': dept})
    if out:
        return out
    # 用户表取不到时，退回缺陷里出现过的账号，至少不让人无法指派
    names = sorted({(r.get('a') or '').strip() for r in D.q(
        'SELECT DISTINCT assignee a FROM %s WHERE COALESCE(assignee,"")<>""' % D.t('qt_defects'))})
    return [{'username': n, 'label': n, 'text': n, 'dept': ''} for n in names if n]


@blueprint.route('/defects')
def defects():
    # 列表筛选也用界面口径（待验证），落库前换成内部状态码
    status = D.status_value((request.args.get('status') or '').strip())
    keyword = (request.args.get('q') or '').strip()
    campaign = (request.args.get('campaign') or '').strip()
    product = (request.args.get('product') or '').strip()
    ref = (request.args.get('ref') or '').strip()
    ref_order = _demand_order(ref)
    page = max(1, request.args.get('page', type=int) or 1)
    size = 50

    # v17.11.4.5：任务归属统一按「缺陷自带的测试任务，没有就按它所在轮次的任务」算。
    # 历史上有独立测试期间登记的缺陷只落了轮次、campaign_id 是 0，全挤进“独立缺陷”看不出是哪个独立测试。
    _eff = 'COALESCE(NULLIF(COALESCE(d.campaign_id,0),0), COALESCE(rd.campaign_id,0), 0)'
    # v17.11.8.0：缺陷的产品归属。优先用缺陷自己选的（独立登记时会存），
    # 没选就按「所属任务 → 所属用例 → 轮次里的任务」反推；都没有才算「未关联」。
    _prod = ('COALESCE(NULLIF(d.product_code,""), NULLIF(c.product_code,""), '
             'NULLIF(rc.product_code,""), NULLIF(cs.product_code,""), "")')
    sql = ('SELECT d.*, ' + _prod + ' AS prod_code, ' + _eff + ' AS eff_campaign_id, '
           'COALESCE(c.name, rc.name) AS campaign_name, '
           'COALESCE(c.target_version, rc.target_version) AS target_version, '
           'COALESCE(c.task_kind, rc.task_kind) AS campaign_kind, rd.name AS round_name, '
           'rd.version_no AS round_version, CASE WHEN r.demand_no IS NULL OR length(r.demand_no)=0 THEN r.code ELSE r.demand_no END AS req_code, r.title AS req_title, '
           'r.demand_id AS demand_id, r.demand_no AS demand_no, '
           'cs.code AS case_code, cs.title AS case_title, e.result AS exec_result '
           'FROM %s d LEFT JOIN %s c ON c.id=d.campaign_id '
           'LEFT JOIN %s rd ON rd.id=d.round_id '
           'LEFT JOIN %s rc ON rc.id=rd.campaign_id '
           'LEFT JOIN %s r ON r.id=d.requirement_id '
           'LEFT JOIN %s cs ON cs.id=d.case_id '
           'LEFT JOIN %s e ON e.id=d.exec_id WHERE 1=1'
           % (D.t('qt_defects'), D.t('qt_campaigns'), D.t('qt_rounds'), D.t('qt_campaigns'),
              D.t('qt_requirements'), D.t('qt_cases'), D.t('qt_executions')))
    # 计数也要带上产品反推要用到的三张表，否则按产品筛选时 SQL 里引用的别名不存在。
    count_sql = ('SELECT COUNT(*) cnt FROM %s d '
                 'LEFT JOIN %s c ON c.id=d.campaign_id '
                 'LEFT JOIN %s rd ON rd.id=d.round_id '
                 'LEFT JOIN %s rc ON rc.id=rd.campaign_id '
                 'LEFT JOIN %s r ON r.id=d.requirement_id '
                 'LEFT JOIN %s cs ON cs.id=d.case_id WHERE 1=1'
                 % (D.t('qt_defects'), D.t('qt_campaigns'), D.t('qt_rounds'),
                    D.t('qt_campaigns'), D.t('qt_requirements'), D.t('qt_cases')))
    args = []
    if campaign:
        # v17.11.4.6：按任务筛选不只认“缺陷上挂的任务”，还要算上「缺陷复验」把缺陷带进某个任务的那条关系
        # （qt_task_defect_links 本来就是任务↔缺陷的映射，不需要人再去缺陷上改关联字段）。
        _cid = _as_int(campaign)
        if _cid:
            _matched = ('(%s=? OR d.id IN (SELECT defect_id FROM %s WHERE campaign_id=?))'
                        % (_eff, D.t('qt_task_defect_links')))
        else:
            # 「独立缺陷」= 既没有任务、也没有轮次，并且没有被任何任务通过复验带走
            _matched = ('(%s=0 AND d.id NOT IN (SELECT defect_id FROM %s))'
                        % (_eff, D.t('qt_task_defect_links')))
        sql += ' AND ' + _matched
        count_sql += ' AND ' + _matched
        # COALESCE 表达式没有列亲和力，传字符串 '61' 不会自动转成整数比较，这里显式转。
        args += [_cid, _cid] if _cid else []
    if product:
        if product == '__blank__':
            sql += ' AND ' + _prod + '=""'
            count_sql += ' AND ' + _prod + '=""'
        else:
            sql += ' AND ' + _prod + '=?'
            count_sql += ' AND ' + _prod + '=?'
            args.append(product)
    if status:
        sql += ' AND d.status=?'
        count_sql += ' AND d.status=?'
        args.append(status)
    if keyword:
        # v17.9.37.0：关键词里带 % 或 _ 时不再当通配符（原来搜一个 % 等于返回全部缺陷）
        _kc, _ka = listkit.like_any(keyword, ['d.description', 'd.bug_no', 'r.code',
                                             'r.demand_no', 'cs.code'])
        cond = ' AND ' + _kc
        sql += cond
        count_sql += cond
        args += _ka

    total = D.q(count_sql, tuple(args))[0]['cnt'] if args else D.q(count_sql)[0]['cnt']
    pages = max(1, (total + size - 1) // size)
    page = min(page, pages)
    rows = D.q(sql + ' ORDER BY CASE d.status WHEN "已关闭" THEN 2 WHEN "已解决" THEN 2 ELSE 0 END, '
               'd.id DESC LIMIT ? OFFSET ?', tuple(args + [size, (page - 1) * size]))

    # 任务筛选和状态快捷更新都跟这条缺陷的实际关系人走，避免普通用户跨任务改别人缺陷。
    for r in rows:
        r['display_no'] = r.get('bug_no') or D.defect_no(r)
    bug_nos = [r['display_no'] for r in rows if (r.get('display_no') or '').startswith('BUG-')]
    demand_ids = [int(r.get('demand_id') or 0) for r in rows if int(r.get('demand_id') or 0)]
    demand_nos = [(r.get('demand_no') or '').strip() for r in rows if (r.get('demand_no') or '').strip()]
    demand_by_id, demand_by_no, demand_map = _demand_lookup(demand_ids, demand_nos, bug_nos)
    for r in rows:
        r['st_label'] = D.status_label(r.get('status') or '')
        r['linked_demands'] = demand_map.get(r['display_no'], [])
        # 测试任务里的 requirement_id 可能已经带了 demand_id；这也是一种需求归属，
        # 不能再显示“转需求”，否则同一个人会为同一个需求重复立项。
        test_demand = None
        demand_id = int(r.get('demand_id') or 0)
        demand_no = (r.get('demand_no') or '').strip()
        if demand_id:
            test_demand = demand_by_id.get(demand_id)
        if not test_demand and demand_no:
            test_demand = demand_by_no.get(demand_no)
        if test_demand and any(dm['id'] == test_demand['id'] for dm in r['linked_demands']):
            test_demand = None
        r['test_demand'] = test_demand
        r['has_demand'] = bool(r['linked_demands'] or test_demand)
        r['can_edit'] = _defect_can_edit_info(r)
        # v17.9.54.6：行内状态只能选“这人能推进到的状态”，没权就不渲染下拉，
        # 原来是全量状态每行都渲染，谁点都提交后报错。
        _acts = {a: _defect_can_action(r, a) for a in
                 ('start', 'resolve', 'close', 'conclusion', 'hang', 'restore', 'reopen', 'back')}
        r['row_actions'] = [x for x in _defect_next_actions(r)
                            if _acts.get(x['action']) and x['status'] != (r.get('status') or '')]
        # 列表行内只放“不用填东西”的推进（开始修复/恢复处理），要写结论、原因的走详情页，
        # 否则选一下必报“要填原因”，等于把一个必错的操作摆在列表上。
        r['row_quick'] = [x for x in r['row_actions'] if not x['needs']]
        r['can_pick'] = bool(r['row_quick'])
    # 任务下拉：版本转测只列有缺陷的（避免塞进从未接测的版本）；独立测试按编号每个都列出来，
    # 即使暂时还没有自己的缺陷，也能选中后去看该任务轮次里带进来的缺陷。
    _all = D.q('SELECT id, name, product_code, target_version, COALESCE(task_kind,"") AS task_kind '
               'FROM %s WHERE COALESCE(status,"")<>"archived" ORDER BY id DESC' % D.t('qt_campaigns'))
    _cnt = {}
    # 条数口径与筛选一致：任务归属 + 复验带入，同一条缺陷在同一任务里只算一次。
    for _x in D.q('SELECT cid, COUNT(DISTINCT did) AS n FROM ('
                  'SELECT ' + _eff + ' AS cid, d.id AS did FROM %s d '
                  'LEFT JOIN %s rd ON rd.id=d.round_id UNION ALL '
                  'SELECT campaign_id AS cid, defect_id AS did FROM %s WHERE COALESCE(campaign_id,0)>0'
                  ') GROUP BY cid'
                  % (D.t('qt_defects'), D.t('qt_rounds'), D.t('qt_task_defect_links'))):
        _cnt[int(_x['cid'] or 0)] = int(_x['n'] or 0)
    # 按任务筛选时，经「缺陷复验」带进来、本身属于别的任务的缺陷要标出来，避免看着像任务归属错了。
    if campaign and _as_int(campaign):
        _want = _as_int(campaign)
        _cname = next((c.get('name') or '' for c in _all if int(c['id']) == _want), '')
        for r in rows:
            if int(r.get('eff_campaign_id') or 0) != _want:
                r['via_task'] = _cname
    # v17.11.4.7：真正“什么都没有”的缺陷单独叫「孤立缺陷」，下拉里直接给出条数，方便一眼看有多少要收拾。
    _orphan = D.scalar('SELECT COUNT(*) FROM %s d LEFT JOIN %s rd ON rd.id=d.round_id '
                       'WHERE COALESCE(d.campaign_id,0)=0 AND COALESCE(rd.campaign_id,0)=0 '
                       'AND d.id NOT IN (SELECT defect_id FROM %s)'
                       % (D.t('qt_defects'), D.t('qt_rounds'), D.t('qt_task_defect_links'))) or 0
    campaigns, indep_campaigns = [], []
    for _c in _all:
        _c['defect_count'] = _cnt.get(int(_c['id']), 0)
        if (_c.get('task_kind') or '') == '独立测试':
            indep_campaigns.append(_c)
        elif _c['defect_count']:
            campaigns.append(_c)
    highlight = (request.args.get('highlight') or request.args.get('hl') or '').strip()
    users = _defect_users()
    return render_template('qt_lean_defects.html', **_ctx(
        page='defects', rows=rows, status=status, keyword=keyword, campaign=campaign,
        product=product, products=D.product_options(), product_names=D.product_name_map(),
        campaigns=campaigns, indep_campaigns=indep_campaigns, orphan_count=_orphan,
        defect_status=D.DEFECT_STATUS_UI,
        status_label=D.status_label(status), defect_resolution=D.DEFECT_RESOLUTION,
        defect_close_reason=D.DEFECT_CLOSE_REASON, highlight=highlight,
        assignees=_assignee_options(), users=users,
        user_names={u['username']: u['label'] for u in users},
        ref=ref, ref_order=ref_order, page_no=page, pages=pages, total=total, size=size))


@blueprint.route('/defects/<int:bid>/detail')
def defect_detail(bid):
    """按需返回单条缺陷详情，避免全局台账 50 行把 100 多份隐藏详情一次塞进页面。"""
    row = D.one('SELECT d.*, c.name AS campaign_name, c.target_version, rd.name AS round_name, '
                'COALESCE(NULLIF(d.product_code,""), NULLIF(c.product_code,""), NULLIF(cs.product_code,""), "") AS prod_code, '
                'rd.version_no AS round_version, CASE WHEN r.demand_no IS NULL OR length(r.demand_no)=0 '
                'THEN r.code ELSE r.demand_no END AS req_code, r.title AS req_title, '
                'cs.code AS case_code, cs.title AS case_title '
                'FROM %s d LEFT JOIN %s c ON c.id=d.campaign_id '
                'LEFT JOIN %s rd ON rd.id=d.round_id '
                'LEFT JOIN %s r ON r.id=d.requirement_id '
                'LEFT JOIN %s cs ON cs.id=d.case_id WHERE d.id=?'
                % (D.t('qt_defects'), D.t('qt_campaigns'), D.t('qt_rounds'),
                   D.t('qt_requirements'), D.t('qt_cases')), (bid,))
    if not row:
        return jsonify({'ok': False, 'msg': '缺陷不存在'}), 404
    zurl = row.get('zentao_url') or ((row.get('bug_no') or '') if (row.get('bug_no') or '').startswith('http') else '')
    can_edit = _defect_can_edit_info(row)
    row['display_no'] = row.get('bug_no') or D.defect_no(row)
    # 最近一次重开原因（存在用例库留痕链里，不改缺陷表结构）
    try:
        last = D.one("SELECT reason FROM %s WHERE item_type='defect' AND item_id=? "
                     "AND action='reopen' ORDER BY id DESC LIMIT 1" % D.t('qt_library_audit'), (bid,))
        row['last_reopen_reason'] = (last or {}).get('reason') or ''
    except Exception:
        row['last_reopen_reason'] = ''
    # 停留天数：按进入当前状态的时间算（v17.9.54.6：评论不再把它刷成 0 天）
    row['stay_days'] = _days_since(_defect_state_since(row)) or 0
    row['hung_days'] = _defect_hung_days(row)
    row['hung_since'] = _defect_hung_since(row) if row['hung_days'] else ''
    acts = {a: _defect_can_action(row, a) for a in
            ('confirm', 'assign', 'start', 'resolve', 'close', 'conclusion', 'reopen', 'back',
             'hang', 'extend_hang', 'restore', 'comment')}
    acts = _frozen_acts(acts, row)
    row['round_frozen'] = _defect_round_frozen(row)
    # v17.9.54.6：交出去的原处理人只剩“写补充说明”，页面要能区分出来
    row['handed_off'] = bool(_defect_handed_off(row)) and not (
        _defect_relations(row) & {'assignee', 'verifier', 'reporter', 'owner', 'admin'})
    users = _defect_users(keep=[row.get('assignee')])
    names = {u['username']: u['label'] for u in users}
    # v17.11.4.3：「已关闭」不从状态下拉里给，关闭统一走右上角「关闭缺陷」（带结论与留痕）。
    next_actions = [x for x in _defect_next_actions(row)
                    if acts.get(x['action']) and x['status'] != (row.get('status') or '')
                    and x['action'] != 'close']
    if acts.get('extend_hang') and (row.get('status') or '') == '挂起':
        next_actions.append({'status': '挂起', 'action': 'extend_hang', 'label': '继续挂起',
                             'label_ui': '挂起', 'needs': ['note'], 'extend': True})
    owner_name = names.get(row.get('assignee') or '', row.get('assignee') or '')
    return jsonify({'ok': True, 'html': render_template('_qt_defect_detail.html', d=row, zurl=zurl,
                                                         can_edit=can_edit, acts=acts,
                                                         next_actions=next_actions, users=users,
                                                         user_names=names, owner_name=owner_name,
                                                         defect_status=DEFECT_STATUS,
                                                         defect_resolution=D.DEFECT_RESOLUTION,
                                                         defect_close_reason=D.DEFECT_CLOSE_REASON,
                                                         defect_versions=D.defect_version_options())})


def _defect_timeline_items(bid, limit=0):
    """流转记录的展示结构：动作名、时间、备注、附件，交接单独标出来。"""
    label = {'confirm': '确认并指派', 'start': '开始修复', 'resolve': '提交解决',
             'close': '关闭缺陷', 'reopen': '重新打开', 'hang': '挂起', 'assign': '转派',
             'status': '改状态', 'comment': '进展', 'conclusion': '按结论关闭',
             'back': '退回待修复', 'restore': '恢复处理',
             'transfer_auto_close': '转需求自动关闭'}
    sql = 'SELECT * FROM %s WHERE defect_id=? ORDER BY id ASC' % D.t('qt_defect_events')
    rows = D.q(sql, (bid,))
    items = []
    for r in rows:
        try:
            att = json.loads(r.get('attachments') or '[]') or []
        except Exception:
            att = []
        kind = r.get('kind') or 'system'
        items.append({
            'id': r.get('id'),
            'action': ('补充说明（已转出）' if kind == 'handoff_note'
                       else label.get(r.get('action') or '', r.get('action') or '')),
            'raw': r.get('action') or '',
            'kind': kind,
            'who': r.get('actor_name') or r.get('actor') or '系统',
            'at': (r.get('created_at') or '')[:16],
            'note': r.get('note') or '',
            'from': D.status_label(r.get('from_status') or ''),
            'to': D.status_label(r.get('to_status') or ''),
            'to_user': _name_of(r.get('new_value') or '') if kind == 'handoff' else '',
            'files': [{'name': a.get('name') or '', 'stored': a.get('stored') or '',
                       'size': a.get('size') or 0} for a in att if a.get('stored')],
        })
    return items[-limit:] if limit else items


@blueprint.route('/defects/<int:bid>')
def defect_page(bid):
    """缺陷详情页（v17.9.41.0）：上半段背景、下半段处理区，处理区才是干活的地方。"""
    row = D.one('SELECT d.*, c.name AS campaign_name, c.target_version, '
                'COALESCE(NULLIF(d.product_code,""), NULLIF(c.product_code,""), '
                'NULLIF(cs.product_code,""), "") AS prod_code, '
                'rd.name AS round_name, rd.version_no AS round_version, '
                'CASE WHEN r.demand_no IS NULL OR length(r.demand_no)=0 THEN r.code ELSE r.demand_no END AS req_code, '
                'r.title AS req_title, r.demand_id AS demand_id, r.demand_no AS demand_no, '
                'cs.code AS case_code, cs.title AS case_title '
                'FROM %s d LEFT JOIN %s c ON c.id=d.campaign_id '
                'LEFT JOIN %s rd ON rd.id=d.round_id '
                'LEFT JOIN %s r ON r.id=d.requirement_id '
                'LEFT JOIN %s cs ON cs.id=d.case_id WHERE d.id=?'
                % (D.t('qt_defects'), D.t('qt_campaigns'), D.t('qt_rounds'),
                   D.t('qt_requirements'), D.t('qt_cases')), (bid,))
    if not row:
        abort(404)
    row['display_no'] = row.get('bug_no') or D.defect_no(row)
    row['st_label'] = D.status_label(row.get('status') or '')
    users = _defect_users(keep=[row.get('assignee')])
    names = {u['username']: u['label'] for u in users}
    row['assignee_name'] = names.get((row.get('assignee') or '').strip(),
                                     row.get('assignee') or '')
    ver = (row.get('verifier') or '').strip()
    row['verifier_name'] = names.get(ver) or (row.get('verifier_name') or '').strip() or ver
    # 下一步提示：让接手的人一眼知道该干什么，不用猜
    st = (row.get('status') or '').strip()
    if st == '已关闭':
        hint = '需要继续跟进时，用右上「更多 · 重新打开」'
    elif st == '挂起':
        hint = '挂起中：决定继续延期，还是直接关闭'
    elif st == '已解决':
        hint = ('你是验证人：按原复现步骤复测，通过就关闭' if _defect_is_verifier(row)
                else '等验证人复测后关闭')
    elif st == '修复中':
        hint = ('修好后点状态改「待验证」，写清结论与解决版本' if _defect_is_assignee(row)
                else '当前处理人：%s' % (row['assignee_name'] or '未指派'))
    else:
        hint = ('点状态改「修复中」开始修' if _defect_is_assignee(row)
                else '等 %s 接手' % (row['assignee_name'] or '处理人'))
    row['next_hint'] = hint
    # 停留天数按进入当前状态的时间算；挂起另外算“已挂起多少天”（v17.9.54.6）
    row['stay_days'] = _days_since(_defect_state_since(row)) or 0
    row['hung_days'] = _defect_hung_days(row)
    row['hung_since'] = _defect_hung_since(row) if row['hung_days'] else ''
    row['hung_due'] = bool(row['hung_days'] and row['hung_days'] >= 30)
    acts = {a: _defect_can_action(row, a) for a in
            ('assign', 'start', 'resolve', 'close', 'conclusion', 'reopen', 'back',
             'hang', 'extend_hang', 'restore', 'comment')}
    acts = _frozen_acts(acts, row)
    row['round_frozen'] = _defect_round_frozen(row)
    row['handed_off'] = bool(_defect_handed_off(row)) and not (
        _defect_relations(row) & {'assignee', 'verifier', 'reporter', 'owner', 'admin'})
    # v17.10.0.0：我是处理人、但在部门测试里是“访客”权限——按钮不出现要说清原因，
    # 不能只丢一句“你不在这一单的流转里”，否则本人会以为系统坏了。
    row['guest_owner'] = bool(_defect_is_assignee(row)) and D.role() == 'guest'
    if row['round_frozen']:
        # 冻结后不能再推进修复状态，提示直接说能干什么，别让人去找一个点不动的按钮
        row['next_hint'] = '本轮已完成，测试结论冻结；这条只做收尾：关闭、挂起或转成需求'
    # v17.11.4.3：详情页状态下拉不再给「已关闭」，关闭统一走右上角「关闭缺陷」按钮
    next_actions = [x for x in _defect_next_actions(row)
                    if acts.get(x['action']) and x['status'] != (row.get('status') or '')
                    and x['action'] != 'close']
    for x in next_actions:
        x['label_ui'] = D.status_label(x['status'])
    try:
        dcon = _demand_con()
        linked = []
        if dcon is not None:
            _bc, _ba = listkit.like_any(row['display_no'], ['source_ref'])
            # source_ref 必须一起查：翻转记录要按它判断“这条需求确实是这个缺陷转出来的”
            for dm in dcon.execute('SELECT id, no, title, status, source_ref FROM demand_order_orders WHERE '
                                   + _bc, _ba).fetchall():
                refs = [x.strip() for x in (dm['source_ref'] or '').replace('，', ',').split(',')
                        if x.strip()]
                if row['display_no'] in refs:
                    linked.append(dict(dm))
            dcon.close()
    except Exception:
        linked = []
    timeline = _defect_timeline_items(bid)
    return render_template('qt_lean_defect_page.html', **_ctx(
        page='defects', d=row, acts=acts, next_actions=next_actions, users=users,
        user_names=names, owner_name=row['assignee_name'], timeline=timeline,
        timeline_recent=timeline[-3:], timeline_total=len(timeline),
        linked_demands=linked, defect_status_ui=D.DEFECT_STATUS_UI,
        defect_resolution=[x for x in D.DEFECT_RESOLUTION if x != '转需求'],
        defect_close_reason=D.DEFECT_CLOSE_REASON,
        defect_versions=D.defect_version_options(),
        can_change=bool(acts.get('start') or acts.get('resolve') or acts.get('close')),
        can_edit=_defect_can_edit_info(row),
        is_assignee=_defect_is_assignee(row), is_verifier=_defect_is_verifier(row)))


@blueprint.route('/defects/<int:bid>/progress', methods=['POST'])
def defect_progress(bid):
    """处理区底部「保存」：把这一段原样记进流转记录，不改状态。"""
    row = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_defects'), (bid,))
    if not row:
        abort(404)
    ok, msg = _apply_defect_action(row, 'comment', request.form)
    flash(msg, 'success' if ok else 'error')
    return redirect(url_for('dept_testing.defect_page', bid=bid) + '#flow')


@blueprint.route('/defects/<int:bid>/transfer', methods=['POST'])
def defect_transfer(bid):
    """处理区底部「转派」：内容就是交接说明，必填。"""
    row = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_defects'), (bid,))
    if not row:
        abort(404)
    ok, msg = _apply_defect_action(row, 'assign', request.form)
    flash(msg, 'success' if ok else 'error')
    return redirect(url_for('dept_testing.defect_page', bid=bid) + '#flow')


@blueprint.route('/defects/<int:bid>/files/<path:name>')
def defect_file(bid, name):
    """下载某一步附的图或文件。

    v17.10.0.4：原来不带 as_attachment，图片/PDF 会被浏览器直接页内打开，
    用户看不到下载进度、也不知道文件存到了哪里；与 WBS 产出物口径统一为「点了就下载」。
    """
    from flask import send_from_directory
    return send_from_directory(_defect_attach_root(bid), name, as_attachment=True)


@blueprint.route('/defects/<int:bid>/assign', methods=['POST'])
def defect_assign(bid):
    """快速指派：保留独立地址给旧链接和快捷表单，校验与留痕统一走动作内核。"""
    row = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_defects'), (bid,))
    if not row:
        abort(404)
    ok, msg = _apply_defect_action(row, 'assign', request.form)
    flash(msg, 'success' if ok else 'error')
    return redirect(request.referrer or url_for('dept_testing.defects'))


def _defect_product(product_code, cid=0):
    """缺陷的产品：优先用表单里选的，没选就取所属任务的产品；都没有就留空（显示未关联）。"""
    code = (product_code or '').strip()
    if code:
        return code
    try:
        cid = int(cid or 0)
    except (TypeError, ValueError):
        cid = 0
    if not cid:
        return ''
    try:
        row = D.one('SELECT product_code FROM %s WHERE id=?' % D.t('qt_campaigns'), (cid,)) or {}
        return (row.get('product_code') or '').strip()
    except Exception:
        return ''


@blueprint.route('/defects/new', methods=['GET', 'POST'])
def defect_new():
    """独立缺陷登记：不强制挂在某次转测任务下。

    转测过程中发现的缺陷仍从任务详情登记；这里用于线上、现场、巡检、
    客诉等非转测场景，后续同样进入缺陷池跟踪。
    """
    if not D.can_register_defect():
        flash('访客账号只能查看，不能登记缺陷', 'error')
        return redirect(url_for('dept_testing.defects'))
    ref = (request.values.get('ref') or '').strip()
    ref_order = _demand_order(ref)
    campaigns = D.q('SELECT id, name, product_code, target_version, status, created_at FROM %s '
                    'WHERE COALESCE(status, "") <> "archived" ORDER BY id DESC'
                    % D.t('qt_campaigns'))
    campaigns = [c for c in campaigns if D.can_edit(c)]
    form = {
        'campaign_id': '0', 'title': '', 'description': '', 'severity': '一般', 'priority': 'P2',
        'defect_type': '功能', 'environment': '', 'assignee': D.my_name(),
        'found_version': '', 'status': '待修复', 'bug_no': '', 'zentao_url': '',
        'reproduce_steps': '', 'expected_result': '', 'actual_result': '',
        'product_code': (ref_order.get('product_code') or '').strip() if ref_order else '',
    }
    if ref_order:
        # 从需求进来时带出已知版本，少让现场同学重复填一遍。
        form['found_version'] = (ref_order.get('version_no') or '').strip()
        if (ref_order.get('source') or '').strip() == '客户需求':
            form['environment'] = '客户现场'
    if request.method == 'POST':
        f = request.form
        picked_assignee = (f.get('assignee') or '').strip()
        # 只覆盖真正提交上来的字段：表单没带的项保留默认值，避免处理人被清空成空串。
        form.update({k: (f.get(k) or '').strip() for k in form.keys() if k in f})
        if not (form.get('assignee') or '').strip():
            form['assignee'] = D.my_name()
        desc = form['description']
        if not desc:
            flash('缺陷描述必填', 'error')
        else:
            cid = _as_int(form['campaign_id'] or 0)
            camp = _task(cid) if cid else None
            if cid and (not camp or not D.can_edit(camp)):
                flash('所选测试任务不存在，或你不是该任务负责人', 'error')
                return redirect(url_for('dept_testing.defect_new', **({'ref': ref} if ref else {})))
            status = form['status'] if form['status'] in DEFECT_STATUS else '待修复'
            # 登记即进待修复：谁登记谁默认接手，其他人可随时转派，没有“待定位”这一站
            if status == '待定位':
                status = '待修复'
            severity = form['severity'] if form['severity'] in D.DEFECT_SEVERITY else '一般'
            priority = form['priority'] if form['priority'] in D.DEFECT_PRIORITY else 'P2'
            defect_type = form['defect_type'] if form['defect_type'] in D.DEFECT_TYPE else '功能'
            title = (form.get('title') or '').strip() or desc.split('\n')[0].strip()[:120]
            did = D.run(
                'INSERT INTO %s(campaign_id, round_id, requirement_id, case_id, point_id, bug_no, title, description, '
                'zentao_url, status, exec_id, severity, priority, defect_type, assignee, assigned_at, environment, found_version, '
                'reproduce_steps, expected_result, actual_result, resolution, created_by, created_at, updated_at, confirmed_at, confirmed_by, product_code) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)' % D.t('qt_defects'),
                (cid, 0, 0, 0, 0, form['bug_no'], title, desc, form['zentao_url'], status, 0,
                 severity, priority, defect_type, form['assignee'], _now(), form['environment'],
                 form['found_version'], form['reproduce_steps'], form['expected_result'],
                 form['actual_result'], '', D.my_name(), _now(), _now(),
                 _now() if picked_assignee else '', D.me() if picked_assignee else '',
                 _defect_product(form.get('product_code'), cid)))
            bug_no = form['bug_no']
            if did:
                try:
                    from paste_images import bind_form as _paste_bind
                    _paste_bind(request.form, 'defect', did, ['description', 'reproduce_steps'])
                except Exception:
                    pass
            if did and not bug_no:
                bug_no = 'BUG-%s-%03d' % (datetime.now().strftime('%Y-%m%d'), did)
                D.run('UPDATE %s SET bug_no=? WHERE id=?' % D.t('qt_defects'), (bug_no, did))
            linked = False
            if did and ref_order and bug_no:
                # 只回写需求侧已有的 source_ref 字段，不新增字段、不改缺陷表结构。
                con = _demand_con()
                if con is not None:
                    try:
                        drow = con.execute('SELECT source_ref FROM demand_order_orders WHERE id=?',
                                           (int(ref_order['id']),)).fetchone()
                        if drow:
                            refs = [x.strip() for x in (drow['source_ref'] or '').replace('，', ',').split(',')
                                    if x.strip()]
                            if bug_no not in refs:
                                refs.append(bug_no)
                            con.execute('UPDATE demand_order_orders SET source_ref=?, updated_at=? WHERE id=?',
                                        (','.join(refs), _now(), int(ref_order['id'])))
                            con.execute('INSERT INTO demand_order_timeline(order_id, action, detail, operator, created_at) '
                                        'VALUES (?,?,?,?,?)',
                                        (int(ref_order['id']), '关联缺陷', '%s %s' % (bug_no, desc[:80]),
                                         D.my_name(), _now()))
                            con.commit()
                            linked = True
                    except Exception:
                        try:
                            con.rollback()
                        except Exception:
                            pass
            if linked:
                flash('缺陷已登记，并已关联到需求 %s' % (ref_order.get('no') or ref_order['id']), 'success')
            else:
                flash('缺陷已登记，可在缺陷管理中继续跟踪', 'success')
            args = {'highlight': did}
            if cid:
                args['campaign'] = cid
            if ref_order:
                args['ref'] = ref_order['id']
            return redirect(url_for('dept_testing.defects', **args))
    return render_template('qt_lean_defect_new.html', **_ctx(
        page='defects', campaigns=campaigns, form=form, defect_status=DEFECT_STATUS, defect_resolution=D.DEFECT_RESOLUTION, defect_close_reason=D.DEFECT_CLOSE_REASON,
        defect_severity=D.DEFECT_SEVERITY, defect_priority=D.DEFECT_PRIORITY,
        defect_types=D.DEFECT_TYPE, ref=ref, ref_order=ref_order,
        products=D.product_options(),
        users=_defect_users()))


@blueprint.route('/tasks/<int:cid>/defects/<int:bid>/delete', methods=['POST'])
def task_defect_delete(cid, bid):
    camp = _task(cid)
    d = D.one('SELECT * FROM %s WHERE id=? AND campaign_id=?' % D.t('qt_defects'), (bid, cid))
    ajax = (request.headers.get('X-Requested-With') or '') == _DEFECT_AJAX_HEADER

    def fail(msg):
        if ajax:
            return jsonify(ok=False, message=msg)
        flash(msg, 'error')
        return redirect(_task_back(cid, 'defects'))

    if not camp or not d:
        return fail('缺陷不存在或不属于当前任务')
    if not D.can_edit(camp):
        return fail('只有任务负责人或测试管理员可以删除缺陷')
    rid = _as_int(d.get('round_id') or 0)
    if rid and _terminal_round(rid):
        return fail('这条缺陷属于已完成的测试轮次，缺陷记录和测试报告已经冻结，不能删除。'
                    '如果发布后要修正，请在任务页新建回归轮，把问题作为新缺陷登记；原轮次保留证据。')
    D.run('DELETE FROM %s WHERE id=?' % D.t('qt_defects'), (bid,))
    if d.get('exec_id'):
        _sync_exec_bug_nos(int(d['exec_id']))
    if rid:
        D.sync_round(rid)
    if ajax:
        return jsonify(ok=True, id=int(bid))
    flash('缺陷 %s 已删除' % (d.get('bug_no') or D.defect_no(d)), 'success')
    return redirect(url_for('dept_testing.task_detail', cid=cid, tab='defects', rid=rid or None))


@blueprint.route('/defects/<int:bid>/edit', methods=['GET', 'POST'])
def defect_standalone_edit(bid):
    """独立缺陷编辑：不挂在测试任务下，避免登记后只能看不能改。"""
    default_return = url_for('dept_testing.defects', highlight=bid)
    return_url = _defect_return_url(default_return, bid)
    d = D.one('SELECT * FROM %s WHERE id=? AND campaign_id=0' % D.t('qt_defects'), (bid,))
    if not d:
        flash('独立缺陷不存在', 'error')
        return redirect(url_for('dept_testing.defects'))
    if not _can_edit_defect(d):
        flash('只有登记人、测试管理员可以编辑这条独立缺陷', 'error')
        return redirect(return_url)
    if request.method == 'POST':
        f = request.form
        desc = (f.get('description') or d.get('description') or '').strip()
        if not desc:
            flash('缺陷描述必填', 'error')
            return redirect(url_for('dept_testing.defect_standalone_edit', bid=bid,
                                    return_to=f.get('return_to') or ''))
        # v17.9.40.1：状态不在编辑页改，统一走状态下拉与动作按钮，保证必填与留痕。
        severity = (f.get('severity') or '').strip()
        if severity not in D.DEFECT_SEVERITY:
            severity = d.get('severity') or '一般'
        priority = (f.get('priority') or '').strip()
        if priority not in D.DEFECT_PRIORITY:
            priority = d.get('priority') or 'P2'
        defect_type = (f.get('defect_type') or '').strip()
        if defect_type not in D.DEFECT_TYPE:
            defect_type = d.get('defect_type') or '功能'
        title = (f.get('title') or '').strip() or desc.split('\n')[0].strip()[:120]
        old_assignee = (d.get('assignee') or '').strip()
        new_assignee = (f.get('assignee') or '').strip() or old_assignee
        fields = {
            'title': title,
            'description': desc, 'bug_no': (f.get('bug_no') or '').strip(),
            'zentao_url': (f.get('zentao_url') or '').strip(),
            'severity': severity, 'priority': priority, 'defect_type': defect_type,
            'assignee': new_assignee,
            'environment': (f.get('environment') or '').strip(),
            'found_version': (f.get('found_version') or '').strip(),
            # v17.11.8.0：独立缺陷可以补/改产品归属，否则永远显示「未关联」
            'product_code': _defect_product(f.get('product_code'), d.get('campaign_id') or 0),
            'reproduce_steps': (f.get('reproduce_steps') or '').strip(),
            'expected_result': (f.get('expected_result') or '').strip(),
            'actual_result': (f.get('actual_result') or '').strip(),
            'resolution': (f.get('resolution') or '').strip(),
        }
        if new_assignee != old_assignee:
            fields['assigned_at'] = _now()
            _log_defect_event(bid, 'assign', d.get('status'), d.get('status'),
                              '编辑页改处理人：%s%s' % (new_assignee,
                                                        ('（原 %s）' % old_assignee) if old_assignee else ''))
        sets = ', '.join('%s=?' % k for k in fields)
        D.run('UPDATE %s SET %s, updated_at=? WHERE id=?' % (D.t('qt_defects'), sets),
              tuple(fields[k] for k in fields) + (_now(), bid))
        try:
            from paste_images import bind_form as _paste_bind
            _paste_bind(request.form, 'defect', bid, ['description', 'reproduce_steps'])
        except Exception:
            pass
        flash('独立缺陷已保存', 'success')
        return redirect(return_url)
    return render_template('qt_lean_defect_standalone_edit.html', **_ctx(
        page='defects', defect=d, products=D.product_options(),
        defect_status=DEFECT_STATUS, defect_resolution=D.DEFECT_RESOLUTION, defect_close_reason=D.DEFECT_CLOSE_REASON,
        defect_severity=D.DEFECT_SEVERITY, defect_priority=D.DEFECT_PRIORITY,
        defect_type=D.DEFECT_TYPE, return_url=return_url,
        return_to=request.values.get('return_to') or '',
        linked_demands=_linked_demands_map().get(d.get('bug_no') or D.defect_no(d), []),
        test_demand=None, users=_defect_users(), can_change_assignee=True,
        can_edit=False))


def _log_defect_event(bid, action, from_status, to_status, note='', kind='system',
                      field='', old_value='', new_value='', attachments=None):
    """缺陷流转时间线：谁、何时、从哪到哪、附注、附件、是系统动作还是人工备注。

    事件写失败不影响主流程：缺陷本身已经改完，留痕缺一条可以后补，不能因此回滚。
    """
    role = '管理员' if D.is_platform_admin() else ('访客' if D.role() == 'guest' else '成员')
    att = json.dumps(attachments, ensure_ascii=False) if attachments else ''
    try:
        D.run('INSERT INTO %s (defect_id, action, from_status, to_status, note, actor, actor_name,'
              ' created_at, kind, actor_role, field, old_value, new_value, attachments)'
              ' VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)' % D.t('qt_defect_events'),
              (bid, action, from_status or '', to_status or '', note or '', D.me(), D.my_name(),
               D.now(), kind or 'system', role, field or '', old_value or '', new_value or '', att))
    except Exception:
        pass


def _defect_is_assignee(row):
    a = (row.get('assignee') or '').strip()
    return bool(a) and (_same(D.my_name(), a) or _same(D.me(), a))


def _defect_is_verifier(row):
    """是不是这条缺陷的验证人：提交解决时落下来，没落就认提报人。"""
    v = (row.get('verifier') or '').strip()
    if not v:
        v = (row.get('created_by') or '').strip()
    return bool(v) and (_same(D.my_name(), v) or _same(D.me(), v))


def _defect_is_reporter(row):
    c = (row.get('created_by') or '').strip()
    return bool(c) and (_same(D.my_name(), c) or _same(D.me(), c))


def _camp_of(cid):
    """任务行（同一请求内缓存：缺陷页一次渲染会问十几次）。"""
    cid = int(cid or 0)
    if not cid:
        return None
    cache = None
    try:
        from flask import g
        cache = g.setdefault('_qt_camp_cache', {})
    except Exception:
        cache = None
    if cache is not None and cid in cache:
        return cache[cid]
    row = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_campaigns'), (cid,))
    if cache is not None:
        cache[cid] = row
    return row


def _defect_is_owner(row):
    """任务负责人兜底：任务 owner，其次这一轮的测试经理（转测单上落的那个人）。"""
    camp = _camp_of(row.get('campaign_id'))
    if not camp:
        return False
    if _is_test_owner(camp):
        return True
    rid = int(row.get('round_id') or 0)
    if not rid:
        return False
    try:
        tr = D.one('SELECT test_manager FROM %s WHERE round_id=? ORDER BY id DESC LIMIT 1'
                   % D.t('qt_transfers'), (rid,))
    except Exception:
        tr = None
    tm = ((tr or {}).get('test_manager') or '').strip()
    return bool(tm) and (_same(D.me(), tm) or _same(D.my_name(), tm))


def _defect_handed_off(row):
    """我是不是这条缺陷曾经的经手人：真正推进过（转派/开始修/提交解决），不是只写过一句话。

    v17.9.54.6：交出去的人不加字段记历史，查流转记录判断，只给“写补充说明”一项。
    """
    bid = int(row.get('id') or 0)
    if not bid:
        return False
    try:
        from flask import g
        cache = g.setdefault('_qt_hand_cache', {})
    except Exception:
        return False
    if bid not in cache:
        hit = False
        for who in (D.me(), D.my_name()):
            if not who:
                continue
            if D.one("SELECT 1 FROM %s WHERE defect_id=? AND actor=? "
                     "AND action IN ('assign','start','resolve','confirm') LIMIT 1"
                     % D.t('qt_defect_events'), (bid, who)):
                hit = True
                break
        cache[bid] = hit
    return cache[bid]


def _defect_relations(row):
    """这条缺陷与当前用户的关系（按当前身份算，不看角色）。"""
    rel = set()
    if D.is_platform_admin():
        rel.add('admin')
    if _defect_is_assignee(row):
        rel.add('assignee')
    if _defect_is_verifier(row):
        rel.add('verifier')
    if _defect_is_reporter(row):
        rel.add('reporter')
    if _defect_is_owner(row):
        rel.add('owner')
    return rel


def _defect_can_action(row, action):
    """按“当前关系”判权，不按角色（v17.9.54.6 收敛）。

      - 推进（开始修复 / 提交解决）只有当前处理人能做；
      - 收尾（关闭/按结论关闭/挂起/恢复/重开/退回/继续挂起）给 处理人、验证人、提报人、任务负责人；
      - 转派给上面这四类人，部门里其他成员不能把别人手上的活转走；
      - 写进展同样只给这四类人；已经交出去的原处理人只剩“补充说明”（写进记录并标记已转出）；
      - 平台管理员保留全部权限。
    """
    if D.role() not in ('admin', 'user'):
        return False
    rel = _defect_relations(row)
    if 'admin' in rel:
        return True
    inside = bool(rel & {'assignee', 'verifier', 'reporter', 'owner'})
    if action == 'comment':
        return inside or _defect_handed_off(row)
    if action == 'assign':
        return inside
    if action in ('start', 'resolve'):
        return 'assignee' in rel
    if action in ('close', 'conclusion', 'hang', 'restore', 'reopen', 'back', 'extend_hang'):
        return inside
    return inside


def _defect_can_edit_info(row):
    """改缺陷信息（标题/现象/复现步骤等）：处理人、任务负责人、平台管理员。

    v17.9.54.6：详情页与列表页原来两套判断（一个看角色、一个看人），
    这里统一收到 _can_edit_defect 一处，按钮显示与服务端校验不再打架。
    """
    if D.role() not in ('admin', 'user'):
        return False
    return _can_edit_defect(row)


def _defect_can_touch(row):
    """谁能动这条缺陷：处理人 / 验证人 / 提报人，管理员与任务负责人兜底。"""
    if D.role() not in ('admin', 'user'):
        return False
    if D.is_platform_admin():
        return True
    if _defect_is_assignee(row) or _defect_is_verifier(row) or _defect_is_reporter(row):
        return True
    return _defect_is_owner(row)


def _parse_ts(value):
    """'2026-12-25 15:42:56' → datetime；认不出返回 None。"""
    try:
        return datetime.strptime((value or '')[:19], '%Y-%m-%d %H:%M:%S')
    except Exception:
        return None


def _days_since(value):
    ts = _parse_ts(value)
    if not ts:
        return None
    return max(0, (datetime.now() - ts).days)


def _defect_hung_since(row):
    """挂起计时起点：最近一次「挂起 / 继续挂起」的时间。

    v17.9.54.6：原来用 updated_at 算，评论一句或转派一次就把 30 天计时清零，
    提醒可以被无限推后。这里改成看状态事件，只有真正挂起 / 续期才重新计时；
    老数据没有挂起事件时回退 updated_at，保持兼容。
    """
    bid = int(row.get('id') or 0)
    if bid:
        try:
            ev = D.one("SELECT created_at FROM %s WHERE defect_id=? "
                       "AND action IN ('hang','extend_hang') ORDER BY id DESC LIMIT 1"
                       % D.t('qt_defect_events'), (bid,))
            if ev and (ev.get('created_at') or '').strip():
                return ev['created_at']
        except Exception:
            pass
    return (row.get('updated_at') or '')


def _defect_hung_days(row):
    if (row.get('status') or '').strip() != '挂起':
        return 0
    return _days_since(_defect_hung_since(row)) or 0


def _defect_state_since(row):
    """进入当前状态的时间：最近一次真正的状态变更事件（评论不算）。"""
    bid = int(row.get('id') or 0)
    if bid:
        try:
            ev = D.one("SELECT created_at FROM %s WHERE defect_id=? AND to_status<>'' "
                       "AND from_status<>to_status ORDER BY id DESC LIMIT 1"
                       % D.t('qt_defect_events'), (bid,))
            if ev and (ev.get('created_at') or '').strip():
                return ev['created_at']
        except Exception:
            pass
    return (row.get('updated_at') or '')


def _name_of(username):
    """账号 → 显示名，给人看的记录里不出现英文账号。"""
    u = (username or '').strip()
    if not u:
        return ''
    for item in _defect_users():
        if item.get('username') == u:
            return item.get('label') or u
    return u


def _default_verifier(row):
    """验证人默认给这次转测的测试经理，其次任务负责人，最后给提报人；可被表单覆盖。"""
    cid = int(row.get('campaign_id') or 0)
    if cid:
        try:
            tr = D.one('SELECT test_manager FROM %s WHERE campaign_id=? ORDER BY id DESC LIMIT 1'
                       % D.t('qt_transfers'), (cid,))
        except Exception:
            tr = None
        if tr and (tr.get('test_manager') or '').strip():
            return tr['test_manager'].strip()
        camp = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_campaigns'), (cid,))
        if camp and (camp.get('owner') or '').strip():
            return camp['owner'].strip()
    return (row.get('created_by') or '').strip()


def _defect_attach_root(bid):
    root = os.path.join(_upload_root(), 'defects', str(int(bid)))
    os.makedirs(root, exist_ok=True)
    return root


def _defect_save_files(bid, files):
    """把这一步附的图/文件落到磁盘，返回 [{name, stored, size}]；超过 30MB 的跳过。"""
    out = []
    folder = _defect_attach_root(bid)
    seq = len(os.listdir(folder)) if os.path.isdir(folder) else 0
    for fs in files or []:
        if not fs or not (fs.filename or '').strip():
            continue
        try:
            fs.seek(0, os.SEEK_END)
            size = fs.tell()
            fs.seek(0)
        except Exception:
            size = 0
        if size > 30 * 1024 * 1024:
            continue
        seq += 1
        ext = os.path.splitext(fs.filename)[1][:12]
        stored = '%s_%d%s' % (datetime.now().strftime('%Y%m%d%H%M%S'), seq, ext)
        # v17.10.0.4：同一秒多人同时上传时 seq 会撞车、后一个覆盖前一个，这里顺延到不重名
        while os.path.exists(os.path.join(folder, stored)):
            seq += 1
            stored = '%s_%d%s' % (datetime.now().strftime('%Y%m%d%H%M%S'), seq, ext)
        fs.save(os.path.join(folder, stored))
        out.append({'name': fs.filename, 'stored': stored, 'size': size})
    return out


def _defect_files_of(form):
    try:
        return (request.files.getlist('files') or []) + (request.files.getlist('file') or [])
    except Exception:
        return []


# 每个动作需要哪些补充项：模板按目标状态把这些输入露出来，提交仍走同一套校验
DEFECT_ACTION_NEEDS = {
    'assign': ['assignee', 'note'],
    'start': [],
    'resolve': ['resolution', 'version', 'note'],
    'close': ['note'],
    'conclusion': ['resolution', 'note'],
    'reopen': ['note'],
    'back': ['note'],
    'hang': ['note'],
    'extend_hang': ['note'],
    'restore': [],
    'comment': [],
}
DEFECT_ACTION_TITLE = {
    'assign': '转派', 'start': '开始修复', 'resolve': '提交解决（转待验证）',
    'close': '关闭缺陷', 'conclusion': '按结论关闭', 'reopen': '重新打开', 'back': '退回待修复',
    'hang': '挂起', 'extend_hang': '继续挂起', 'restore': '恢复处理', 'comment': '保存进展',
}

# 每个动作落到哪个状态：动作入口也要按可达矩阵校验，不能只靠状态下拉把关
# v17.9.41.0：转派不再改状态，接的人从当前状态继续推进
# v17.9.54.6：继续挂起只把“挂起时钟”重设，状态仍是挂起
DEFECT_ACTION_TARGET = {
    'start': '修复中', 'resolve': '已解决', 'close': '已关闭',
    'conclusion': '已关闭', 'reopen': '修复中', 'back': '待修复', 'hang': '挂起',
    'extend_hang': '挂起', 'restore': '待修复', 'assign': None,
}


def _defect_next_actions(row):
    """当前状态能去的状态 → 动作，供状态下拉使用（不可达的不列，不靠报错兜）。"""
    st = (row.get('status') or '').strip()
    has_res = bool((row.get('resolution_code') or '').strip())
    out = []
    for target in D.DEFECT_NEXT.get(st, []):
        action = D.DEFECT_STATUS_ACTION.get((st, target))
        if not action:
            continue
        needs = list(DEFECT_ACTION_NEEDS.get(action, []))
        # v17.11.0.1：没有解决记录时，关闭必须选结论。
        # 以前 needs 固定 ['note']，下拉只让填一句话，提交才被服务端拦“不能按验证通过关闭”，
        # 等于在下拉里埋了一个点了必失败的选项。现在需要什么由这里一处决定。
        if action == 'close' and not has_res:
            needs = ['close_resolution', 'note']
        out.append({'status': target, 'action': action,
                    'label': DEFECT_ACTION_TITLE.get(action, action),
                    'label_ui': D.status_label(target),
                    'needs': needs})
    return out


# v17.10.0.1：轮次完成只冻结“测试事实”，不冻缺陷的收尾。
# 允许：关闭 / 按结论关闭 / 挂起 / 继续挂起 / 转派 / 补充说明（不改该轮的用例结果与结论）。
# 禁止：开始修复 / 提交解决 / 退回待修复 / 重新打开 / 恢复处理（这些会改“这轮测得怎么样”）。
_FROZEN_ROUND_ACTIONS = {'close', 'conclusion', 'hang', 'extend_hang', 'assign', 'comment'}


def _defect_round_frozen(row):
    rid = _as_int(row.get('round_id') or 0)
    return bool(rid and _terminal_round(rid) and not D.is_platform_admin())


def _defect_round_guard(row, action=None):
    if not _defect_round_frozen(row):
        return ''
    if action and action in _FROZEN_ROUND_ACTIONS:
        return ''
    return ('这条缺陷所属的测试轮次已完成，测试结论已冻结：只能关闭、挂起、转派或转成需求，'
            '不能再改修复状态。发布后复现请在任务页新建回归轮再登记。')


def _frozen_acts(acts, row):
    """冻结轮次下把“会改测试结论”的入口收掉，页面不再摆出点了必报错的按钮。"""
    if not _defect_round_frozen(row):
        return acts
    return {k: (v if k in _FROZEN_ROUND_ACTIONS else False) for k, v in acts.items()}


def _apply_defect_action(row, action, f):
    """缺陷动作的唯一执行入口，返回 (ok, 提示)。

    所有入口（动作按钮、状态下拉、任务页下拉、编辑页）都走这里，
    保证同一件事只有一套权限、必填和副作用，事件也不会漏记。
    """
    if action not in DEFECT_ACTION_NEEDS:
        return False, '未知动作'
    if not _defect_can_action(row, action):
        if action in ('start', 'resolve'):
            return False, '这一步只有当前处理人能点，要换人先用「转派」'
        if action == 'close':
            return False, '关闭由处理人、验证人或任务负责人来做；你不在这一单的流转里'
        if action == 'comment':
            return False, '只有这条缺陷的处理人、验证人、提报人或任务负责人能写进展'
        if action == 'assign':
            return False, '转派由这条缺陷的处理人、验证人、提报人或任务负责人来做'
        if action == 'extend_hang':
            return False, '继续挂起由处理人或任务负责人来做'
        return False, '这一步要由当前处理人、验证人或任务负责人来做'
    guard = _defect_round_guard(row, action)
    if guard:
        return False, guard
    old_st = (row.get('status') or '').strip()
    tgt = DEFECT_ACTION_TARGET.get(action)
    if tgt and tgt != old_st and action != 'assign' and tgt not in D.DEFECT_NEXT.get(old_st, []):
        nxt = '、'.join(D.DEFECT_NEXT.get(old_st, [])) or '无'
        return False, '「%s」现在不能直接走到「%s」。从这一步能去的是：%s' % (old_st, tgt, nxt)

    bid = int(row.get('id') or 0)
    old = (row.get('status') or '').strip()
    now = D.now()
    who = D.my_name()
    dev = _defect_is_assignee(row)

    def note_of(limit=300):
        return (f.get('note') or f.get('reopen_reason') or '').strip()[:limit]

    def bump(status, extra='', vals=(), note=''):
        D.run('UPDATE %s SET status=?, updated_at=?%s WHERE id=?' % (D.t('qt_defects'), extra),
              tuple([status, now] + list(vals) + [bid]))
        if row.get('exec_id'):
            D.run('UPDATE %s SET defect_status=?, updated_at=? WHERE id=?'
                  % D.t('qt_executions'), (status, now, int(row['exec_id'])))
        _log_defect_event(bid, action, old, status, note)
        rid = _as_int(row.get('round_id') or 0)
        if rid:
            try:
                D.sync_round(rid)
            except Exception:
                pass

    def save_attach():
        return _defect_save_files(bid, _defect_files_of(f))

    # ---- 转派（带排查情况的交接）----
    if action in ('assign', 'confirm'):
        assignee = (f.get('assignee') or '').strip()
        if not assignee:
            return False, '先选一个转派对象'
        if _same(assignee, row.get('assignee') or ''):
            return False, '接手人没有变化，换一个人再转派'
        if _same(assignee, D.me()) or _same(assignee, D.my_name()):
            return False, '这条现在就在你手里，转给别人吧'
        why = note_of(2000)
        if len(why) < 8:
            return False, '转派要把你查到哪一步写清楚（至少 8 个字），接手的人靠这段话接着干'
        files = save_attach()
        D.run('UPDATE %s SET assignee=?, assigned_at=?, updated_at=? WHERE id=?'
              % D.t('qt_defects'), (assignee, now, now, bid))
        _log_defect_event(bid, 'assign', old, old, why, kind='handoff',
                          new_value=assignee, attachments=files)
        return True, '已转派给 %s，对方工作台会看到这条待办' % assignee

    # ---- 开始修复 ----
    if action == 'start':
        if not (row.get('assignee') or '').strip():
            return False, '还没有处理人，先指派再开始修复'
        note = note_of() or '开始修复'
        bump('修复中', note=note)
        return True, '已进入修复中，工作台已挂在你名下'

    # ---- 提交解决（进待验证，并指定验证人）----
    if action == 'resolve':
        code = (f.get('resolution_code') or '').strip()
        ver = (f.get('resolved_version') or '').strip()
        note = note_of(2000)
        if code not in D.DEFECT_RESOLUTION or code in ('转需求',):
            return False, '提交解决时要选一个结论（转需求请用右上角「转需求」）'
        if not ver:
            # v17.10.0.1：有些测试本来就没有版本可关联，留空按「未进版本」记，
            # 不再逼用户手打四个字才让提交。
            ver = '未进版本'
        if len(note) < 2:
            return False, '用一句话写清改了什么（至少 2 个字）'
        verifier = (f.get('verifier') or '').strip() or (row.get('verifier') or '').strip() \
            or _default_verifier(row)
        vname = _name_of(verifier)
        files = save_attach()
        bump('已解决',
             ', resolution=?, resolution_code=?, resolved_version=?, resolved_by=?,'
             ' resolved_by_name=?, resolved_at=?, ready_at=?, verifier=?, verifier_name=?,'
             ' reopen_reason=""',
             (note, code, ver, D.me(), who, now, now, verifier, vname),
             note='%s · %s · %s' % (code, ver, note))
        extra = '，已交给%s验证' % (vname or '验证人') if (verifier or '') else ''
        if files:
            _log_defect_event(bid, 'comment', '已解决', '已解决', '提交解决时附带的材料',
                              kind='note', attachments=files)
        return True, '已提交解决：%s / %s%s' % (code, ver, extra)

    # ---- 关闭缺陷（谁接手谁关，原因按身份定） ----
    if action == 'close':
        note = note_of(2000)
        code = (f.get('resolution_code') or '').strip()
        if code == D.DEFECT_CLOSE_FIXED:
            # v17.11.0.2：没有解决记录、但确认已修好。
            # 不再逼人先走「提交解决」再看一遍，直接按验证通过收尾；
            # 结论码仍写标准码「已解决」，报表和有效缺陷统计不被新词污染。
            if len(note) < 2:
                return False, '写一句验证依据：怎么确认已经修好的'
            bump('已关闭',
                 ', closed_reason=?, resolution_code=?, resolution=?, resolved_version=?,'
                 ' ready_at=COALESCE(ready_at, ?), verified_by=?, verified_by_name=?, verified_at=?',
                 ('验证通过', '已解决', note, '未进版本', now, D.me(), who, now),
                 note='已修复（验证通过）：%s' % note)
            return True, '已按「已修复」关闭（记验证通过）'
        if code in D.DEFECT_CLOSE_NONFIX:
            # 非修复类的收尾：按结论关闭，理由就是这句结论
            if len(note) < 2:
                return False, '写一句依据，后面的人才知道为什么这么定'
            bump('已关闭',
                 ', closed_reason=?, resolution_code=?, resolution=?, verified_by=?,'
                 ' verified_by_name=?, verified_at=?',
                 ('结论关闭', code, note, D.me(), who, now),
                 note='%s：%s' % (code, note))
            return True, '已按「%s」关闭' % code
        dev = _defect_is_assignee(row)
        ver = _defect_is_verifier(row)
        if not note:
            return False, '关闭前写一句结论，记录里要能看出为什么关'
        # v17.11.0.1：先看“有没有解决记录”，再谈身份。
        # 以前先按身份推「验证通过」再校验，导致修复中/待修复的缺陷除处理人外谁都被拦，
        # 而弹窗又没有结论可选，等于死路。现在没有解决记录的一律要求选结论走「结论关闭」。
        has_res = bool((row.get('resolution_code') or code or '').strip())
        if not has_res:
            return False, ('这条还没有解决记录：确认修好了选「已修复」（按验证通过关）；'
                           '不修的选设计如此/重复缺陷/外部原因/无法重现/延期处理/不予解决。')
        if ver and not dev:
            reason = '验证通过'
        elif dev and not ver:
            reason = '结论关闭'
            note = '处理人自行关闭（未经过验证人复测）：%s' % note
        else:
            reason = (f.get('closed_reason') or '').strip()
            if reason not in D.DEFECT_CLOSE_REASON:
                # v17.9.54.6：提报人/负责人关一条没修过的缺陷（比如挂起到期后决定不做），
                # 原来一律落到“验证通过”再被拦住，等于给了一条走不通的路；这种情况记「结论关闭」。
                reason = '验证通过' if (row.get('resolution_code') or code) else '结论关闭'
        if reason == '验证通过' and not (row.get('resolution_code') or code):
            return False, '还没有解决记录，不能按“验证通过”关闭；不修的直接选个结论再关'
        files = save_attach()
        bump('已关闭',
             ', closed_reason=?, resolution_code=?, verified_by=?, verified_by_name=?, verified_at=?',
             (reason, code or (row.get('resolution_code') or ''), D.me(), who, now),
             note='%s%s' % (reason, ('：' + note) if note else ''))
        if files:
            _log_defect_event(bid, 'comment', '已关闭', '已关闭', '关闭时附带的材料',
                              kind='note', attachments=files)
        return True, '缺陷已关闭（%s%s）' % (reason, ('：' + note) if note else '')

    # ---- 按结论关闭（不是修复后的验证关闭） ----
    if action == 'conclusion':
        code = (f.get('resolution_code') or '').strip()
        note = note_of()
        if code not in D.DEFECT_CLOSE_NONFIX:
            return False, '按结论关闭要选一个结论：设计如此 / 重复缺陷 / 外部原因 / 无法重现 / 延期处理 / 不予解决'
        if len(note) < 2:
            return False, '写一句依据，后面的人才知道为什么这么定'
        if code == '重复缺陷' and not note:
            return False, '重复缺陷请在主单号里写清和哪条重复'
        bump('已关闭',
             ', closed_reason=?, resolution_code=?, resolution=?, verified_by=?, verified_by_name=?, verified_at=?',
             ('结论关闭', code, note, D.me(), who, now),
             note='%s：%s' % (code, note))
        return True, '已按「%s」关闭' % code

    # ---- 重新打开 / 退回 ----
    if action in ('reopen', 'back'):
        why = note_of()
        if len(why) < 4:
            return False, ('重新打开' if action == 'reopen' else '退回') + '要写明原因（至少 4 个字）'
        if action == 'reopen':
            bump('修复中',
                 ', reopen_count=COALESCE(reopen_count,0)+1, reopen_reason=?, closed_reason="",'
                 ' resolved_at="", verified_by="", verified_by_name="", verified_at=""',
                 (why,), note='重开：%s' % why)
            return True, '已重新打开，请处理人继续跟进'
        bump('待修复', '', (), note='退回待修复：%s' % why)
        return True, '已退回待修复'

    # ---- 挂起 / 恢复 ----
    if action == 'hang':
        why = note_of()
        if len(why) < 2:
            return False, '挂起要写一句原因或计划复看的版本'
        bump('挂起', ', reopen_reason=""', (), note='挂起：%s' % why)
        return True, '已挂起（延期处理），超过 30 天会在工作台提醒'

    # ---- 继续挂起（v17.9.54.6）：到期后显式延期，重设 30 天计时并留痕 ----
    if action == 'extend_hang':
        if old != '挂起':
            return False, '只有挂起中的缺陷需要继续挂起'
        why = note_of()
        if len(why) < 4:
            return False, '写清为什么继续挂（至少 4 个字），后面的人才知道在等什么'
        bump('挂起', ', reopen_reason=""', (), note='继续挂起 30 天：%s' % why)
        return True, '已继续挂起 30 天，到第 30 天工作台会再提醒一次（原因：%s）' % why

    if action == 'restore':
        note = note_of() or '恢复处理'
        bump('待修复', note=note)
        return True, '已恢复为待修复'

    # ---- 备注（不改变状态） ----
    if action == 'comment':
        note = note_of(2000)
        files = save_attach()
        if len(note) < 1 and not files:
            return False, '写一句进展，或者先贴一张图/加个附件'
        # v17.9.54.6：已经交出去的原处理人只能写“补充说明”，记录里单独标出，
        # 与当前处理人的推进内容区分开；这类补充说明不参与任何时限计算。
        rel = _defect_relations(row)
        handed = not (rel & {'assignee', 'verifier', 'reporter', 'owner', 'admin'})
        _log_defect_event(bid, 'comment', old, old, note,
                          kind='handoff_note' if handed else 'note', attachments=files)
        try:
            D.run('UPDATE %s SET updated_at=? WHERE id=?' % D.t('qt_defects'), (now, bid))
        except Exception:
            pass
        if handed:
            return True, '已记为补充说明（这条已在 %s 手上，不会改变它的状态）' % (
                _name_of(row.get('assignee') or '') or '接手人')
        return True, '已记入流转记录'
    return False, '未知动作'


@blueprint.route('/defects/<int:bid>/timeline', methods=['GET'])
def defect_timeline(bid):
    """缺陷流转记录（时间线），供详情行内展开。"""
    rows = D.q('SELECT * FROM %s WHERE defect_id=? ORDER BY id ASC' % D.t('qt_defect_events'), (bid,))
    label = {'confirm': '确认并指派', 'start': '开始修复', 'resolve': '提交解决', 'close': '关闭缺陷',
             'reopen': '重新打开', 'hang': '挂起', 'assign': '转派', 'status': '改状态',
             'comment': '进展', 'conclusion': '按结论关闭', 'back': '退回待修复', 'restore': '恢复处理',
             'extend_hang': '继续挂起',
             'transfer_auto_close': '转需求自动关闭'}
    items = [{'action': ('补充说明（已转出）' if (r.get('kind') or '') == 'handoff_note'
                         else label.get(r.get('action') or '', r.get('action') or '')),
              'from': D.status_label(r.get('from_status') or ''),
              'to': D.status_label(r.get('to_status') or ''),
              'note': r.get('note') or '', 'kind': r.get('kind') or 'system',
              'who': r.get('actor_name') or r.get('actor') or '系统',
              'role': r.get('actor_role') or '',
              'at': (r.get('created_at') or '')[:16]} for r in rows]
    return jsonify({'ok': True, 'items': items})


@blueprint.route('/defects/<int:bid>/action', methods=['POST'])
def defect_action(bid):
    """动作入口：按钮、更多菜单都提交到这里，具体校验在 _apply_defect_action。"""
    back = request.referrer or url_for('dept_testing.defects')
    row = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_defects'), (bid,))
    if not row:
        abort(404)
    action = (request.form.get('action') or '').strip()
    ok, msg = _apply_defect_action(row, action, request.form)
    flash(msg, 'success' if ok else 'error')
    return redirect(back)


@blueprint.route('/defects/<int:bid>/status', methods=['POST'])
def defect_status(bid):
    """状态下拉入口：把目标状态翻成动作再执行，不直接改字段。

    这样“下拉快改”和“动作按钮”走的是同一套权限、必填与留痕，
    不可达的状态也不会被悄悄写进去。

    v17.11.4.0：列表页下拉改选走局部刷新（X-Requested-With: bos-defect），
    回新徽章，不再整页跳转。
    """
    ajax = (request.headers.get('X-Requested-With') or '') == _DEFECT_AJAX_HEADER
    back = request.referrer or url_for('dept_testing.defects')

    def fail(msg, code=400):
        if ajax:
            return jsonify(ok=False, message=msg), code
        flash(msg, 'error')
        return redirect(back)

    row = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_defects'), (bid,))
    if not row:
        return fail('缺陷不存在', 404)
    # 下拉给的是界面文案（待验证），这里换回内部状态码再翻动作
    status = D.status_value((request.form.get('status') or '').strip())
    if status not in D.DEFECT_STATUS:
        return fail('状态不合法')
    old = (row.get('status') or '').strip()
    if status == old:
        return fail('状态没有变化。要写进展用下面的输入框，要换人用「转派」。')
    action = D.DEFECT_STATUS_ACTION.get((old, status)) or ''
    if not action:
        nxt = '、'.join(D.status_label(x) for x in D.DEFECT_NEXT.get(old, [])) or '无'
        return fail('「%s」现在不能直接改成「%s」。这一步能去的是：%s'
                    % (D.status_label(old), D.status_label(status), nxt))
    ok, msg = _apply_defect_action(row, action, request.form)
    if ajax:
        if not ok:
            return jsonify(ok=False, message=msg), 400
        fresh = D.one('SELECT * FROM %s WHERE id=?' % D.t('qt_defects'), (bid,)) or row
        st = (fresh.get('status') or '').strip()
        return jsonify(ok=True, id=int(bid), message=msg,
                       status=st, label=defect_label(st), badge=defect_badge(st),
                       closed=not defect_open(st))
    flash(msg, 'success' if ok else 'error')
    return redirect(back)


_DEFECT_AJAX_HEADER = 'bos-defect'


@blueprint.route('/tasks/<int:cid>/defects/add', methods=['POST'])
def task_defect_add(cid):
    camp = _task(cid)
    r = _round_for(cid)
    ajax = (request.headers.get('X-Requested-With') or '') == _DEFECT_AJAX_HEADER

    def fail(msg):
        if ajax:
            return jsonify(ok=False, message=msg)
        flash(msg, 'error')
        return redirect(_task_back(cid, 'defects'))

    if not camp or not D.can_edit(camp):
        return fail('无权新增缺陷')
    if r and _terminal_round(r['id']):
        return fail('当前迭代已经完成，不能往已完成的轮次里补缺陷。'
                    '请在任务页新建回归轮，把发布后发现的问题登记到新轮次。')
    f = request.form
    desc = (f.get('description') or '').strip()
    if not desc:
        return fail('缺陷描述必填')
    req_id = _as_int(f.get('requirement_id') or 0)
    case_id = _as_int(f.get('case_id') or 0)
    point_id = _as_int(f.get('point_id') or 0)
    if req_id and not D.one('SELECT 1 FROM %s WHERE id=? AND campaign_id=? AND deleted_at IS NULL'
                            % D.t('qt_requirements'), (req_id, cid)):
        return fail('关联需求不属于当前任务')
    if case_id and not D.one('SELECT 1 FROM %s WHERE id=? AND deleted_at IS NULL AND (campaign_id=? OR campaign_id=0)'
                             % D.t('qt_cases'), (case_id, cid)):
        return fail('关联用例不属于当前任务或公共用例库')
    if point_id and not D.one('SELECT 1 FROM %s WHERE id=? AND deleted_at IS NULL AND (campaign_id=? OR campaign_id=0)'
                              % D.t('qt_points'), (point_id, cid)):
        return fail('关联测试点不属于当前任务或公共用例库')
    picked_assignee = (f.get('assignee') or '').strip()
    status = (f.get('status') or '').strip()
    if status not in DEFECT_STATUS:
        # 统一进待修复：没选处理人就先挂在登记人名下，回头发现在谁手里就转给谁
        status = '待修复'
    severity = (f.get('severity') or '一般').strip()
    if severity not in D.DEFECT_SEVERITY:
        severity = '一般'
    priority = (f.get('priority') or 'P2').strip()
    if priority not in D.DEFECT_PRIORITY:
        priority = 'P2'
    defect_type = (f.get('defect_type') or '功能').strip()
    if defect_type not in D.DEFECT_TYPE:
        defect_type = '功能'
    exec_id = 0
    if r and case_id:
        e = D.one('SELECT * FROM %s WHERE round_id=? AND case_id=?' % D.t('qt_executions'), (r['id'], case_id))
        exec_id = int(e['id']) if e else 0
    rid = int((r or {}).get('id') or 0)
    found_version = (f.get('found_version') or '').strip() or (r or {}).get('version_no') or camp.get('target_version') or ''
    bug_no = (f.get('bug_no') or '').strip()
    title = (f.get('title') or '').strip() or desc.split('\n')[0].strip()[:120]
    # v17.11.8.3：任务内登记的缺陷也能指定所属产品（默认跟随任务产品）
    product_code = _defect_product(f.get('product_code'), cid)
    did = D.run('INSERT INTO %s(campaign_id, round_id, requirement_id, case_id, point_id, bug_no, title, description, '
          'zentao_url, status, exec_id, severity, priority, defect_type, assignee, environment, found_version, '
          'reproduce_steps, expected_result, actual_result, resolution, created_by, created_at, updated_at, product_code) '
          'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)' % D.t('qt_defects'),
          (cid, rid, req_id, case_id, point_id, bug_no, title, desc,
           (f.get('zentao_url') or '').strip(), status, exec_id, severity, priority, defect_type,
           (f.get('assignee') or '').strip(), (f.get('environment') or '').strip(), found_version,
           (f.get('reproduce_steps') or '').strip(), (f.get('expected_result') or '').strip(),
           (f.get('actual_result') or '').strip(), (f.get('resolution') or '').strip(),
           D.my_name(), _now(), _now(), product_code))
    if not bug_no and did:
        bug_no = 'BUG-%s-%03d' % (datetime.now().strftime('%Y-%m%d'), did)
        D.run('UPDATE %s SET bug_no=? WHERE id=?' % D.t('qt_defects'), (bug_no, did))
    if exec_id:
        _sync_exec_bug_nos(exec_id)
    if rid:
        D.sync_round(rid)
    if ajax:
        # 1B：新行直接回给前端插入当前页，不走 302，也不依赖任何缓存层
        row = next((x for x in _task_defects(cid) if int(x['id']) == int(did)), {})
        who = (row.get('assignee') or '').strip()
        label = next((u['label'] for u in _defect_users() if u['username'] == who), '') or who or '未指派'
        return jsonify(ok=True, defect={
            'id': int(did),
            'no': row.get('display_no') or bug_no or ('#%s' % did),
            'created_at': (row.get('created_at') or '')[:16],
            'desc': row.get('description') or desc,
            'severity': row.get('severity') or '',
            'priority': row.get('priority') or '',
            'defect_type': row.get('defect_type') or '',
            'environment': row.get('environment') or '',
            'status': row.get('status') or '',
            'assignee_label': label,
            'req_code': row.get('req_code') or '',
            'req_title': row.get('req_title') or '',
            'case_code': row.get('case_code') or '',
            'case_title': row.get('case_title') or '',
            'found_version': row.get('found_version') or row.get('round_version') or '',
            'product': row.get('prod_code') or '',
            'product_label': D.product_name_map().get((row.get('prod_code') or ''), '') or (row.get('prod_code') or '未关联'),
            'exec_result': row.get('exec_result') or '',
            'zentao_url': row.get('zentao_url') or '',
            'bug_no': row.get('bug_no') or '',
            'track_url': url_for('dept_testing.defect_page', bid=did),
            'edit_url': url_for('dept_testing.task_defect_edit', cid=cid, bid=did),
        })
    flash('缺陷已登记', 'success')
    return redirect(url_for('dept_testing.task_detail', cid=cid, tab='defects', rid=rid or None))


@blueprint.route('/tasks/<int:cid>/defects/<int:bid>/edit', methods=['GET', 'POST'])
def task_defect_edit(cid, bid):
    camp = _task(cid)
    d = D.one('SELECT * FROM %s WHERE id=? AND campaign_id=?' % D.t('qt_defects'), (bid, cid))
    default_return = _task_back(cid, 'defects')
    return_url = _defect_return_url(default_return, bid)
    if not camp or not d:
        flash('缺陷不存在或不属于当前任务', 'error')
        return redirect(default_return)
    manager = bool(D.can_edit(camp))
    # 缺陷处理人必须能填解决方案并推进状态，否则“指派给研发”之后研发无处落笔，
    # 只能再由测试负责人代填，责任链断裂。处理人可改自己的缺陷，但不能关闭或转派。
    is_assignee = (_same(D.my_name(), (d.get('assignee') or '').strip())
                   or _same(D.me(), (d.get('assignee') or '').strip()))
    if not (manager or is_assignee):
        flash('只有任务负责人、测试管理员或缺陷处理人可以编辑缺陷', 'error')
        return redirect(return_url)
    if request.method == 'POST':
        f = request.form
        defect_round_id = _as_int(d.get('round_id') or 0)
        if defect_round_id and _terminal_round(defect_round_id):
            flash('这条缺陷所属的测试轮次已完成，缺陷内容和结论已经冻结，不能再编辑。'
                  '发布后需要修正的，请在任务页新建回归轮登记新缺陷。',
                  'error')
            return redirect(url_for('dept_testing.task_detail', cid=cid, tab='defects', rid=defect_round_id))
        desc = (f.get('description') or d.get('description') or '').strip()
        if not desc:
            flash('缺陷描述必填', 'error')
            return redirect(url_for('dept_testing.task_defect_edit', cid=cid, bid=bid,
                                    return_to=f.get('return_to') or ''))
        # v17.9.40.1：编辑页只改内容，不再提供状态下拉——状态统一走动作/状态下拉，
        # 免得“编辑保存”绕过必填和留痕，同一个缺陷出现两条改法。
        if (f.get('assignee') or '').strip() and not manager:
            # 处理人不能自己换人，改派由测试负责人或被指派人在动作条上带原因完成。
            f = dict(f)
            f['assignee'] = (d.get('assignee') or '').strip()
        severity = (f.get('severity') or '').strip()
        if severity not in D.DEFECT_SEVERITY:
            severity = d.get('severity') or '一般'
        priority = (f.get('priority') or '').strip()
        if priority not in D.DEFECT_PRIORITY:
            priority = d.get('priority') or 'P2'
        defect_type = (f.get('defect_type') or '').strip()
        if defect_type not in D.DEFECT_TYPE:
            defect_type = d.get('defect_type') or '功能'
        req_id = _as_int(f.get('requirement_id') or 0)
        point_id = _as_int(f.get('point_id') or 0)
        case_id = _as_int(f.get('case_id') or 0)
        if req_id and not D.one('SELECT 1 FROM %s WHERE id=? AND campaign_id=? AND deleted_at IS NULL'
                                % D.t('qt_requirements'), (req_id, cid)):
            flash('关联需求不属于当前任务', 'error')
            return redirect(url_for('dept_testing.task_defect_edit', cid=cid, bid=bid,
                                    return_to=f.get('return_to') or ''))
        if case_id and not D.one('SELECT 1 FROM %s WHERE id=? AND deleted_at IS NULL AND (campaign_id=? OR campaign_id=0)'
                                 % D.t('qt_cases'), (case_id, cid)):
            flash('关联用例不属于当前任务或公共用例库', 'error')
            return redirect(url_for('dept_testing.task_defect_edit', cid=cid, bid=bid,
                                    return_to=f.get('return_to') or ''))
        title = (f.get('title') or '').strip() or desc.split('\n')[0].strip()[:120]
        old_assignee = (d.get('assignee') or '').strip()
        new_assignee = (f.get('assignee') or '').strip() or old_assignee
        fields = {
            'title': title,
            'description': desc, 'bug_no': (f.get('bug_no') or '').strip(),
            'zentao_url': (f.get('zentao_url') or '').strip(),
            'severity': severity, 'priority': priority, 'defect_type': defect_type,
            'assignee': new_assignee, 'environment': (f.get('environment') or '').strip(),
            'found_version': (f.get('found_version') or '').strip(),
            'reproduce_steps': (f.get('reproduce_steps') or '').strip(),
            'expected_result': (f.get('expected_result') or '').strip(),
            'actual_result': (f.get('actual_result') or '').strip(),
            'resolution': (f.get('resolution') or '').strip(),
            'requirement_id': req_id, 'point_id': point_id, 'case_id': case_id,
            # v17.11.8.3：任务内编辑缺陷同样能改/清空所属产品（清空＝跟随任务产品）
            'product_code': (f.get('product_code') or '').strip(),
        }
        if new_assignee != old_assignee:
            fields['assigned_at'] = _now()
            _log_defect_event(bid, 'assign', d.get('status'), d.get('status'),
                              '编辑页改处理人：%s%s' % (new_assignee,
                                                        ('（原 %s）' % old_assignee) if old_assignee else ''))
        sets = ', '.join('%s=?' % k for k in fields)
        D.run('UPDATE %s SET %s, updated_at=? WHERE id=?' % (D.t('qt_defects'), sets),
              tuple(fields[k] for k in fields) + (_now(), bid))
        if d.get('exec_id'):
            _sync_exec_bug_nos(int(d['exec_id']))
        if d.get('round_id'):
            D.sync_round(int(d['round_id']))
        try:
            from paste_images import bind_form as _paste_bind
            _paste_bind(request.form, 'defect', bid, ['description', 'reproduce_steps'])
        except Exception:
            pass
        flash('缺陷已保存', 'success')
        return redirect(return_url)
    reqs = D.q('SELECT * FROM %s WHERE campaign_id=? AND deleted_at IS NULL ORDER BY code, id'
               % D.t('qt_requirements'), (cid,))
    cases = D.q('SELECT cs.*, CASE WHEN r.demand_no IS NULL OR length(r.demand_no)=0 THEN r.code ELSE r.demand_no END AS req_code FROM %s cs LEFT JOIN %s r ON r.id=cs.requirement_id '
                'WHERE cs.deleted_at IS NULL AND (cs.campaign_id=? OR cs.campaign_id=0) ORDER BY cs.id'
                % (D.t('qt_cases'), D.t('qt_requirements')), (cid,))
    points = D.q('SELECT p.*, CASE WHEN r.demand_no IS NULL OR length(r.demand_no)=0 THEN r.code ELSE r.demand_no END AS req_code FROM %s p LEFT JOIN %s r ON r.id=p.requirement_id '
                 'WHERE p.deleted_at IS NULL AND (p.campaign_id=? OR p.campaign_id=0) ORDER BY p.id'
                 % (D.t('qt_points'), D.t('qt_requirements')), (cid,))
    linked_demands = _linked_demands_map().get(d.get('bug_no') or D.defect_no(d), [])
    # 任务缺陷已经通过 requirement_id 挂在某个测试需求下；如果该测试需求又
    # 带出 demand_id，说明这条缺陷本来就有需求归属，不能再引导重复转需求。
    test_demand = None
    req = D.one('SELECT demand_id, demand_no FROM %s WHERE id=?' % D.t('qt_requirements'),
                (int(d.get('requirement_id') or 0),))
    if req:
        if req.get('demand_id'):
            test_demand = _demand_order(req.get('demand_id'))
        if not test_demand and req.get('demand_no'):
            test_demand = _demand_order(req.get('demand_no'))
    if test_demand and any(dm['id'] == test_demand['id'] for dm in linked_demands):
        test_demand = None
    return render_template('qt_lean_defect_edit.html', **_ctx(
        page='tasks', camp=camp, defect=d, reqs=reqs, cases=cases, points=points,
        defect_status=DEFECT_STATUS, defect_resolution=D.DEFECT_RESOLUTION, defect_close_reason=D.DEFECT_CLOSE_REASON, defect_severity=D.DEFECT_SEVERITY,
        defect_priority=D.DEFECT_PRIORITY, defect_type=D.DEFECT_TYPE,
        linked_demands=linked_demands, test_demand=test_demand,
        products=D.product_options(),
        users=_defect_users(), can_change_assignee=manager,
        return_url=return_url, return_to=request.values.get('return_to') or ''))



@blueprint.route('/tasks/<int:cid>/complete', methods=['POST'])
def task_complete(cid):
    camp = _task(cid)
    r = _round_for(cid)
    if not camp or not r:
        flash('任务或轮次不存在', 'error')
        return redirect(url_for('dept_testing.tasks'))
    if not _is_test_owner(camp):
        flash('只有这个版本的测试负责人或测试管理员可以完成本轮测试', 'error')
        return redirect(_task_back(cid, 'exec'))
    if _status_of_transfer(_transfer(cid, r['id'])) not in (CONFIRM_OK, '已完成'):
        flash('转测单未完成双确认，不能完成', 'error')
        return redirect(_task_back(cid, 'transfer'))
    # v17.11.7.0：结论两档；空 = 自动判定。旧「有条件通过」不再受理。
    conclusion = (request.form.get('conclusion') or '').strip()
    if conclusion not in ('通过', '不通过'):
        conclusion = ''
    independent = D.is_independent_task(camp)
    # 独立测试：只写测试结论，不推进需求状态（需求闭环仍走需求工单），完成时回写缺陷验证事实
    ok, msg = D.complete_round(r['id'], conclusion, request.form.get('waiver') or '',
                               write_back_demands=not independent, judge=not independent)
    if not ok:
        flash(msg, 'error')
        return redirect(_task_back(cid, 'defects'))
    D.run('UPDATE %s SET confirm_status="已完成", updated_at=? WHERE round_id=?' % D.t('dt_batches'),
          (_now(), r['id']))
    # 转测单也收口，避免任务和轮次已完成、转测单却还显示“已接收”
    D.run('UPDATE %s SET confirm_status="已完成", updated_at=? WHERE round_id=?' % D.t('qt_transfers'),
          (_now(), r['id']))
    # 轮次完成后确认状态同步收口：列表与任务页不再显示“已接收”，避免已完成任务看起来还在等接测。
    _sync_campaign_confirm(cid, '已完成')
    if independent:
        # 独立测试没有版本发布可以收口任务，这里自己收口；再开验证轮会自动回到进行中
        D.run('UPDATE %s SET status="done", updated_at=? WHERE id=?' % D.t('qt_campaigns'), (_now(), cid))
        # v17.9.54.2：独立测试不判结论，也不按整轮结论批量改缺陷状态；
        # 缺陷的闭环只发生在缺陷台账/详情里，这里只报事实。
        n_open = D.open_defect_count(cid, r['id'])
        # v17.11.7.0：独立测试也要给需求侧留一条只读验证结论，否则手动关闭时没有证据。
        n_verdict = D.write_independent_verdicts(r['id'])
        flash('本轮验证已完成。本轮未关闭缺陷 %d 条，已按需求写回 %d 条只读「独立验证结论」；'
              '缺陷请到「4 缺陷台账」逐条闭环，需求关闭在需求工单或版本发布评审里完成。'
              % (n_open, n_verdict), 'success')
        return redirect(url_for('dept_testing.task_detail', cid=cid, tab='report', rid=r['id']))
    flash('轮次已完成，结论：%s。可以回到版本规划提交发布评审' % (conclusion or '自动判定'), 'success')
    return redirect(url_for('dept_testing.task_detail', cid=cid, tab='defects', rid=r['id']))


# ---------------- 用例库 ----------------
def _asset_filters(source=None):
    source = request.args if source is None else source
    keyword = (source.get('q') or '').strip()
    product = (source.get('product') or '').strip()
    module_id = 0
    try:
        module_id = _as_int(source.get('module_id') or 0)
    except (TypeError, ValueError):
        module_id = 0
    demand = (source.get('demand') or '').strip()
    if demand not in ('yes', 'no'):
        demand = ''
    case_type = (source.get('case_type') or '').strip()
    test_env = (source.get('test_env') or '').strip()
    completeness = (source.get('completeness') or '').strip()
    if completeness not in ('missing', 'complete', 'skeleton'):
        completeness = ''
    return keyword, product, module_id, demand, case_type, test_env, completeness


def _asset_rows(keyword='', product='', module_id=0, demand='', case_type='', test_env='',
                completeness='', limit=None, offset=0):
    rows = D.library_cases(product_code=product, module_id=module_id, keyword=keyword,
                           include_disabled=True, demand_filter=demand,
                           case_type=case_type, test_env=test_env, completeness=completeness,
                           limit=limit, offset=offset, order='recent')
    # 用例库首屏按最近新增/修改优先，避免新建用例因为模块排序落到最后一页、看起来“不见了”。
    rows.sort(key=lambda x: int(x.get('id') or 0), reverse=True)
    label = {'steps': '操作步骤', 'expected': '预期结果'}
    for row in rows:
        missing = test_assets.case_missing_fields(row)
        row['missing_fields'] = missing
        row['missing_label'] = ('缺步骤/预期' if len(missing) == 2 else
                                ('缺步骤' if missing == ['steps'] else
                                 ('缺预期' if missing == ['expected'] else '')))
        row['missing_title'] = ('缺' + '、'.join(label[x] for x in missing)) if missing else ''
    return rows


def _filter_asset_rows(rows, completeness=''):
    if completeness == 'missing':
        return [x for x in rows if x.get('missing_fields')]
    if completeness == 'complete':
        return [x for x in rows if not x.get('missing_fields')]
    if completeness == 'skeleton':
        return [x for x in rows if len(x.get('missing_fields') or []) == 2]
    return rows


def _asset_back(default=None):
    """动作完成后回到原筛选页；只接受本站 /dept_testing/assets 路径，防开放跳转。"""
    raw = (request.form.get('next') or '').strip()
    if raw.startswith('/dept_testing/assets'):
        parts = urlsplit(raw)
        if not parts.scheme and not parts.netloc:
            # 保存/启停/删除后关闭编辑弹窗，但保留 q、page、test_env 等筛选条件。
            kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != 'edit']
            return urlunsplit(('', '', parts.path, urlencode(kept), ''))
    return default or url_for('dept_testing.assets')


def _batch_case_ids():
    """批量操作用例范围：勾选行，或「全选当前筛选结果」。

    v17.9.37.0：全选不再只取前 200 条——那会让人以为删光了、其实还剩一大半。
    现在按 500 条一页把筛选命中的 id 全部取回来（上限 5000，超过就在提示里说清楚）。
    """
    if (request.form.get('select_all') or '') == '1':
        keyword, product, module_id, demand, case_type, test_env, completeness = _asset_filters(request.form)
        stats = D.library_case_stats(product_code=product, module_id=module_id, keyword=keyword,
                                     include_disabled=True, demand_filter=demand,
                                     case_type=case_type, test_env=test_env)
        if completeness == 'missing':
            requested = stats['missing']
        elif completeness == 'complete':
            requested = max(0, stats['total'] - stats['missing'])
        elif completeness == 'skeleton':
            requested = stats['skeleton']
        else:
            requested = stats['total']
        cap = 5000
        page_size = 500
        ids = []
        offset = 0
        while offset < min(requested, cap):
            chunk = _asset_rows(keyword, product, module_id, demand, case_type, test_env,
                                completeness=completeness, limit=page_size, offset=offset)
            if not chunk:
                break
            ids.extend(int(r['id']) for r in chunk)
            offset += page_size
        return ids[:cap], True, requested
    ids = request.form.getlist('ids')
    return ids, False, len(ids)


@blueprint.route('/assets')
def assets():
    keyword, product, module_id, demand, case_type, test_env, completeness = _asset_filters()
    stats = D.library_case_stats(product_code=product, module_id=module_id, keyword=keyword,
                                 include_disabled=True, demand_filter=demand,
                                 case_type=case_type, test_env=test_env)
    missing_count = stats['missing']
    skeleton_count = stats['skeleton']
    if completeness == 'missing':
        total = stats['missing']
    elif completeness == 'complete':
        total = max(0, stats['total'] - stats['missing'])
    elif completeness == 'skeleton':
        total = stats['skeleton']
    else:
        total = stats['total']
    try:
        page_no = max(1, _as_int(request.args.get('page') or 1, 1))
    except (TypeError, ValueError):
        page_no = 1
    per_page = 25
    pages = max(1, (total + per_page - 1) // per_page)
    page_no = min(page_no, pages)
    page_rows = _asset_rows(keyword, product, module_id, demand, case_type, test_env,
                            completeness=completeness, limit=per_page,
                            offset=(page_no - 1) * per_page)
    edit_id = _as_int(request.args.get('edit') or 0)
    edit = D.case_by_id(edit_id) if edit_id else None
    # 管理员可代维挂需求用例；普通用户仍按原口径去需求工单维护。
    if edit and not D.can_edit_library():
        edit = None
    products = [x.get('product_code') for x in D.q(
        'SELECT DISTINCT product_code FROM %s WHERE campaign_id=0 AND COALESCE(product_code,"")<>"" '
        'ORDER BY product_code' % D.t('qt_cases'))]
    try:
        vcon = D.get_plugin_db('version_plan')
        for x in vcon.execute('SELECT code FROM version_plan_products ORDER BY code').fetchall():
            code = x['code'] if not isinstance(x, dict) else x.get('code')
            if code and code not in products:
                products.append(code)
        vcon.close()
    except Exception:
        pass
    modules = D.module_list(product_code='' if product == '__blank__' else product, include_disabled=True)
    requirements = D.q(
        'SELECT id, code, title, demand_no, demand_id FROM %s '
        'WHERE campaign_id=0 AND deleted_at IS NULL AND (COALESCE(demand_no,"")<>"" OR COALESCE(code,"")<>"") '
        'ORDER BY id DESC' % D.t('qt_requirements'))
    return render_template('qt_lean_assets.html', **_ctx(
        page='assets', cases=page_rows, total=total, page_no=page_no, pages=pages,
        per_page=per_page, keyword=keyword, product=product, module_id=module_id, demand=demand,
        case_type=case_type, test_env=test_env, completeness=completeness,
        missing_count=missing_count, skeleton_count=skeleton_count,
        edit=edit, products=products, modules=modules, requirements=requirements,
        case_types=D.case_type_options(), test_envs=D.test_env_options(),
        design_methods=D.design_method_options(), library_editable=D.can_edit_library()))


@blueprint.route('/assets/template.xlsx')
def asset_template():
    # 模板样例必须用系统里真实存在的产品代码，否则照着模板填也会导不进来。
    first_product = ''
    try:
        rows = D.q('SELECT code FROM version_plan_products ORDER BY code')
        first_product = (rows[0].get('code') or '') if rows else ''
    except Exception:
        first_product = ''
    if not first_product:
        try:
            rows = D.q('SELECT DISTINCT product_code FROM %s WHERE COALESCE(product_code,"")<>"" '
                       'ORDER BY product_code' % D.t('qt_cases'))
            first_product = (rows[0].get('product_code') or '') if rows else ''
        except Exception:
            first_product = ''
    sample = ['', '示例：断电后重连成功', first_product or '请填写产品代码', '', '中', '手动', '内场',
              '设备已升级到上一版本', '断开网络后等待 60 秒', '设备自动重连且业务恢复', '', '启用']
    data = qt_excel.build_sheet(qt_excel.LIBRARY_COLUMNS, [sample], '用例导入模板')
    return send_file(io.BytesIO(data), as_attachment=True,
                     download_name='用例库导入模板.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@blueprint.route('/assets/export.xlsx')
def asset_export():
    keyword, product, module_id, demand, case_type, test_env, completeness = _asset_filters()
    rows = _asset_rows(keyword, product, module_id, demand, case_type, test_env,
                       completeness=completeness)
    data = []
    for c in rows:
        data.append([
            c.get('code') or '',
            c.get('title') or '',
            c.get('product_code') or '',
            (c.get('demand_no_show') or '') + ((' · ' + c.get('demand_title')) if c.get('demand_title') else ''),
            c.get('priority') or '',
            c.get('case_type') or '',
            c.get('test_env') or '',
            c.get('precondition') or '',
            c.get('steps') or '',
            c.get('expected') or '',
            c.get('maintainer') or '',
            '启用' if (c.get('status') or 'active') == 'active' else '停用',
        ])
    out = qt_excel.build_sheet(qt_excel.LIBRARY_COLUMNS, data, '用例库')
    return send_file(io.BytesIO(out), as_attachment=True,
                     download_name='用例库_%s.xlsx' % datetime.now().strftime('%Y%m%d_%H%M'),
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


def _import_one(item, stats):
    title = (item.get('title') or '').strip()
    code = (item.get('code') or '').strip()
    product = (item.get('product_code') or '').strip()
    module_name = (item.get('module') or '').strip()
    priority = (item.get('priority') or '').strip() or '中'
    case_type = (item.get('case_type') or '').strip()
    test_env = (item.get('test_env') or '').strip()
    status_raw = (item.get('status') or '').strip()
    status = None
    if status_raw:
        status = 'disabled' if status_raw in ('停用', 'disabled') else 'active'
    row = None
    if code:
        row = D.one('SELECT * FROM %s WHERE campaign_id=0 AND deleted_at IS NULL AND code=? ORDER BY id LIMIT 1'
                    % D.t('qt_cases'), (code,))
    if not row and title:
        mid = 0
        if module_name:
            mr = D.module_by_name(module_name)
            mid = int(mr['id']) if mr else 0
        candidates = D.library_cases(product_code=product, module_id=mid, keyword=title, include_disabled=True)
        row = next((x for x in candidates if (x.get('title') or '').strip() == title), None)
    if row and (int(row.get('requirement_id') or 0) > 0 or (row.get('demand_no') or '').strip()):
        stats['skip'] += 1
        stats['errors'].append('%s：需求用例只读，请到需求工单修改' % (code or title))
        return
    if row:
        has_exec = D.one('SELECT id FROM %s WHERE case_id=? LIMIT 1' % D.t('qt_executions'), (int(row['id']),))
        if has_exec:
            stats['skip'] += 1
            stats['errors'].append('%s：已有执行记录，导入跳过' % (code or title))
            return
    if row:
        # 更新：空值不覆盖，[清空] 显式清空。
        old = row
        def keep(key, default=''):
            v = (item.get(key) or '').strip()
            if v == '[清空]':
                return ''
            return v or (old.get(key) or default)
        module_id = int(old.get('module_id') or 0)
        module = old.get('module') or ''
        if module_name:
            mr = D.module_by_name(module_name)
            if mr and (mr.get('status') or 'active') == 'active':
                module_id, module = int(mr['id']), mr['name']
            else:
                # 模块字典没有登记也允许保留自由文本；不再因为模块未启用整行失败。
                module_id, module = 0, module_name
        D.run('UPDATE %s SET title=?, priority=?, case_type=?, test_env=?, design_method=?, precondition=?, '
              'steps=?, expected=?, product_code=?, module=?, module_id=?, maintainer=?, status=?, updated_at=? '
              'WHERE id=?' % D.t('qt_cases'),
              (keep('title'), keep('priority', '中'), keep('case_type'), keep('test_env'),
               keep('design_method'), keep('precondition'), keep('steps'), keep('expected'),
               keep('product_code'), module, module_id, keep('maintainer'),
               (status or old.get('status') or 'active'), _now(), int(row['id'])))
        D.refresh_case_hash(int(row['id']))
        stats['update'] += 1
        return
    # 新增：公共库允许先只填标题，分类/环境/步骤/预期都可以后补。
    # 关联需求列在公共库导入时只作为来源信息，不建立需求关联，也不阻断导入。
    module_id, module = 0, '未分模块'
    if module_name:
        mr = D.module_by_name(module_name)
        if mr and (mr.get('status') or 'active') == 'active':
            module_id, module = int(mr['id']), mr['name']
        else:
            module = module_name
    new_code = code or D.next_code('case')
    cid = D.run('INSERT INTO %s(campaign_id, code, ref_code, title, priority, case_type, test_env, '
                'precondition, steps, expected, design_method, case_kind, product_code, module, module_id, '
                'maintainer, status, origin, design_status, created_at, updated_at) '
                'VALUES (0,?,?,?,?,?,?,?,?,?,?,"library",?,?,?,?,?,"import","draft",?,?)' % D.t('qt_cases'),
                (new_code, (item.get('ref_code') or '').strip(), title, priority, case_type, test_env,
                 (item.get('precondition') or '').strip(), (item.get('steps') or '').strip(),
                 (item.get('expected') or '').strip(), (item.get('design_method') or '').strip(),
                 product, module, module_id, (item.get('maintainer') or '').strip() or D.my_name(),
                 (status or 'active'), _now(), _now()))
    D.refresh_case_hash(int(cid))
    stats['create'] += 1


@blueprint.route('/assets/import', methods=['POST'])
def asset_import():
    if not D.can_edit_library():
        flash('只有被授权的用例库维护人可以导入用例', 'error')
        return redirect(url_for('dept_testing.assets'))
    f = request.files.get('file')
    if not f or not f.filename:
        flash('请选择 Excel 文件', 'error')
        return redirect(url_for('dept_testing.assets'))
    data = f.read()
    if len(data) > 10 * 1024 * 1024:
        flash('文件超过 10MB，请拆分后导入', 'error')
        return redirect(url_for('dept_testing.assets'))
    try:
        items = qt_excel.parse_test_cases(data)
    except Exception as exc:
        flash('Excel 解析失败：%s' % exc, 'error')
        return redirect(url_for('dept_testing.assets'))
    stats = {'row': 0, 'create': 0, 'update': 0, 'skip': 0, 'error': 0, 'errors': []}
    for item in items:
        stats['row'] += 1
        try:
            _import_one(item, stats)
        except Exception as exc:
            stats['error'] += 1
            stats['errors'].append('第 %d 行：%s' % (stats['row'] + 1, exc))
    msg = '导入完成：新增 %d，更新 %d，跳过 %d，错误 %d' % (
        stats['create'], stats['update'], stats['skip'], stats['error'])
    D.audit_library('case', 0, 'bulk_import', after=stats, reason='用例库Excel导入')
    flash(msg, 'success' if not stats['error'] else 'error')
    if stats['errors']:
        flash('；'.join(stats['errors'][:6]), 'error')
    return redirect(url_for('dept_testing.assets'))


@blueprint.route('/assets/case/save', methods=['POST'])
def asset_baseline_save():
    if not D.can_edit_library():
        flash('只有被授权的用例库维护人可以维护用例', 'error')
        return redirect(url_for('dept_testing.assets'))
    case_id = _as_int(request.form.get('case_id') or 0)
    manager = D.can_edit_library()
    before = D.case_by_id(case_id) if case_id else None
    linked = bool(before and (int(before.get('requirement_id') or 0) > 0 or (before.get('demand_no') or '').strip()))
    cid, msg = test_assets.save_library_case(request.form, case_id, D.my_name(), admin=manager)
    if msg:
        flash(msg, 'error')
    else:
        after = D.case_by_id(int(cid)) if cid else None
        D.audit_library('case', int(cid or 0), 'update' if case_id else 'create',
                        before=before, after=after, reason='用例库编辑' if case_id else '用例库新增')
        if manager and linked:
            from plugin_system import log_operation
            log_operation('dept_testing', 'library_case_edit',
                          '用例库维护人编辑需求用例 #%s %s（%s）' % (cid, before.get('code') or '', before.get('demand_no') or ''),
                          operator=D.my_name())
            flash('用例已保存：%s（已记录操作日志）' % cid, 'warning')
        else:
            flash('用例已保存：%s' % cid, 'success')
    return redirect(_asset_back())


@blueprint.route('/assets/case/<int:case_id>/toggle', methods=['POST'])
def asset_baseline_toggle(case_id):
    if not D.can_edit_library():
        flash('只有被授权的用例库维护人可以操作用例', 'error')
        return redirect(url_for('dept_testing.assets'))
    manager = D.can_edit_library()
    before = D.case_by_id(case_id)
    linked = bool(before and (int(before.get('requirement_id') or 0) > 0 or (before.get('demand_no') or '').strip()))
    ok, msg = test_assets.toggle_library_case(case_id, D.my_name(), admin=manager)
    if ok:
        D.audit_library('case', case_id, 'toggle', before=before, after=D.case_by_id(case_id),
                        reason='用例启停切换')
    if ok and manager and linked:
        from plugin_system import log_operation
        log_operation('dept_testing', 'library_case_toggle',
                      '用例库维护人切换需求用例 #%s %s（%s）启停' % (case_id, before.get('code') or '', before.get('demand_no') or ''),
                      operator=D.my_name())
    flash(msg or '已切换启停状态', 'success' if ok else 'error')
    return redirect(_asset_back())


@blueprint.route('/assets/case/<int:case_id>/copy', methods=['POST'])
def asset_baseline_copy(case_id):
    if not D.can_edit_library():
        flash('只有被授权的用例库维护人可以复制用例', 'error')
        return redirect(url_for('dept_testing.assets'))
    row = D.case_by_id(case_id)
    if not row:
        flash('用例不存在', 'error')
        return redirect(url_for('dept_testing.assets'))
    new_code = D.next_code('case')
    new_id = D.run('''INSERT INTO %s(campaign_id, code, ref_code, title, requirement_id, point_id, priority,
        case_type, test_env, precondition, steps, expected, design_method, case_kind, product_code, module,
        module_id, maintainer, status, origin, design_status, review_status, created_at, updated_at)
        SELECT 0, ?, ref_code, ?, 0, 0, priority, case_type, test_env, precondition, steps, expected,
        design_method, case_kind, product_code, module, module_id, ?, 'active', 'library', 'draft',
        'draft', ?, ? FROM %s WHERE id=?''' % (D.t('qt_cases'), D.t('qt_cases')),
        (new_code, '%s（副本）' % (row.get('title') or ''), D.my_name(), _now(), _now(), case_id))
    try:
        D.refresh_case_hash(int(new_id))
    except Exception:
        pass
    D.audit_library('case', int(new_id), 'copy', before=row, after=D.case_by_id(int(new_id)),
                    reason='用例库复制')
    flash('已复制为 %s（公共用例，不带走原需求关联）' % new_code, 'success')
    return redirect(_asset_back())


@blueprint.route('/assets/case/<int:case_id>/delete', methods=['POST'])
def asset_baseline_delete(case_id):
    if not D.can_edit_library():
        flash('只有被授权的用例库维护人可以删除用例', 'error')
        return redirect(_asset_back())
    row = D.case_by_id(case_id)
    manager = D.can_edit_library()
    ok, msg = test_assets.delete_library_case(case_id, D.my_name(), admin=manager)
    if ok:
        D.audit_library('case', case_id, 'delete', before=row, after=D.case_by_id(case_id),
                        reason='用例库删除')
        from plugin_system import log_operation
        log_operation('dept_testing', 'library_case_delete',
                      '用例库维护人删除用例 #%s %s（%s）' % (case_id, (row or {}).get('code') or '', (row or {}).get('demand_no') or ''),
                      operator=D.my_name())
        flash('用例已删除（已保留历史记录，操作已记日志）', 'warning')
    else:
        flash(msg, 'error')
    return redirect(_asset_back())


@blueprint.route('/assets/cases/batch-delete', methods=['POST'])
def asset_cases_batch_delete():
    """批量删除用例：勾选行或当前筛选前 200 条；软删除，可在回收站恢复。"""
    manager = D.can_edit_library()
    if not manager:
        flash('只有被授权的用例库维护人可以删除用例', 'error')
        return redirect(_asset_back())
    ids, all_mode, requested = _batch_case_ids()
    result, msg = test_assets.delete_library_cases(ids, D.my_name(), admin=manager)
    if msg:
        flash(msg, 'error')
        return redirect(_asset_back())
    if result['deleted']:
        D.audit_library('case_batch', 0, 'batch_delete', before=result['rows'], after=None,
                        reason='用例库批量删除 %d 条用例（其中已挂需求 %d 条）'
                               % (result['deleted'], result['linked_deleted']))
        from plugin_system import log_operation
        log_operation('dept_testing', 'library_case_batch_delete',
                      '用例库批量删除 %d 条用例（已挂需求 %d 条），跳过 %d 条'
                      % (result['deleted'], result['linked_deleted'], result['skipped']),
                      operator=D.my_name())
    parts = []
    if result['deleted']:
        parts.append('已删除 %d 条%s' % (result['deleted'],
                                          '（其中已挂需求 %d 条）' % result['linked_deleted']
                                          if result['linked_deleted'] else ''))
    if result['skipped']:
        other = max(0, result['skipped'] - result['locked_skipped'])
        skip_bits = []
        if result['locked_skipped']:
            skip_bits.append('锁定 %d 条' % result['locked_skipped'])
        if other:
            skip_bits.append('已删除/不存在 %d 条' % other)
        parts.append('跳过 %d 条（%s）' % (result['skipped'], '、'.join(skip_bits) or '不可删除'))
    if all_mode:
        parts.append('当前筛选共 %d 条，本次处理 %d 条' % (requested, len(ids)))
        if requested > len(ids):
            parts.append('（单次上限 5000 条，剩下的请缩小筛选范围再处理）')
    parts.append('可在回收站恢复，历史执行记录保留')
    flash('；'.join(parts), 'warning' if result['skipped'] else 'success')
    return redirect(_asset_back())


@blueprint.route('/assets/cases/batch-link', methods=['POST'])
def asset_cases_batch_link():
    """批量关联需求：只做未挂 -> 挂；已挂/锁定跳过，不换绑。"""
    if not D.can_edit_library():
        flash('只有被授权的用例库维护人可以关联需求', 'error')
        return redirect(_asset_back())
    rid = _as_int(request.form.get('requirement_id') or 0)
    if not rid:
        flash('请选择要关联的需求', 'error')
        return redirect(_asset_back())
    ids, all_mode, requested = _batch_case_ids()
    result, msg = test_assets.link_library_cases(ids, rid, D.my_name())
    if msg:
        flash(msg, 'error')
        return redirect(_asset_back())
    req = result.get('requirement') or {}
    demand_no = str(req.get('demand_no') or req.get('code') or ('需求 #%s' % rid)).strip()
    if result['linked']:
        D.audit_library('case_batch', 0, 'batch_link', before=result['rows'],
                        after={'requirement_id': rid, 'demand_no': demand_no,
                               'linked': result['linked']},
                        reason='用例库批量关联需求 %s，关联 %d 条' % (demand_no, result['linked']))
        from plugin_system import log_operation
        log_operation('dept_testing', 'library_case_batch_link',
                      '用例库批量关联需求 %s，关联 %d 条，跳过 %d 条'
                      % (demand_no, result['linked'], result['skipped_linked'] + result['skipped_locked'] + result['skipped_other']),
                      operator=D.my_name())
    skipped = result['skipped_linked'] + result['skipped_locked'] + result['skipped_other']
    bits = []
    if result['skipped_linked']:
        bits.append('已挂需求 %d 条' % result['skipped_linked'])
    if result['skipped_locked']:
        bits.append('锁定 %d 条' % result['skipped_locked'])
    if result['skipped_other']:
        bits.append('已删除/不存在 %d 条' % result['skipped_other'])
    msg = '已关联 %d 条到需求 %s' % (result['linked'], demand_no)
    if skipped:
        msg += '；跳过 %d 条（%s）' % (skipped, '、'.join(bits))
    if all_mode:
        msg += '；当前筛选共 %d 条，本次处理 %d 条' % (requested, len(ids))
        if requested > len(ids):
            msg += '（单次上限 5000 条，剩下的请缩小筛选范围再处理）'
    flash(msg, 'warning' if skipped else 'success')
    return redirect(_asset_back())
