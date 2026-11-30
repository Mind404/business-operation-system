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
