# -*- coding: utf-8 -*-
"""需求工单插件 · 路由

设计口径（v16 架构改造后）：
1. 需求工单是需求泳道唯一主干对象；评审通过时生成工单号 DO-YYYYMMDD-NNN。
2. 按事定人：节点只记「当前负责人」，牵头方向/开发方向只作字典，不构成权限组。
3. 状态机严格按流程图走，每一步都留时间线；不设「永远走不到」的状态。
4. 状态变更向审批引擎上报（wf.emit_state_change），平台可在审批中心按条件配审批链；
   上报失败不影响业务落地，只写 warning。
5. 质量测试不再内嵌：本插件止于「发起转测」，转测之后由外部质量系统承接。
"""
import csv
import io
import os
import json
import re
import sqlite3
from datetime import date, datetime

from flask import (Response, abort, flash, redirect, render_template,
                   request, session, url_for)

from plugin_system import create_plugin_table, get_db, log_operation

from plugins.base import make_blueprint

blueprint = make_blueprint('demand_order', __name__, url_prefix='/demand_orders')

PID = 'demand_order'
L_ORDERS = 'demand_order_orders'
L_SCHEMES = 'demand_order_schemes'
L_TIMELINE = 'demand_order_timeline'
L_TRANSFERS = 'demand_order_transfers'

SOURCES = ['系统建设需求', '应用投需求', '市场客户需求', '内部改进', '其他']
PRIORITIES = ['紧急', '高', '中', '低']
DEMAND_TYPES = ['新功能', '功能变更', '缺陷修复', '性能优化', '定制化', '文档/工具', '其他']
REVIEW_MODES = [('普通需求', '调度会集中评审'), ('紧急需求', '项目组临时组会')]
REVIEW_MODE_MAP = dict(REVIEW_MODES)
LEVELS = [('L1', 'L1 模块内', '资源组自决议'),
          ('L2', 'L2 团队内', '项目组自决议'),
          ('L3', 'L3 项目组', '组织专项会议')]
LEVEL_MAP = {k: (label, decider) for k, label, decider in LEVELS}

# 状态机：流程图上的节点名，一步都不多
STATUS_NEW = '待评审'
STATUS_FLOW = ['待评审', '待方案锁定', '方案已锁定', '任务分解中', '开发中',
               '自测完成', '上库审查', '已构建', '冒烟通过', '待转测',
               '转测中', '转测通过', '已入库', '已出库']
STATUS_CLOSED = '已关闭'
ACTIVE_STATUSES = STATUS_FLOW[:10]

# 每一步推进动作：key → (按钮名, 目标状态, 允许的角色/负责人约束)
ADVANCE = {
    'decompose': ('任务已分解', '任务分解中'),
    'start_dev': ('开始开发', '开发中'),
    'self_test': ('开发完成，进入自测', '自测完成'),
    'code_review': ('提交代码上库审查', '上库审查'),
    'build': ('审查通过，开始构建', '已构建'),
    'smoke': ('冒烟通过', '冒烟通过'),
    'ready_test': ('发起转测', '待转测'),
}
# 状态 → 可执行的下一步
NEXT_ACTION = {
    '方案已锁定': 'decompose',
    '任务分解中': 'start_dev',
    '开发中': 'self_test',
    '自测完成': 'code_review',
    '上库审查': 'build',
    '已构建': 'smoke',
    '冒烟通过': 'ready_test',
}

DDL = [
    (L_ORDERS, '''CREATE TABLE IF NOT EXISTS demand_order_orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        no TEXT DEFAULT '',
        title TEXT NOT NULL,
        source TEXT DEFAULT '',
        source_ref TEXT DEFAULT '',
        product_code TEXT DEFAULT '',
        customer_name TEXT DEFAULT '',
        demand_type TEXT DEFAULT '',
        priority TEXT DEFAULT '中',
        description TEXT DEFAULT '',
        acceptance TEXT DEFAULT '',
        proposer TEXT DEFAULT '',
        raised_at TEXT DEFAULT '',
        expected_date TEXT DEFAULT '',
        review_mode TEXT DEFAULT '',
        review_result TEXT DEFAULT 'pending',
        review_note TEXT DEFAULT '',
        reviewed_by TEXT DEFAULT '',
        reviewed_at TEXT DEFAULT '',
        owner TEXT DEFAULT '',
        lead_group TEXT DEFAULT '',
        dev_group TEXT DEFAULT '',
        dev_owner TEXT DEFAULT '',
        complete_date TEXT DEFAULT '',
        version_no TEXT DEFAULT '',
        level TEXT DEFAULT '',
        level_source TEXT DEFAULT '',
        status TEXT DEFAULT '待评审',
        wbs_project_id INTEGER DEFAULT 0,
        wbs_project_name TEXT DEFAULT '',
        build_no TEXT DEFAULT '',
        dev_note TEXT DEFAULT '',
        self_test_note TEXT DEFAULT '',
        self_test_at TEXT DEFAULT '',
        code_review_note TEXT DEFAULT '',
        code_review_at TEXT DEFAULT '',
        build_at TEXT DEFAULT '',
        smoke_note TEXT DEFAULT '',
        smoke_at TEXT DEFAULT '',
        ready_test_at TEXT DEFAULT '',
        close_reason TEXT DEFAULT '',
        created_by TEXT DEFAULT '',
        created_at TEXT,
        updated_at TEXT)'''),
    (L_SCHEMES, '''CREATE TABLE IF NOT EXISTS demand_order_schemes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id INTEGER NOT NULL,
        level TEXT DEFAULT '',
        decider TEXT DEFAULT '',
        dev_plan TEXT DEFAULT '',
        change_scope TEXT DEFAULT '',
        self_test_points TEXT DEFAULT '',
        qa_test_points TEXT DEFAULT '',
        scheme_output_date TEXT DEFAULT '',
        dev_done_date TEXT DEFAULT '',
        test_date TEXT DEFAULT '',
        note TEXT DEFAULT '',
        is_current INTEGER DEFAULT 1,
        locked_by TEXT DEFAULT '',
        locked_at TEXT)'''),
    (L_TRANSFERS, '''CREATE TABLE IF NOT EXISTS demand_order_transfers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id INTEGER NOT NULL UNIQUE,
        campaign_id INTEGER DEFAULT 0,
        round_id INTEGER DEFAULT 0,
        campaign_name TEXT DEFAULT '',
        req_item_id INTEGER DEFAULT 0,
        point_count INTEGER DEFAULT 0,
        last_stage INTEGER DEFAULT 0,
        last_status TEXT DEFAULT '',
        last_pass_rate TEXT DEFAULT '',
        last_exec TEXT DEFAULT '',
        last_conclusion TEXT DEFAULT '',
        last_sync_at TEXT DEFAULT '',
        pushed_by TEXT DEFAULT '',
        created_at TEXT)'''),
    (L_TIMELINE, '''CREATE TABLE IF NOT EXISTS demand_order_timeline (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id INTEGER NOT NULL,
        action TEXT DEFAULT '',
        detail TEXT DEFAULT '',
        operator TEXT DEFAULT '',
        created_at TEXT)'''),
]

_T = {}


# ---------------------------------------------------------------- 基础工具
def _now():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _today():
    return date.today().strftime('%Y-%m-%d')


def _ensure_tables():
    for logical, ddl in DDL:
        if logical in _T:
            continue
        _T[logical] = create_plugin_table(PID, logical, ddl)


def ensure_schema():
    """供平台启动自愈调用；幂等。"""
    _ensure_tables()


def _t(logical):
    if logical not in _T:
        _ensure_tables()
    return _T.get(logical, logical)


def _me():
    return session.get('username') or ''


def _my_name():
    return session.get('user_name') or _me()


def _is_admin():
    return session.get('user_role') in ('admin', 'platform_admin') or \
        session.get('role') in ('admin', 'platform_admin')


def _users():
    try:
        db = get_db()
        rows = db.execute("SELECT username, display_name, role FROM users "
                          "WHERE is_active=1 AND COALESCE(deleted,0)=0 ORDER BY username").fetchall()
        return [{'username': r['username'] or '', 'display_name': r['display_name'] or '',
                 'role': r['role'] or 'user'} for r in rows]
    except Exception:
        return []


def _display_name(username):
    for u in _users():
        if u['username'] == (username or ''):
            return u['display_name'] or u['username']
    return username or ''


def _same_user(a, b):
    """账号/显示名混用时也能对上（历史数据里负责人可能存的是姓名）。"""
    if not a or not b:
        return False
    a, b = str(a).strip(), str(b).strip()
    if a == b:
        return True
    return _display_name(a) == b or _display_name(b) == a


def _can_edit(row):
    """编辑权：创建人、牵头人、开发负责人、管理员；关闭后只有管理员能改。"""
    if not row:
        return False
    if row['status'] == STATUS_CLOSED:
        return _is_admin()
    if _is_admin():
        return True
    me = _me()
    keys = row.keys() if hasattr(row, 'keys') else ()
    return any(_same_user(me, row[k]) for k in ('created_by', 'owner', 'dev_owner') if k in keys)


def _can_review(row):
    return _is_admin() or _same_user(_me(), row['owner']) or _same_user(_me(), row['created_by'])


def _tl(order_id, action, detail='', operator=None):
    db = get_db()
    db.execute('INSERT INTO %s (order_id, action, detail, operator, created_at) VALUES (?,?,?,?,?)'
               % _t(L_TIMELINE), (order_id, action, detail, operator or _my_name(), _now()))
    db.commit()


def _touch(order_id):
    get_db().execute('UPDATE %s SET updated_at=? WHERE id=?' % _t(L_ORDERS), (_now(), order_id))
    get_db().commit()


def _wf(event_key, **kw):
    """向审批引擎上报状态变更；失败只记日志，不能把业务操作带崩。

    注意：本插件是独立库（data/demand_order.db），而流程引擎的 wf_* 表在主库，
    这里必须用主库连接上报，不能直接传 get_db()（那是插件自己的库，没 wf_* 表）。
    """
    con = None
    try:
        import sqlite3
        import workflow_engine as wf
        from flask import current_app
        con = sqlite3.connect(current_app.config['DATABASE'], timeout=5.0)
        con.row_factory = sqlite3.Row
        wf.init_tables(con)
        wf.emit_state_change(con, PID, event_key,
                             business_key=str(kw.get('business_key') or ''),
                             title=str(kw.get('title') or ''),
                             context=kw.get('context') or {},
                             record_type='demand_order',
                             record_id=str(kw.get('record_id') or ''),
                             initiator_name=_my_name())
    except Exception as e:
        try:
            from flask import current_app
            current_app.logger.warning('demand_order 上报 %s 失败：%s', event_key, e)
        except Exception:
            pass
    finally:
        try:
            if con is not None:
                con.close()
        except Exception:
            pass


def _wf_gate(action_key, row, event_key):
    """发起受控动作前的审批门禁检查（与插件内的评审并行，不强制先后）。

    语义（按用户口径）：
      - 已配规则且审批实例还没走完 → 拦住，提示卡在哪个节点；
      - 审批实例已完成 → 放行，并拿到一次性放行条；
      - 没配规则、也没有审批实例 → 放行：流程节点本身走通即视为评审无意见；
      - 驳回/退回/撤回 → 拦住，要求改后重新发起。
    返回 (allowed: bool, reason: str, token: str)
    """
    con = None
    try:
        import sqlite3
        import workflow_engine as wf
        from flask import current_app
        con = sqlite3.connect(current_app.config['DATABASE'], timeout=5.0)
        con.row_factory = sqlite3.Row
        wf.init_tables(con)
        res = wf.gate_check(con, PID, action_key,
                            event_key=event_key, record_type='demand_order',
                            record_id=str(row['id']), business_key=str(row['no'] or ''),
                            ttl_minutes=30, issued_by_name=_my_name())
        code = str(res.get('code') or '')
        if code == 'allowed':
            return True, str(res.get('reason') or '审批已通过'), str(res.get('token') or '')
        if code == 'no_instance':
            # 没配审批规则：评审与流程并行，节点走通即视为无意见
            return True, '未配置审批，按流程节点放行', ''
        return False, str(res.get('reason') or ('审批状态：%s' % code)), ''
    except Exception as e:
        # 引擎不可用时不能把业务锁死；记录后放行
        try:
            from flask import current_app
            current_app.logger.warning('demand_order 门禁检查失败，按放行处理：%s', e)
        except Exception:
            pass
        return True, '门禁不可用，按放行处理', ''
    finally:
        try:
            if con is not None:
                con.close()
        except Exception:
            pass


def _wf_gate_consume(token, ok, detail=''):
    if not token:
        return
    con = None
    try:
        import sqlite3
        import workflow_engine as wf
        from flask import current_app
        con = sqlite3.connect(current_app.config['DATABASE'], timeout=5.0)
        con.row_factory = sqlite3.Row
        wf.init_tables(con)
        wf.gate_consume(con, token, result='succeeded' if ok else 'failed',
                        detail=detail, operator_name=_my_name())
    except Exception:
        pass
    finally:
        try:
            if con is not None:
                con.close()
        except Exception:
            pass


def _next_no():
    """DO-YYYYMMDD-NNN，同日流水。"""
    prefix = 'DO-%s-' % datetime.now().strftime('%Y%m%d')
    row = get_db().execute("SELECT no FROM %s WHERE no LIKE ? ORDER BY no DESC LIMIT 1"
                           % _t(L_ORDERS), (prefix + '%',)).fetchone()
    n = 1
    if row and row['no']:
        try:
            n = int(str(row['no']).split('-')[-1]) + 1
        except Exception:
            n = 1
    return '%s%03d' % (prefix, n)


def _get(order_id):
    row = get_db().execute('SELECT * FROM %s WHERE id=?' % _t(L_ORDERS), (order_id,)).fetchone()
    if not row:
        abort(404)
    return row


def _current_scheme(order_id):
    return get_db().execute('SELECT * FROM %s WHERE order_id=? AND is_current=1 ORDER BY id DESC LIMIT 1'
                            % _t(L_SCHEMES), (order_id,)).fetchone()


def _timeline(order_id):
    return get_db().execute('SELECT * FROM %s WHERE order_id=? ORDER BY id DESC' % _t(L_TIMELINE),
                            (order_id,)).fetchall()


def _form(name, default=''):
    return (request.form.get(name) or default).strip()


def _int(name, default=0):
    try:
        return int(request.form.get(name) or default)
    except Exception:
        return default


# ---------------------------------------------------------------- 列表 / 登记
@blueprint.route('/', strict_slashes=False)
def index():
    db = get_db()
    _ensure_tables()
    status = (request.args.get('status') or '').strip()
    q = (request.args.get('q') or '').strip()
    mine = (request.args.get('mine') or '') == '1'
    page = max(1, request.args.get('page', type=int) or 1)
    size = 15

    where, args = [], []
    if status == 'active':
        where.append('status IN (%s)' % ','.join("'%s'" % s for s in ACTIVE_STATUSES))
    elif status == STATUS_CLOSED:
        where.append('status=?')
        args.append(STATUS_CLOSED)
    elif status:
        where.append('status=?')
        args.append(status)
    if q:
        where.append('(title LIKE ? OR no LIKE ? OR customer_name LIKE ? OR description LIKE ?)')
        args.extend(['%%%s%%' % q] * 4)
    if mine:
        aliases = [x for x in {_me(), _my_name(), _display_name(_me())} if x]
        where.append('(owner IN (?%s) OR dev_owner IN (?%s) OR created_by IN (?%s))'
                     % (',?' * (len(aliases) - 1), ',?' * (len(aliases) - 1), ',?' * (len(aliases) - 1)))
        args.extend(aliases * 3)
    sql = 'SELECT * FROM %s' % _t(L_ORDERS)
    if where:
        sql += ' WHERE ' + ' AND '.join(where)
    total = db.execute(sql.replace('SELECT *', 'SELECT COUNT(*) c'), tuple(args)).fetchone()['c']
    rows = db.execute(sql + ' ORDER BY CASE status WHEN ? THEN 0 ELSE 1 END, id DESC LIMIT ? OFFSET ?',
                      tuple(args) + (STATUS_CLOSED, size, (page - 1) * size)).fetchall()

    stats = {
        'total': db.execute('SELECT COUNT(*) c FROM %s' % _t(L_ORDERS)).fetchone()['c'],
        'active': db.execute("SELECT COUNT(*) c FROM %s WHERE status NOT IN ('%s')"
                             % (_t(L_ORDERS), STATUS_CLOSED)).fetchone()['c'],
        'pending_review': db.execute("SELECT COUNT(*) c FROM %s WHERE status='待评审'"
                                     % _t(L_ORDERS)).fetchone()['c'],
        'waiting_test': db.execute("SELECT COUNT(*) c FROM %s WHERE status='待转测'"
                                   % _t(L_ORDERS)).fetchone()['c'],
        'closed': db.execute("SELECT COUNT(*) c FROM %s WHERE status='%s'"
                             % (_t(L_ORDERS), STATUS_CLOSED)).fetchone()['c'],
    }
    return render_template('do_list.html', rows=rows, stats=stats, status=status, q=q, mine=mine,
                           page=page, size=size, total=total, pages=max(1, (total + size - 1) // size),
                           statuses=STATUS_FLOW, PRIORITIES=PRIORITIES, LEVEL_MAP=LEVEL_MAP)


@blueprint.route('/new', methods=['GET', 'POST'])
def new():
    _ensure_tables()
    if request.method == 'POST':
        title = _form('title')
        if not title:
            flash('需求标题不能为空', 'error')
            return render_template('do_form.html', row=None, SOURCES=SOURCES, PRIORITIES=PRIORITIES,
                                   DEMAND_TYPES=DEMAND_TYPES, REVIEW_MODES=REVIEW_MODES, data=request.form)
        db = get_db()
        cur = db.execute(
            'INSERT INTO %s (title, source, source_ref, product_code, customer_name, demand_type, priority, '
            'description, acceptance, proposer, raised_at, expected_date, review_mode, owner, lead_group, '
            'dev_group, complete_date, version_no, level, level_source, status, created_by, created_at, updated_at) '
            'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)' % _t(L_ORDERS),
            (title, _form('source'), _form('source_ref'), _form('product_code'), _form('customer_name'),
             _form('demand_type'), _form('priority', '中'), _form('description'), _form('acceptance'),
             _form('proposer') or _my_name(), _form('raised_at', _today()), _form('expected_date'),
             _form('review_mode', '普通需求'), _form('owner'), _form('lead_group'), _form('dev_group'),
             _form('complete_date'), _form('version_no'), _form('level'), _form('level_source', '登记时初判'),
             STATUS_NEW, _me(), _now(), _now()))
        oid = cur.lastrowid
        db.commit()
        _tl(oid, '登记', '创建需求「%s」，优先级 %s' % (title, _form('priority', '中')))
        log_operation('demand_order', 'register', '需求登记 #%s %s' % (oid, title), operator=_my_name())
        _wf('demand_order.registered', business_key='D%d' % oid, title=title, record_id=oid,
            context={'title': title, 'priority': _form('priority', '中'), 'source': _form('source'),
                     'product_code': _form('product_code'), 'demand_type': _form('demand_type')})
        flash('需求已登记，等待评审', 'success')
        return redirect(url_for('demand_order.detail', order_id=oid, tab='overview'))
    return render_template('do_form.html', row=None, SOURCES=SOURCES, PRIORITIES=PRIORITIES,
                           DEMAND_TYPES=DEMAND_TYPES, REVIEW_MODES=REVIEW_MODES, LEVELS=LEVELS,
                           data={})


@blueprint.route('/<int:order_id>')
def detail(order_id):
    _ensure_tables()
    row = _get(order_id)
    tab = (request.args.get('tab') or 'overview').strip()
    if tab not in ('overview', 'scheme', 'dev', 'timeline'):
        tab = 'overview'
    scheme = _current_scheme(order_id)
    return render_template('do_detail.html', row=row, tab=tab, scheme=scheme,
                           timeline=_timeline(order_id), can_edit=_can_edit(row), can_review=_can_review(row),
                           next_action=NEXT_ACTION.get(row['status']), ADVANCE=ADVANCE,
                           LEVELS=LEVELS, LEVEL_MAP=LEVEL_MAP, PRIORITIES=PRIORITIES,
                           SOURCES=SOURCES, DEMAND_TYPES=DEMAND_TYPES, REVIEW_MODES=REVIEW_MODES,
                           REVIEW_MODE_MAP=REVIEW_MODE_MAP, users=_users(), is_admin=_is_admin(),
                           STATUS_CLOSED=STATUS_CLOSED, today=_today(),
                           transfer=_transfer_of(order_id), qt_base=QT_BASE_URL,
                           can_close=(_is_admin() or _same_user(_me(), row['owner'])))


# ---------------------------------------------------------------- 编辑（分区块、分权限）
BASIC_FIELDS = ['title', 'source', 'source_ref', 'product_code', 'customer_name', 'demand_type',
                'priority', 'description', 'acceptance', 'expected_date', 'version_no']
OWNER_FIELDS = ['owner', 'lead_group', 'dev_group', 'dev_owner', 'complete_date']
DEV_FIELDS = ['build_no', 'dev_note', 'self_test_note', 'code_review_note', 'smoke_note']


@blueprint.route('/<int:order_id>/edit', methods=['POST'])
def edit(order_id):
    _ensure_tables()
    row = _get(order_id)
    if not _can_edit(row):
        flash('你没有修改这张工单的权限', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))
    section = _form('section', 'basic')
    mapping = {'basic': BASIC_FIELDS, 'owner': OWNER_FIELDS, 'dev': DEV_FIELDS}
    fields = mapping.get(section)
    if not fields:
        flash('未知的编辑区域', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))
    if section == 'basic' and not _form('title'):
        flash('需求标题不能为空', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))
    if section == 'basic' and row['status'] not in (STATUS_NEW, '待方案锁定', '方案已锁定', '任务分解中',
                                                    '开发中', '自测完成', '上库审查', '已构建', '冒烟通过') \
            and not _is_admin():
        flash('工单已进入「%s」，基本信息只有管理员能改' % row['status'], 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))

    changed = []
    for f in fields:
        if f not in request.form:
            continue
        old, new = row[f], _form(f)
        if str(old or '') != new:
            changed.append('%s：%s → %s' % (f, old or '空', new or '空'))
    sets = ', '.join('%s=?' % f for f in fields if f in request.form)
    args = [_form(f) for f in fields if f in request.form]
    if not sets:
        flash('没有需要保存的内容', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab=section if section != 'basic' else 'overview'))
    get_db().execute('UPDATE %s SET %s, updated_at=? WHERE id=?' % (_t(L_ORDERS), sets), tuple(args) + (_now(), order_id))
    get_db().commit()
    if changed:
        _tl(order_id, '修改', '；'.join(changed[:4]) + ('…' if len(changed) > 4 else ''))
    log_operation('demand_order', 'edit', '工单 #%s 修改 %s 区 %d 项' % (order_id, section, len(changed)),
                  operator=_my_name())
    flash('已保存', 'success')
    tab = {'basic': 'overview', 'owner': 'overview', 'dev': 'dev'}.get(section, 'overview')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab=tab))


# ---------------------------------------------------------------- 评审
@blueprint.route('/<int:order_id>/review', methods=['POST'])
def review(order_id):
    _ensure_tables()
    row = _get(order_id)
    if not _can_review(row):
        flash('只有牵头人或管理员可以评审这张需求', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))
    if row['status'] != STATUS_NEW:
        flash('只有「待评审」的需求可以评审，当前状态：%s' % row['status'], 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))
    result = _form('result', 'pass')
    note = _form('review_note')
    mode = _form('review_mode', row['review_mode'] or '普通需求')
    level = _form('level', row['level'])
    owner = _form('owner', row['owner'])
    db = get_db()
    if result == 'reject':
        db.execute('UPDATE %s SET status=?, review_result=?, review_note=?, review_mode=?, reviewed_by=?, '
                   'reviewed_at=?, updated_at=? WHERE id=?' % _t(L_ORDERS),
                   (STATUS_CLOSED, 'rejected', note, mode, _my_name(), _now(), _now(), order_id))
        db.commit()
        _tl(order_id, '评审驳回', note or '评审未通过，需求关闭')
        log_operation('demand_order', 'review', '需求 #%s 评审驳回' % order_id, operator=_my_name())
        flash('已驳回并关闭该需求', 'success')
        return redirect(url_for('demand_order.detail', order_id=order_id))
    no = row['no'] or _next_no()
    if not owner:
        flash('评审通过必须指定牵头人（后续方案与开发由他负责）', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='overview'))
    db.execute('UPDATE %s SET no=?, status=?, review_result=?, review_note=?, review_mode=?, level=?, '
               'owner=?, reviewed_by=?, reviewed_at=?, updated_at=? WHERE id=?' % _t(L_ORDERS),
               (no, '待方案锁定', 'passed', note, mode, level, owner, _my_name(), _now(), _now(), order_id))
    db.commit()
    _tl(order_id, '评审通过', '评审方式：%s；生成工单号 %s；牵头人 %s%s'
        % (mode, no, _display_name(owner), ('；初判方案等级 %s' % level) if level else ''))
    log_operation('demand_order', 'review', '需求 #%s 评审通过，工单 %s' % (order_id, no), operator=_my_name())
    _wf('demand_order.review.passed', business_key=no, title=row['title'], record_id=order_id,
        context={'no': no, 'title': row['title'], 'priority': row['priority'], 'review_mode': mode,
                 'level': level, 'product_code': row['product_code']})
    flash('评审通过，已生成工单 %s' % no, 'success')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='scheme'))


# ---------------------------------------------------------------- 方案锁定
@blueprint.route('/<int:order_id>/scheme', methods=['POST'])
def scheme(order_id):
    _ensure_tables()
    row = _get(order_id)
    if not _can_edit(row):
        flash('你没有权限修改这张工单的方案', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='scheme'))
    if row['status'] not in ('待方案锁定', '方案已锁定', STATUS_CLOSED) and not _is_admin():
        flash('当前状态「%s」不能修改方案' % row['status'], 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='scheme'))
    level = _form('level')
    if level and level not in LEVEL_MAP:
        flash('方案等级只能是 L1/L2/L3', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='scheme'))
    lock = _form('lock') == '1'
    if lock and not level:
        flash('锁定方案前必须选择方案等级', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='scheme'))

    db = get_db()
    data = (level, LEVEL_MAP.get(level, ('', ''))[1],
            _form('dev_plan'), _form('change_scope'), _form('self_test_points'), _form('qa_test_points'),
            _form('scheme_output_date'), _form('dev_done_date'), _form('test_date'), _form('note'))
    old = _current_scheme(order_id)
    if old and not lock:
        db.execute('UPDATE %s SET level=?, decider=?, dev_plan=?, change_scope=?, self_test_points=?, '
                   'qa_test_points=?, scheme_output_date=?, dev_done_date=?, test_date=?, note=? WHERE id=?'
                   % _t(L_SCHEMES), data + (old['id'],))
    else:
        if lock:
            db.execute('UPDATE %s SET is_current=0 WHERE order_id=?' % _t(L_SCHEMES), (order_id,))
        db.execute('INSERT INTO %s (order_id, level, decider, dev_plan, change_scope, self_test_points, '
                   'qa_test_points, scheme_output_date, dev_done_date, test_date, note, is_current, '
                   'locked_by, locked_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,1,?,?)' % _t(L_SCHEMES),
                   (order_id,) + data + ((_my_name(), _now()) if lock else ('', '')))
    if lock:
        db.execute('UPDATE %s SET status=?, level=?, level_source=?, updated_at=? WHERE id=?' % _t(L_ORDERS),
                   ('方案已锁定', level, '方案锁定', _now(), order_id))
    else:
        db.execute('UPDATE %s SET level=?, level_source=?, updated_at=? WHERE id=?' % _t(L_ORDERS),
                   (level or row['level'], '方案锁定', _now(), order_id))
    db.commit()
    if lock:
        _tl(order_id, '方案锁定', '%s（%s），决策体：%s；自测点 %d 条、质量测试点 %d 条'
            % (LEVEL_MAP[level][0], level, LEVEL_MAP[level][1],
               len([x for x in _form('self_test_points').splitlines() if x.strip()]),
               len([x for x in _form('qa_test_points').splitlines() if x.strip()])))
        log_operation('demand_order', 'lock', '工单 %s 方案锁定 %s' % (row['no'] or order_id, level),
                      operator=_my_name())
        _wf('demand_order.scheme.locked', business_key=row['no'] or 'D%d' % order_id, title=row['title'],
            record_id=order_id, context={'no': row['no'], 'level': level, 'locked_by': _my_name(),
                                         'priority': row['priority']})
        flash('方案已锁定为 %s' % LEVEL_MAP[level][0], 'success')
    else:
        _tl(order_id, '修改方案', '方案内容更新（未锁定）')
        flash('方案已保存（未锁定）', 'success')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='scheme'))


# ---------------------------------------------------------------- 状态推进
@blueprint.route('/<int:order_id>/advance', methods=['POST'])
def advance(order_id):
    _ensure_tables()
    row = _get(order_id)
    action = _form('action')
    if action not in ADVANCE:
        flash('未知的操作', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))
    if NEXT_ACTION.get(row['status']) != action:
        flash('当前状态「%s」不能执行该操作' % row['status'], 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))
    if not _can_edit(row):
        flash('你没有推进这张工单的权限', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))

    target = ADVANCE[action][1]
    db = get_db()
    sets = {'status': target, 'updated_at': _now()}
    if action == 'decompose':
        sets['wbs_project_id'] = _int('wbs_project_id')
        sets['wbs_project_name'] = _form('wbs_project_name') or row['wbs_project_name']
    if action == 'self_test':
        sets['self_test_note'] = _form('self_test_note') or row['self_test_note']
        sets['self_test_at'] = _now()
    if action == 'code_review':
        sets['code_review_note'] = _form('code_review_note') or row['code_review_note']
        sets['code_review_at'] = _now()
    if action == 'build':
        sets['build_no'] = _form('build_no') or row['build_no']
        sets['build_at'] = _now()
    if action == 'smoke':
        sets['smoke_note'] = _form('smoke_note') or row['smoke_note']
        sets['smoke_at'] = _now()
    if action == 'ready_test':
        sets['ready_test_at'] = _now()
        sets['version_no'] = _form('version_no') or row['version_no']
    db.execute('UPDATE %s SET %s WHERE id=?' % (_t(L_ORDERS),
               ', '.join('%s=?' % k for k in sets)),
               tuple(sets.values()) + (order_id,))
    db.commit()
    detail = ADVANCE[action][0]
    if action == 'ready_test':
        detail += ('，版本 %s' % (sets.get('version_no') or '—'))
    if action == 'decompose' and sets.get('wbs_project_id'):
        detail += '，关联 WBS 项目 #%s' % sets['wbs_project_id']
    _tl(order_id, ADVANCE[action][1], detail)
    log_operation('demand_order', 'advance', '工单 %s → %s' % (row['no'] or order_id, target), operator=_my_name())
    if action == 'ready_test':
        _wf('demand_order.dev.ready_test', business_key=row['no'] or 'D%d' % order_id, title=row['title'],
            record_id=order_id, context={'no': row['no'], 'version_no': sets.get('version_no'),
                                         'build_no': row['build_no'], 'dev_owner': row['dev_owner'],
                                         'priority': row['priority']})
    flash('已推进到「%s」' % target, 'success')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))


@blueprint.route('/<int:order_id>/close', methods=['POST'])
def close(order_id):
    _ensure_tables()
    row = _get(order_id)
    if not (_is_admin() or _same_user(_me(), row['owner'])):
        flash('只有牵头人或管理员可以关闭工单', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))
    if row['status'] == STATUS_CLOSED:
        flash('工单已关闭', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))
    reason = _form('close_reason')
    if not reason:
        flash('请填写关闭原因', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))
    db = get_db()
    db.execute('UPDATE %s SET status=?, close_reason=?, updated_at=? WHERE id=?' % _t(L_ORDERS),
               (STATUS_CLOSED, reason, _now(), order_id))
    db.commit()
    _tl(order_id, '关闭', reason)
    log_operation('demand_order', 'close', '工单 %s 关闭：%s' % (row['no'] or order_id, reason), operator=_my_name())
    flash('工单已关闭', 'success')
    return redirect(url_for('demand_order.detail', order_id=order_id))


# ---------------------------------------------------------------- 外部质量系统对接（v16.0.4.0）
# 契约来源：质量系统后端源码（routers/auth.py / campaigns.py / quality.py / rounds.py）
#   POST /api/auth/platform-sso   头 X-Platform-Key，体 {username,display_name,role} → token
#   POST /api/campaigns           {name,description,target_version,plan_release_date} → {id}
#   POST /api/campaigns/{id}/iterations  {version_no,name,...} → {id}
#   POST /api/campaigns/{id}/requirements 必填 priority(高/中/低) req_type(功能/性能)
#                                   source(新增设计/回归缺陷/基线功能) system_type(移动通信/物联网)
#                                  module(协议栈/物理层/平台)；编号由系统生成，不能指定
#   POST /api/campaigns/{id}/test-points  {requirement_id,title,design_method,expected}
#   GET  /api/rounds/{round_id}    返回 status/stage/pass_rate/exec_total/report_form.conclusion
# 结论判定：质量系统没有 pass/fail 枚举，只有报告里的自由文本 conclusion，
#           所以这里不自动判定，拉回状态后由牵头人确认「通过 / 退回」。
QT_BASE_URL = os.environ.get('QT_BASE_URL', 'http://127.0.0.1:8010').rstrip('/')
QT_SSO_KEY = os.environ.get('QT_SSO_KEY', 'qt-platform-sso-2026')
QT_TIMEOUT = float(os.environ.get('QT_TIMEOUT', '10'))

# 下面三组枚举必须与质量系统源码保持一致（改对面就要改这里）
QT_PRIORITIES = ['高', '中', '低']
QT_REQ_TYPES = ['功能', '性能']
QT_SOURCES = ['新增设计', '回归缺陷', '基线功能']
QT_SYSTEM_TYPES = ['移动通信', '物联网']
QT_MODULES = ['协议栈', '物理层', '平台']
QT_PRIORITY_MAP = {'紧急': '高', '高': '高', '中': '中', '低': '低'}


def _qt_token():
    """用平台账号换质量系统 token；失败抛 RuntimeError（调用方负责提示）。"""
    import requests
    me = _me()
    if not me:
        raise RuntimeError('未登录，无法对接质量系统')
    role = 'admin' if _is_admin() else 'user'
    try:
        r = requests.post(QT_BASE_URL + '/api/auth/platform-sso',
                          json={'username': me, 'display_name': _my_name(), 'role': role},
                          headers={'X-Platform-Key': QT_SSO_KEY}, timeout=QT_TIMEOUT)
    except Exception as e:
        raise RuntimeError('质量系统不可达（%s）：%s' % (QT_BASE_URL, e.__class__.__name__))
    if r.status_code != 200:
        raise RuntimeError('质量系统拒绝免登（%s）：%s' % (r.status_code, (r.text or '')[:120]))
    return (r.json() or {}).get('token', '')


def _qt_call(method, path, token, **kw):
    import requests
    kw.setdefault('timeout', QT_TIMEOUT)
    r = requests.request(method, QT_BASE_URL + path, headers={'Authorization': 'Bearer ' + token}, **kw)
    if r.status_code >= 400:
        raise RuntimeError('%s %s → %s %s' % (method, path, r.status_code, (r.text or '')[:160]))
    try:
        return r.json()
    except Exception:
        return {}


def _transfer_of(order_id):
    _ensure_tables()
    return get_db().execute('SELECT * FROM %s WHERE order_id=?' % _t(L_TRANSFERS), (order_id,)).fetchone()


@blueprint.route('/<int:order_id>/transfer', methods=['GET', 'POST'])
def transfer(order_id):
    """发起转测：平台建任务+迭代+需求+测试点，结果记录在 demand_order_transfers。"""
    _ensure_tables()
    row = _get(order_id)
    if row['status'] != '待转测':
        flash('只有「待转测」的工单才能发起转测（当前：%s）' % row['status'], 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))
    if not _can_edit(row):
        flash('你没有发起转测的权限', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))
    if _transfer_of(order_id):
        flash('这张工单已经发起过转测，如需重测请先退回开发再重新发起', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
    if request.method == 'GET':
        scheme = _current_scheme(order_id)
        pts = [x.strip() for x in ((scheme['qa_test_points'] if scheme else '') or '').splitlines() if x.strip()]
        return render_template('do_transfer.html', row=row, scheme=scheme, points=pts,
                               qt_base=QT_BASE_URL,
                               qt_priorities=QT_PRIORITIES, qt_req_types=QT_REQ_TYPES,
                               qt_sources=QT_SOURCES, qt_system_types=QT_SYSTEM_TYPES,
                               qt_modules=QT_MODULES,
                               default_priority=QT_PRIORITY_MAP.get(row['priority'], '中'),
                               default_req_type='性能' if row['demand_type'] == '性能优化' else '功能',
                               default_source='回归缺陷' if row['demand_type'] == '缺陷修复' else '新增设计')

    version_no = _form('version_no') or (row['version_no'] or '')
    if not version_no:
        flash('请填写版本号', 'error')
        return redirect(url_for('demand_order.transfer', order_id=order_id))
    priority = _form('qt_priority')
    req_type = _form('qt_req_type')
    source = _form('qt_source')
    system_type = _form('qt_system_type')
    module = _form('qt_module')
    for label, val, allowed in (('优先级', priority, QT_PRIORITIES),
                                ('需求类型', req_type, QT_REQ_TYPES),
                                ('需求类别', source, QT_SOURCES)):
        if val not in allowed:
            flash('%s 必须从下拉选项中选择' % label, 'error')
            return redirect(url_for('demand_order.transfer', order_id=order_id))
    # 体制类型 / 所属模块 按业务要求改为自由文本（必填），不再限定枚举
    if not system_type or not module:
        flash('体制类型、所属模块必须填写', 'error')
        return redirect(url_for('demand_order.transfer', order_id=order_id))

    allowed, reason, gate_token = _wf_gate('demand_order.test.submit', row, 'demand_order.dev.ready_test')
    if not allowed:
        flash('发起转测被审批拦住：%s' % reason, 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))

    scheme = _current_scheme(order_id)
    points = [x.strip() for x in ((scheme['qa_test_points'] if scheme else '') or '').splitlines() if x.strip()]
    try:
        token = _qt_token()
        campaign = _qt_call('POST', '/api/campaigns', token, json={
            'name': '%s %s' % (row['no'] or ('D%d' % order_id), row['title']),
            'description': (row['description'] or '')[:2000],
            'target_version': version_no,
            'plan_release_date': (scheme['test_date'] if scheme else '') or '',
        })
        cid = campaign.get('id')
        it = _qt_call('POST', '/api/campaigns/%s/iterations' % cid, token,
                      json={'version_no': version_no,
                            'name': '%s %s' % (row['no'] or '', version_no)})
        rid = it.get('id')
        req = _qt_call('POST', '/api/campaigns/%s/requirements' % cid, token, json={
            'title': row['title'], 'description': row['description'] or '',
            'priority': priority, 'req_type': req_type, 'source': source,
            'system_type': system_type, 'module': module,
            'developer': _display_name(row['dev_owner']),
            'tester': '', 'acceptance': row['acceptance'] or '',
        })
        req_id = req.get('id')
        pc = 0
        for title in points[:50]:
            try:
                _qt_call('POST', '/api/campaigns/%s/test-points' % cid, token,
                         json={'requirement_id': req_id, 'title': title,
                               'design_method': '', 'expected': ''})
                pc += 1
            except Exception:
                continue  # 单个测试点失败不阻断整体转测
    except RuntimeError as e:
        _wf_gate_consume(gate_token, False, str(e))
        flash('发起转测失败：%s（平台侧未做任何变更）' % e, 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))

    db = get_db()
    now = _now()
    db.execute('INSERT OR REPLACE INTO %s (order_id,campaign_id,round_id,campaign_name,req_item_id,'
               'point_count,pushed_by,created_at) VALUES (?,?,?,?,?,?,?,?)' % _t(L_TRANSFERS),
               (order_id, cid, rid, campaign.get('name') or '', req_id, pc, _my_name(), now))
    db.execute('UPDATE %s SET status=?, version_no=?, updated_at=? WHERE id=?' % _t(L_ORDERS),
               ('转测中', version_no, now, order_id))
    db.commit()
    _wf_gate_consume(gate_token, True, '质量系统任务 #%s' % cid)
    _tl(order_id, '发起转测', '质量系统任务 #%s / 迭代 #%s，版本 %s，推送测试点 %d 条'
        % (cid, rid, version_no, pc))
    log_operation('demand_order', 'transfer', '工单 %s 发起转测' % (row['no'] or order_id), operator=_my_name())
    _wf('demand_order.test.submitted', business_key=row['no'] or 'D%d' % order_id, title=row['title'],
        record_id=order_id, context={'no': row['no'], 'version_no': version_no,
                                     'campaign_id': cid, 'round_id': rid})
    flash('已发起转测：质量系统任务 #%s，版本 %s，测试点 %d 条' % (cid, version_no, pc), 'success')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))


@blueprint.route('/<int:order_id>/stock_in', methods=['POST'])
def stock_in(order_id):
    """转测通过 → 申请入库。先过审批门禁（与评审并行），再落状态。

    字段刻意只用已有的：版本号、构建号、一句入库说明；
    没有库位/接收人/包路径这类业务字段，避免替业务方瞎定。
    """
    _ensure_tables()
    row = _get(order_id)
    if row['status'] != '转测通过':
        flash('只有「转测通过」的工单才能申请入库（当前：%s）' % row['status'], 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
    if not _can_edit(row):
        flash('你没有申请入库的权限', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
    note = _form('stock_note')
    allowed, reason, gate_token = _wf_gate('demand_order.stock.in', row, 'demand_order.test.passed')
    if not allowed:
        flash('入库被审批拦住：%s' % reason, 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
    db = get_db()
    db.execute('UPDATE %s SET status=?, updated_at=? WHERE id=?' % _t(L_ORDERS),
               ('已入库', _now(), order_id))
    db.commit()
    _wf_gate_consume(gate_token, True, '工单 %s 入库' % (row['no'] or order_id))
    _tl(order_id, '入库', note or ('版本 %s / 构建 %s' % (row['version_no'] or '—', row['build_no'] or '—')))
    log_operation('demand_order', 'stock_in', '工单 %s 入库' % (row['no'] or order_id), operator=_my_name())
    _wf('demand_order.stock.in', business_key=row['no'] or 'D%d' % order_id, title=row['title'],
        record_id=order_id, context={'no': row['no'], 'version_no': row['version_no'],
                                     'build_no': row['build_no']})
    flash('已入库', 'success')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))


@blueprint.route('/<int:order_id>/transfer/sync', methods=['POST'])
def transfer_sync(order_id):
    """拉取质量系统当前状态与报告结论（只读，不改平台状态）。"""
    _ensure_tables()
    row = _get(order_id)
    tr = _transfer_of(order_id)
    if not tr or not tr['round_id']:
        flash('这张工单还没有发起过转测', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
    try:
        token = _qt_token()
        d = _qt_call('GET', '/api/rounds/%s' % tr['round_id'], token)
    except RuntimeError as e:
        flash('拉取失败：%s' % e, 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
    report = (d.get('report_form') or {})
    db = get_db()
    db.execute('UPDATE %s SET last_stage=?, last_status=?, last_pass_rate=?, last_exec=?, '
               'last_conclusion=?, last_sync_at=? WHERE order_id=?' % _t(L_TRANSFERS),
               (int(d.get('stage') or 0), d.get('status') or '',
                str(d.get('pass_rate') or ''), str(d.get('execution_count') or ''),
                (report.get('conclusion') or '')[:2000], _now(), order_id))
    db.commit()
    _tl(order_id, '同步转测状态', '质量系统：%s / 阶段 %s / 通过率 %s'
        % (d.get('status') or '—', d.get('stage'), d.get('pass_rate')))
    flash('已同步：%s，阶段 %s' % (d.get('status') or '—', d.get('stage')), 'success')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))


@blueprint.route('/<int:order_id>/transfer/confirm', methods=['POST'])
def transfer_confirm(order_id):
    """人工确认转测结论。质量系统只给自由文本结论，无法机器判定，故必须人确认。"""
    _ensure_tables()
    row = _get(order_id)
    tr = _transfer_of(order_id)
    if row['status'] != '转测中' or not tr:
        flash('只有「转测中」的工单才能确认结论', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
    if not _can_edit(row):
        flash('你没有确认转测结论的权限', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
    result = _form('result')
    note = _form('confirm_note')
    if result not in ('pass', 'reject'):
        flash('请选择通过或退回', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
    target = '转测通过' if result == 'pass' else '开发中'
    db = get_db()
    db.execute('UPDATE %s SET status=?, updated_at=? WHERE id=?' % _t(L_ORDERS),
               (target, _now(), order_id))
    db.commit()
    _tl(order_id, '转测通过' if result == 'pass' else '转测退回',
        note or ('质量系统状态：%s' % (tr['last_status'] or '—')))
    log_operation('demand_order', 'transfer_confirm',
                  '工单 %s 转测%s' % (row['no'] or order_id, '通过' if result == 'pass' else '退回'),
                  operator=_my_name())
    if result == 'pass':
        _wf('demand_order.test.passed', business_key=row['no'] or 'D%d' % order_id, title=row['title'],
            record_id=order_id, context={'no': row['no'], 'version_no': row['version_no'],
                                         'campaign_id': tr['campaign_id']})
    flash('已标记转测%s' % ('通过' if result == 'pass' else '退回开发'), 'success')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))


# ---------------------------------------------------------------- 我的 / 导出
@blueprint.route('/my')
def my():
    return redirect(url_for('demand_order.index', mine='1'))


@blueprint.route('/export.csv')
def export_csv():
    _ensure_tables()
    rows = get_db().execute('SELECT * FROM %s ORDER BY id DESC' % _t(L_ORDERS)).fetchall()
    buf = io.StringIO()
    buf.write('\ufeff')
    w = csv.writer(buf)
    w.writerow(['工单号', '标题', '状态', '优先级', '来源', '产品', '客户', '类型', '牵头人', '开发负责人',
                '方案等级', '期望完成', '版本', '创建人', '创建时间'])
    for r in rows:
        w.writerow([r['no'], r['title'], r['status'], r['priority'], r['source'], r['product_code'],
                    r['customer_name'], r['demand_type'], _display_name(r['owner']),
                    _display_name(r['dev_owner']), r['level'], r['expected_date'], r['version_no'],
                    _display_name(r['created_by']), r['created_at']])
    return Response(buf.getvalue(), mimetype='text/csv',
                    headers={'Content-Disposition': 'attachment; filename=demand_orders.csv'})


# ---------------------------------------------------------------- 工作台待办契约
def my_todos(db, username):
    """待我处理的需求工单：待评审(牵头人/创建人)、待做方案、开发中/自测/审查/构建/冒烟、待转测。"""
    u = (username or '').strip()
    if not u:
        return []
    try:
        # 本插件是独立库（data/demand_order.db），平台传进来的是主库连接，
        # 这里必须换成插件自己的库，否则永远查不到待办。
        from plugin_system import get_plugin_db
        _db = get_plugin_db(PID) or db
        _ensure_tables()
        rows = _db.execute('SELECT * FROM %s WHERE status NOT IN (?, ?) ORDER BY id DESC LIMIT 60'
                           % _t(L_ORDERS), (STATUS_CLOSED, '已出库')).fetchall()
    except Exception:
        return []
    me_alias = {u, _display_name(u)}
    todos = []
    for r in rows:
        status = r['status'] or ''
        who = ''
        if status == STATUS_NEW:
            if not any(x in me_alias for x in (r['owner'], r['created_by'])):
                continue
            who = '评审'
        elif status in ('待方案锁定', '方案已锁定'):
            if not any(x in me_alias for x in (r['owner'], r['created_by'])):
                continue
            who = '方案锁定' if status == '待方案锁定' else '任务分解'
        elif status in ('任务分解中', '开发中', '自测完成', '上库审查', '已构建', '冒烟通过', '待转测'):
            if not any(x in me_alias for x in (r['dev_owner'], r['owner'])):
                continue
            who = {'任务分解中': '开始开发', '开发中': '开发/自测', '自测完成': '上库审查',
                   '上库审查': '构建', '已构建': '冒烟', '冒烟通过': '发起转测', '待转测': '等待测试'}[status]
        else:
            continue
        due = (r['complete_date'] or r['expected_date'] or '')
        days = None
        if due:
            try:
                days = (datetime.strptime(due, '%Y-%m-%d').date() - date.today()).days
            except Exception:
                days = None
        level = 'none'
        if days is not None:
            level = 'overdue' if days < 0 else ('soon' if days <= 3 else ('near' if days <= 7 else 'later'))
        todos.append({
            'id': r['id'],
            'title': (r['no'] or '未编号') + ' ' + (r['title'] or ''),
            'status': status,
            'todo': who,
            'due': due,
            'days_left': days,
            'level': level,
            'url': '/demand_orders/%d?tab=%s' % (r['id'], 'scheme' if status in ('待方案锁定', '方案已锁定') else 'dev'),
        })
    order = {'overdue': 0, 'soon': 1, 'near': 2, 'later': 3, 'none': 4}
    todos.sort(key=lambda x: (order.get(x['level'], 9), x['days_left'] if x['days_left'] is not None else 9999))
    return todos
