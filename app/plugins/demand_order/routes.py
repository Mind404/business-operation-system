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
from datetime import date, datetime, timedelta

from flask import (Response, abort, flash, redirect, render_template,
                   request, session, url_for)

from plugin_system import create_plugin_table, get_db, get_plugin_db, log_operation
from demand_status import (ACTIVE_STATUSES, CLOSE_SOURCE_LABELS, CLOSE_SOURCE_MANUAL,
                           CLOSE_SOURCE_REVIEW, NEXT_STEP, STAGE_BY_STATUS,
                           STAGE_CLOSED, STAGE_GROUPS, STATUS_CLOSED, STATUS_FLOW, STATUS_NEW)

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

# 状态机：流程图上的节点名，一步都不多；共享契约见 app/demand_status.py
# v16.0.6.0 顺序修订：评审出正式单 → 优先级最终确认 → 方案锁定 → 任务分解（落 WBS）
#                → 研发 → 转测 → 转测结论 → 需求方验收确认 → 入库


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
        priority_confirmed_by TEXT DEFAULT '',
        priority_confirmed_at TEXT DEFAULT '',
        priority_note TEXT DEFAULT '',
        accept_result TEXT DEFAULT '',
        accept_note TEXT DEFAULT '',
        accept_by TEXT DEFAULT '',
        accept_at TEXT DEFAULT '',
        wbs_task_count INTEGER DEFAULT 0,
        stock_location TEXT DEFAULT '',
        stock_receiver TEXT DEFAULT '',
        package_path TEXT DEFAULT '',
        stock_at TEXT DEFAULT '',
        out_receiver TEXT DEFAULT '',
        out_destination TEXT DEFAULT '',
        out_note TEXT DEFAULT '',
        out_at TEXT DEFAULT '',
        version_product TEXT DEFAULT '',
        close_reason TEXT DEFAULT '',
        close_source TEXT DEFAULT '',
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
        test_scope TEXT DEFAULT '',
        test_plan_note TEXT DEFAULT '',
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
        superseded INTEGER DEFAULT 0,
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
    _migrate_columns()


# v16.0.6.0 新增列：老库（v16.0.3~16.0.5 建的库）不会自动长列，这里幂等补齐
_NEW_COLUMNS = {
    L_ORDERS: [('priority_confirmed_by', "TEXT DEFAULT ''"),
               ('priority_confirmed_at', "TEXT DEFAULT ''"),
               ('priority_note', "TEXT DEFAULT ''"),
               ('accept_result', "TEXT DEFAULT ''"),
               ('accept_note', "TEXT DEFAULT ''"),
               ('accept_by', "TEXT DEFAULT ''"),
               ('accept_at', "TEXT DEFAULT ''"),
               ('wbs_task_count', 'INTEGER DEFAULT 0'),
               ('stock_location', "TEXT DEFAULT ''"),
               ('stock_receiver', "TEXT DEFAULT ''"),
               ('package_path', "TEXT DEFAULT ''"),
               ('stock_at', "TEXT DEFAULT ''"),
               ('out_receiver', "TEXT DEFAULT ''"),
               ('out_destination', "TEXT DEFAULT ''"),
               ('out_note', "TEXT DEFAULT ''"),
               ('out_at', "TEXT DEFAULT ''"),
               ('version_product', "TEXT DEFAULT ''"),
               ('close_source', "TEXT DEFAULT ''")],
    L_SCHEMES: [('test_scope', "TEXT DEFAULT ''"),
                ('test_plan_note', "TEXT DEFAULT ''")],
    L_TRANSFERS: [('superseded', 'INTEGER DEFAULT 0')],
}


def _migrate_columns():
    try:
        from plugin_system import get_plugin_db
        con = get_plugin_db(PID)
    except Exception:
        return
    try:
        for logical, cols in _NEW_COLUMNS.items():
            table = _T.get(logical) or logical
            have = {r[1] for r in con.execute('PRAGMA table_info(%s)' % table).fetchall()}
            for name, ddl in cols:
                if name not in have:
                    con.execute('ALTER TABLE %s ADD COLUMN %s %s' % (table, name, ddl))
        # 旧库回填：评审驳回是唯一能确定来源的历史关闭；版本池和人工关闭保持空值，
        # 版本规划侧用 version_plan_pool.state 兜底识别“显式不做”。
        table = _T.get(L_ORDERS) or L_ORDERS
        con.execute("UPDATE %s SET close_source=? WHERE status=? AND review_result='rejected' "
                    "AND COALESCE(close_source,'')=''" % table,
                    (CLOSE_SOURCE_REVIEW, STATUS_CLOSED))
        con.commit()
    except Exception:
        pass
    finally:
        try:
            con.close()
        except Exception:
            pass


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
    # users 表在主库；本插件是独立库，用 get_db() 会永远查空（v16.0.6.0 修正）
    con = None
    try:
        con = _main_db()
        rows = con.execute("SELECT username, display_name, role FROM users "
                           "WHERE is_active=1 AND COALESCE(deleted,0)=0 ORDER BY username").fetchall()
        return [{'username': r['username'] or '', 'display_name': r['display_name'] or '',
                 'role': r['role'] or 'user'} for r in rows]
    except Exception:
        return []
    finally:
        try:
            if con is not None:
                con.close()
        except Exception:
            pass


def _display_name(username):
    for u in _users():
        if u['username'] == (username or ''):
            return u['display_name'] or u['username']
    return username or ''


def _product_options(active_only=True):
    """产品档案以版本规划插件为准，需求工单不再自由文本造产品。"""
    con = None
    try:
        from plugin_system import get_plugin_db
        con = get_plugin_db('version_plan')
        if con is None:
            return []
        sql = 'SELECT code, name, owner, status FROM version_plan_products'
        if active_only:
            sql += " WHERE COALESCE(status,'启用')='启用'"
        sql += ' ORDER BY code'
        return [dict(r) for r in con.execute(sql).fetchall()]
    except Exception:
        return []
    finally:
        try:
            if con is not None:
                con.close()
        except Exception:
            pass


def _product_valid(code):
    """空产品允许登记；一旦填写，必须命中版本规划的产品档案。"""
    code = (code or '').strip()
    if not code:
        return True
    rows = _product_options(active_only=False)
    # 产品档案尚未配置时保持兼容，不把登记入口堵死；只要配置过产品，就严格校验。
    if not rows:
        return True
    return any((r.get('code') or '') == code and (r.get('status') or '启用') == '启用' for r in rows)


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


def _wf_gate(action_key, row, event_key, require=False):
    """发起受控动作前的审批门禁检查。

    语义：
      - 审批实例已完成 → 放行，并拿到一次性放行条；
      - 实例还在跑 → 拦住，提示卡在哪个节点；
      - 驳回/退回/撤回 → 拦住；
      - 没有实例：require=False 时按「节点走通即无意见」放行（评审类节点）；
        require=True 时拦住并返回 no_instance（出入库这类必须先审后办的动作）；
      - 引擎异常：require=True 时必须拦住（fail-closed，不能因为故障绕过审批）。
    返回 (allowed, reason, token, code)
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
            return True, str(res.get('reason') or '审批已通过'), str(res.get('token') or ''), 'allowed'
        if code == 'no_instance':
            if require:
                return False, '还没有该单据的审批记录', '', 'no_instance'
            return True, '未配置审批，按流程节点放行', '', 'no_instance'
        return False, str(res.get('reason') or ('审批状态：%s' % code)), '', code
    except Exception as e:
        try:
            from flask import current_app
            current_app.logger.warning('demand_order 门禁检查失败：%s', e)
        except Exception:
            pass
        if require:
            return False, '审批引擎不可用，已阻止本次操作（避免绕过审批）', '', 'error'
        return True, '门禁不可用，按放行处理', '', 'error'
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


# ---------------------------------------------------------------- WBS 联动（v16.0.6.0）
# WBS 是平台内置插件，表在主库；本插件是独立库，所以这里必须单开主库连接。
def _main_db():
    import sqlite3
    from flask import current_app
    con = sqlite3.connect(current_app.config['DATABASE'], timeout=10.0)
    con.row_factory = sqlite3.Row
    return con


def _parse_wbs_tasks(text):
    """一行一条：任务名称 | 负责人 | 计划开始 | 计划结束 | 交付物。"""
    out = []
    for line in (text or '').splitlines():
        if not line.strip():
            continue
        parts = [p.strip() for p in line.split('|')]
        if not parts or not parts[0]:
            continue
        out.append({'name': parts[0][:120],
                    'owner': parts[1] if len(parts) > 1 else '',
                    'plan_start': parts[2] if len(parts) > 2 else '',
                    'plan_end': parts[3] if len(parts) > 3 else '',
                    'deliverable': parts[4] if len(parts) > 4 else ''})
    return out


def _create_wbs_tasks(row, pid, tasks):
    """把分解结果写成 WBS 任务（待审批），返回 (条数, 项目名)。

    失败一律抛 RuntimeError，由调用方提示并放行失败条，避免半截写入。
    """
    # 负责人允许填账号或姓名，统一转成账号（WBS 按 username 认人）
    owner_map = {}
    for u in _users():
        if u['display_name']:
            owner_map[u['display_name']] = u['username']
    base = (row['no'] or ('D%d' % row['id']))
    con = _main_db()
    try:
        proj = con.execute('SELECT id, name, approval_status FROM wbs_projects WHERE id=?', (pid,)).fetchone()
        if not proj:
            raise RuntimeError('WBS 项目 #%s 不存在' % pid)
        if (proj['approval_status'] or '已通过') != '已通过':
            raise RuntimeError('WBS 项目「%s」还没通过审核，先让管理员批项目' % proj['name'])
        codes = [t['wbs_code'] for t in con.execute(
            'SELECT wbs_code FROM wbs_tasks WHERE project_id=?', (pid,)).fetchall()]
        existing = set(codes)
        prepared = []
        for i, t in enumerate(tasks, 1):
            code = '%s-T%02d' % (base, i)
            if code in existing:
                raise RuntimeError('WBS 编号 %s 已存在，可能已分解过；如需追加请换编号' % code)
            for f, v in (('计划开始', t['plan_start']), ('计划结束', t['plan_end'])):
                if v:
                    try:
                        datetime.strptime(v, '%Y-%m-%d')
                    except ValueError:
                        raise RuntimeError('%s日期格式无效（%s），应为 YYYY-MM-DD' % (f, v))
            if t['plan_start'] and t['plan_end'] and t['plan_end'] < t['plan_start']:
                raise RuntimeError('「%s」计划结束早于开始' % t['name'])
            owner = t['owner']
            if owner and owner not in [u['username'] for u in _users()]:
                owner = owner_map.get(owner, '')
            prepared.append((proj['id'], code, t['name'],
                             '来源需求工单 %s' % base,
                             owner or '', t['plan_start'], t['plan_end'],
                             t['deliverable'], 'P2中', '未开始', 0, '待审批'))
        con.executemany('''INSERT INTO wbs_tasks
            (project_id, wbs_code, name, work_content, owner, plan_start, plan_end,
             deliverable, priority, status, progress, approval_status)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''', prepared)
        con.commit()
        return len(prepared), (proj['name'] or '')
    except sqlite3.IntegrityError as e:
        try:
            con.rollback()
        except Exception:
            pass
        raise RuntimeError('写入 WBS 失败：%s' % e)
    finally:
        try:
            con.close()
        except Exception:
            pass


def _wbs_task_list(row):
    """读回本工单分解出的 WBS 任务，供详情页展示进度。"""
    if not row['wbs_project_id']:
        return []
    try:
        con = _main_db()
        try:
            return con.execute('SELECT * FROM wbs_tasks WHERE project_id=? AND wbs_code LIKE ? '
                               'ORDER BY wbs_code',
                               (row['wbs_project_id'], '%s-T%%' % (row['no'] or ('D%d' % row['id'])))).fetchall()
        finally:
            con.close()
    except Exception:
        return []


def _wbs_project_list():
    try:
        con = _main_db()
        try:
            return con.execute("SELECT id, name FROM wbs_projects WHERE COALESCE(NULLIF(approval_status,''),"
                               "'已通过')='已通过' ORDER BY id DESC LIMIT 100").fetchall()
        finally:
            con.close()
    except Exception:
        return []


# ---------------------------------------------------------------- 列表 / 登记
def _wf_start_approval(event_key, row, context=None):
    """业务提交时先建审批实例（start_now=True），实现「先审后办」。

    只有已配规则才会建出实例；没配规则时报错让管理员先配置，不再静默放行。
    """
    con = None
    try:
        import workflow_engine as wf
        from flask import current_app
        con = sqlite3.connect(current_app.config['DATABASE'], timeout=5.0)
        con.row_factory = sqlite3.Row
        wf.init_tables(con)
        res = wf.emit_state_change(
            con, PID, event_key,
            business_key=str(row['no'] or 'D%s' % row['id']),
            title=str(row['title'] or ''),
            context=dict(context or {}),
            record_type='demand_order', record_id=str(row['id']),
            initiator_name=_my_name(), start_now=True)
        if res.get('instance_id'):
            _tl(row['id'], '发起审批', '事件 %s，实例 %s' % (event_key, res['instance_id']))
            return True, '已发起审批（实例 %s…），审批通过后再点一次提交' % str(res['instance_id'])[:8]
        if res.get('mode') == 'blocked':
            return False, '该节点未配置审批规则，按策略被拦截；请先在审批中心配置规则'
        return False, '没有匹配到审批规则，审批未发起；请先在审批中心配置规则'
    except Exception as e:
        try:
            from flask import current_app
            current_app.logger.warning('发起审批失败 %s：%s', event_key, e)
        except Exception:
            pass
        return False, '发起审批失败：%s' % e
    finally:
        try:
            if con is not None:
                con.close()
        except Exception:
            pass


def _version_state(row):
    """回读版本规划里这个版本的状态（按产品+版本号）。查不到就返回 (None, '')。"""
    no = (row['version_no'] or '').strip()
    if not no:
        return None, ''
    product = (row['version_product'] or '').strip()
    try:
        con = get_plugin_db('version_plan')
        try:
            if product:
                r = con.execute(
                    "SELECT status, product_code FROM version_plan_versions "
                    "WHERE version_no=? AND COALESCE(product_code,'')=? ORDER BY id DESC LIMIT 1",
                    (no, product)).fetchone()
            else:
                rows = con.execute(
                    "SELECT status, product_code FROM version_plan_versions WHERE version_no=?",
                    (no,)).fetchall()
                r = rows[0] if len(rows) == 1 else None
            if not r:
                return None, ''
            return r['status'], (r['product_code'] or '')
        finally:
            con.close()
    except Exception:
        return None, ''


@blueprint.route('/', strict_slashes=False)
def index():
    db = get_db()
    _ensure_tables()

    status = (request.args.get('status') or '').strip()
    stage_key = (request.args.get('stage') or '').strip()
    q = (request.args.get('q') or '').strip()
    mine = (request.args.get('mine') or '') == '1'
    product = (request.args.get('product') or '').strip()
    priority = (request.args.get('priority') or '').strip()
    version = (request.args.get('version') or '').strip()
    owner = (request.args.get('owner') or '').strip()
    page = max(1, request.args.get('page', type=int) or 1)
    size = 15

    stage_keys = {g['key'] for g in STAGE_GROUPS} | {STAGE_CLOSED['key']}
    requested_stage = (request.args.get('stage') or '').strip()
    if requested_stage == 'all':
        stage_key = ''
    elif requested_stage in stage_keys:
        stage_key = requested_stage
    else:
        stage_key = ''
    # 第一次打开默认落在「待处理」，避免一上来看到全部 45 条；点「全部」用 stage=all 显式回到总览。
    if not request.args and not status:
        stage_key = 'pending'
    if status and status != 'active':
        inferred = STAGE_BY_STATUS.get(status)
        stage_key = inferred['key'] if inferred else ''

    # 基础筛选：搜索、只看我的、产品、优先级、版本、负责人。
    # 阶段计数基于这一层，不把自己的阶段/状态筛选带进去，保证五个数互斥且能相加。
    base_where, base_args = [], []
    if q:
        base_where.append('(title LIKE ? OR no LIKE ? OR customer_name LIKE ? OR description LIKE ?)')
        base_args.extend(['%%%s%%' % q] * 4)
    if mine:
        aliases = [x for x in {_me(), _my_name(), _display_name(_me())} if x]
        if aliases:
            base_where.append('(owner IN (?%s) OR dev_owner IN (?%s) OR created_by IN (?%s))'
                              % (',?' * (len(aliases) - 1), ',?' * (len(aliases) - 1),
                                 ',?' * (len(aliases) - 1)))
            base_args.extend(aliases * 3)
    if product:
        base_where.append('product_code=?')
        base_args.append(product)
    if priority:
        base_where.append('priority=?')
        base_args.append(priority)
    if version:
        base_where.append('version_no=?')
        base_args.append(version)
    if owner:
        base_where.append('owner=?')
        base_args.append(owner)

    base_sql = 'SELECT status, COUNT(*) c FROM %s' % _t(L_ORDERS)
    if base_where:
        base_sql += ' WHERE ' + ' AND '.join(base_where)
    base_sql += ' GROUP BY status'
    status_counts = {r['status']: r['c'] for r in db.execute(base_sql, tuple(base_args)).fetchall()}
    total = sum(status_counts.values())
    today = date.today()

    # 阶段角标：开发阶段缺版本、测试阶段有临期/逾期。基于同一套基础筛选，不叠加阶段筛选。
    def _base_count(extra, extra_args=()):
        w, a = list(base_where), list(base_args)
        w.append(extra)
        a.extend(extra_args)
        return db.execute(
            'SELECT COUNT(*) c FROM %s WHERE %s' % (_t(L_ORDERS), ' AND '.join(w)),
            tuple(a)).fetchone()['c']

    dev_no_version = _base_count(
        "status IN ('开发中','自测完成') AND COALESCE(version_no,'')=''")
    test_soon = _base_count(
        "status IN ('上库审查','已构建','冒烟通过','待转测','转测中')"
        " AND COALESCE(expected_date,'')<>'' AND expected_date<=?",
        ((today + timedelta(days=3)).isoformat(),))

    stages = []
    for g in STAGE_GROUPS:
        n = sum(status_counts.get(s, 0) for s in g['statuses'])
        flag = ''
        if g['key'] == 'dev' and dev_no_version:
            flag = '%d 缺版本' % dev_no_version
        if g['key'] == 'test' and test_soon:
            flag = '%d 临期' % test_soon
        stages.append({**g, 'count': n, 'flag': flag})
    closed_stage = {**STAGE_CLOSED, 'count': sum(status_counts.get(s, 0) for s in STAGE_CLOSED['statuses'])}
    selected_stage = None
    if stage_key == STAGE_CLOSED['key']:
        selected_stage = closed_stage
    elif stage_key:
        selected_stage = next((x for x in stages if x['key'] == stage_key), None)

    sub_counts = []
    if selected_stage:
        sub_counts = [{'name': s, 'count': status_counts.get(s, 0)} for s in selected_stage['statuses']]

    # 表格筛选：细分状态优先，其次阶段。
    where, args = list(base_where), list(base_args)
    if status == 'active':
        where.append('status IN (%s)' % ','.join("'%s'" % x for x in ACTIVE_STATUSES))
    elif status:
        where.append('status=?')
        args.append(status)
    elif selected_stage:
        where.append('status IN (%s)' % ','.join('?' * len(selected_stage['statuses'])))
        args.extend(selected_stage['statuses'])

    sql = 'SELECT * FROM %s' % _t(L_ORDERS)
    if where:
        sql += ' WHERE ' + ' AND '.join(where)
    filtered_total = db.execute(sql.replace('SELECT *', 'SELECT COUNT(*) c'), tuple(args)).fetchone()['c']
    rows = db.execute(
        sql + (' ORDER BY CASE status WHEN ? THEN 2 ELSE 0 END,'
               " CASE priority WHEN '紧急' THEN 0 WHEN '高' THEN 1 WHEN '中' THEN 2"
               " WHEN '低' THEN 3 ELSE 4 END,"
               " CASE WHEN COALESCE(expected_date,'')='' THEN 1 ELSE 0 END,"
               ' expected_date ASC, id DESC LIMIT ? OFFSET ?'),
        tuple(args) + (STATUS_CLOSED, size, (page - 1) * size)).fetchall()

    result = []
    for raw in rows:
        r = dict(raw)
        step = dict(NEXT_STEP.get(r['status'], {'label': '查看详情', 'tab': 'overview', 'kind': 'normal'}))
        if r['status'] == '待方案锁定' and not (r['acceptance'] or '').strip():
            step['label'] = '补资料'
        due_text, due_state, days = '', 'none', None
        expected = (r['expected_date'] or '').strip()
        if expected:
            try:
                due = datetime.strptime(expected[:10], '%Y-%m-%d').date()
                days = (due - today).days
                if days < 0:
                    due_text, due_state = '逾期 %d 天' % (-days), 'overdue'
                elif days == 0:
                    due_text, due_state = '今天到期', 'soon'
                elif days <= 3:
                    due_text, due_state = '剩余 %d 天' % days, 'soon'
                else:
                    due_text, due_state = '剩余 %d 天' % days, 'normal'
            except ValueError:
                pass
        r.update({'next_label': step['label'], 'next_tab': step['tab'],
                  'next_kind': step['kind'], 'due_text': due_text,
                  'due_state': due_state, 'days_left': days,
                  'stage_name': STAGE_BY_STATUS.get(r['status'], {}).get('name', '')})
        result.append(r)

    stats = {
        'total': total,
        'active': sum(status_counts.get(s, 0) for s in ACTIVE_STATUSES),
        'pending_review': status_counts.get('待评审', 0),
        'waiting_test': status_counts.get('待转测', 0),
        'closed': status_counts.get(STATUS_CLOSED, 0),
    }
    products = _product_options()
    versions = [r['version_no'] for r in db.execute(
        "SELECT DISTINCT version_no FROM %s WHERE COALESCE(version_no,'')<>'' ORDER BY version_no" % _t(L_ORDERS)
    ).fetchall()]
    owners = [r['owner'] for r in db.execute(
        "SELECT DISTINCT owner FROM %s WHERE COALESCE(owner,'')<>'' ORDER BY owner" % _t(L_ORDERS)
    ).fetchall()]

    return render_template('do_list.html', rows=result, stats=stats, status=status, q=q, mine=mine,
                           page=page, size=size, total=filtered_total,
                           pages=max(1, (filtered_total + size - 1) // size),
                           statuses=STATUS_FLOW, stages=stages, closed_stage=closed_stage,
                           stage_key=stage_key, selected_stage=selected_stage, sub_counts=sub_counts,
                           products=products, versions=versions, owners=owners,
                           filter_product=product, filter_priority=priority,
                           filter_version=version, filter_owner=owner,
                           PRIORITIES=PRIORITIES, LEVEL_MAP=LEVEL_MAP, NEXT_STEP=NEXT_STEP)


@blueprint.route('/new', methods=['GET', 'POST'])
def new():
    _ensure_tables()
    if request.method == 'POST':
        title = _form('title')
        if not title:
            flash('需求标题不能为空', 'error')
            return render_template('do_form.html', row=None, SOURCES=SOURCES, PRIORITIES=PRIORITIES,
                                   DEMAND_TYPES=DEMAND_TYPES, REVIEW_MODES=REVIEW_MODES, data=request.form,
                                   products=_product_options())
        if not _product_valid(_form('product_code')):
            flash('产品必须从版本规划的产品档案中选择；如档案里没有，请先在版本规划新增产品', 'error')
            return render_template('do_form.html', row=None, SOURCES=SOURCES, PRIORITIES=PRIORITIES,
                                   DEMAND_TYPES=DEMAND_TYPES, REVIEW_MODES=REVIEW_MODES, data=request.form,
                                   products=_product_options())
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
             _form('complete_date'), '', _form('level'), _form('level_source', '登记时初判'),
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
                           data={}, products=_product_options())


@blueprint.route('/<int:order_id>')
def detail(order_id):
    _ensure_tables()
    row = _get(order_id)
    tab = (request.args.get('tab') or 'overview').strip()
    me = _me()
    can_accept = bool(_is_admin() or _same_user(me, row['owner']) or _same_user(me, row['proposer'])
                      or _same_user(me, row['created_by']))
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
                           wbs_tasks=_wbs_task_list(row), wbs_projects=_wbs_project_list(),
                           can_accept=can_accept,
                           products=_product_options(),
                           close_source_labels=CLOSE_SOURCE_LABELS,
                           can_close=(not (row['version_no'] or '').strip()
                                       and (_is_admin() or _same_user(_me(), row['owner']))))


# ---------------------------------------------------------------- 编辑（分区块、分权限）
BASIC_FIELDS = ['title', 'source', 'source_ref', 'product_code', 'customer_name', 'demand_type',
                'priority', 'description', 'acceptance', 'expected_date']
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
    if section == 'basic' and not _product_valid(_form('product_code')):
        flash('产品必须从版本规划的产品档案中选择；如档案里没有，请先在版本规划新增产品', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='overview'))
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
        if not note:
            flash('判「不做」必须填写评审结论（不做的原因），已拦截', 'error')
            return redirect(url_for('demand_order.detail', order_id=order_id))
        db.execute('UPDATE %s SET status=?, review_result=?, review_note=?, review_mode=?, reviewed_by=?, '
                   'reviewed_at=?, close_reason=?, close_source=?, updated_at=? WHERE id=?' % _t(L_ORDERS),
                   (STATUS_CLOSED, 'rejected', note, mode, _my_name(), _now(), note,
                    CLOSE_SOURCE_REVIEW, _now(), order_id))
        db.commit()
        _tl(order_id, '评审结论：不做', note)
        log_operation('demand_order', 'review', '需求 #%s 评审驳回' % order_id, operator=_my_name())
        flash('已驳回并关闭该需求', 'success')
        return redirect(url_for('demand_order.detail', order_id=order_id))
    no = row['no'] or _next_no()
    if not owner:
        flash('评审通过必须指定牵头人（后续方案与开发由他负责）', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='overview'))
    db.execute('UPDATE %s SET no=?, status=?, review_result=?, review_note=?, review_mode=?, level=?, '
               'owner=?, reviewed_by=?, reviewed_at=?, close_reason=?, close_source=?, updated_at=? WHERE id=?'
               % _t(L_ORDERS),
               (no, '待优先级确认', 'passed', note, mode, level, owner, _my_name(), _now(), '',
                '', _now(), order_id))
    db.commit()
    _tl(order_id, '评审结论：要做', '评审方式：%s；生成工单号 %s；牵头人 %s%s'
        % (mode, no, _display_name(owner), ('；初判方案等级 %s' % level) if level else ''))
    log_operation('demand_order', 'review', '需求 #%s 评审通过，工单 %s' % (order_id, no), operator=_my_name())
    _wf('demand_order.review.passed', business_key=no, title=row['title'], record_id=order_id,
        context={'no': no, 'title': row['title'], 'priority': row['priority'], 'review_mode': mode,
                 'level': level, 'product_code': row['product_code']})
    flash('评审通过，已生成工单 %s' % no, 'success')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='scheme'))


# ---------------------------------------------------------------- 优先级最终确认
# 顺序口径（v16.0.6.0）：评审只做初筛与分流，正式单出来后由牵头人做一次「优先级最终确认」，
# 把优先级、期望/承诺完成时间、方案等级定死，再进方案锁定。此步可挂审批（与评审并行）。
@blueprint.route('/<int:order_id>/confirm_priority', methods=['POST'])
def confirm_priority(order_id):
    _ensure_tables()
    row = _get(order_id)
    if row['status'] != '待优先级确认':
        flash('只有「待优先级确认」的工单能做优先级确认（当前：%s）' % row['status'], 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))
    if not _can_review(row):
        flash('只有牵头人、创建人或管理员可以确认优先级', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))
    priority = _form('priority', row['priority'])
    if priority not in PRIORITIES:
        flash('优先级只能是：%s' % ' / '.join(PRIORITIES), 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))
    allowed, reason, gate_token, gate_code = _wf_gate('demand_order.priority.confirm', row, 'demand_order.review.passed')
    if not allowed:
        flash('优先级确认被审批拦住：%s' % reason, 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))
    level = _form('level', row['level'])
    if level and level not in LEVEL_MAP:
        flash('方案等级只能是 L1/L2/L3', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))
    note = _form('priority_note')
    db = get_db()
    db.execute('UPDATE %s SET status=?, priority=?, expected_date=?, complete_date=?, level=?, '
               'priority_confirmed_by=?, priority_confirmed_at=?, priority_note=?, updated_at=? WHERE id=?'
               % _t(L_ORDERS),
               ('待方案锁定', priority, _form('expected_date', row['expected_date']),
                _form('complete_date', row['complete_date']), level or row['level'],
                _my_name(), _now(), note, _now(), order_id))
    db.commit()
    _wf_gate_consume(gate_token, True, '优先级确认 %s' % priority)
    _tl(order_id, '优先级最终确认', '优先级 %s（原 %s）；期望完成 %s；承诺完成 %s%s'
        % (priority, row['priority'], _form('expected_date', row['expected_date']) or '—',
           _form('complete_date', row['complete_date']) or '—', ('；' + note) if note else ''))
    log_operation('demand_order', 'confirm_priority',
                  '工单 %s 优先级确认为 %s' % (row['no'] or order_id, priority), operator=_my_name())
    _wf('demand_order.priority.confirmed', business_key=row['no'] or 'D%d' % order_id, title=row['title'],
        record_id=order_id, context={'no': row['no'], 'priority': priority, 'level': level,
                                     'confirmed_by': _my_name()})
    flash('优先级已确认为「%s」，进入方案锁定' % priority, 'success')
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
    scope_vals = request.form.getlist('test_scope') or []
    scope = ','.join([s for s in scope_vals if s in ('新增设计', '基线功能', '回归缺陷')])
    if lock and not scope:
        flash('锁定方案前必须选测试范围（新增设计 / 基线功能 / 回归缺陷，至少一项）', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='scheme'))
    data = (level, LEVEL_MAP.get(level, ('', ''))[1],
            _form('dev_plan'), _form('change_scope'), _form('self_test_points'), _form('qa_test_points'),
            _form('scheme_output_date'), _form('dev_done_date'), _form('test_date'),
            scope, _form('test_plan_note'), _form('note'))
    old = _current_scheme(order_id)
    if old and not lock:
        db.execute('UPDATE %s SET level=?, decider=?, dev_plan=?, change_scope=?, self_test_points=?, '
                   'qa_test_points=?, scheme_output_date=?, dev_done_date=?, test_date=?, test_scope=?, '
                   'test_plan_note=?, note=? WHERE id=?'
                   % _t(L_SCHEMES), data + (old['id'],))
    else:
        if lock:
            db.execute('UPDATE %s SET is_current=0 WHERE order_id=?' % _t(L_SCHEMES), (order_id,))
        db.execute('INSERT INTO %s (order_id, level, decider, dev_plan, change_scope, self_test_points, '
                   'qa_test_points, scheme_output_date, dev_done_date, test_date, test_scope, test_plan_note, '
                   'note, is_current, locked_by, locked_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)' % _t(L_SCHEMES),
                   (order_id,) + data + ((_my_name(), _now()) if lock else ('', '')))
    if lock:
        db.execute('UPDATE %s SET status=?, level=?, level_source=?, updated_at=? WHERE id=?' % _t(L_ORDERS),
                   ('方案已锁定', level, '方案锁定', _now(), order_id))
    else:
        db.execute('UPDATE %s SET level=?, level_source=?, updated_at=? WHERE id=?' % _t(L_ORDERS),
                   (level or row['level'], '方案锁定', _now(), order_id))
    db.commit()
    if lock:
        _tl(order_id, '方案锁定', '%s（%s），决策体：%s；测试范围：%s；自测点 %d 条、质量测试点 %d 条'
            % (LEVEL_MAP[level][0], level, LEVEL_MAP[level][1], scope.replace(',', ' / '),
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
        # 任务分解要真的落 WBS：这里直接生成 WBS 任务（状态「待审批」），
        # 由 WBS 侧管理员批量确认后任务才对执行人可见；平台只做发起与留痕。
        pid = _int('wbs_project_id')
        if not pid:
            flash('任务分解必须选择 WBS 项目', 'error')
            return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
        tasks = _parse_wbs_tasks(_form('wbs_tasks'))
        if not tasks:
            flash('至少填一条 WBS 任务（名称|负责人|计划开始|计划结束|交付物）', 'error')
            return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
        allowed, reason, gate_token, gate_code = _wf_gate('demand_order.task.decompose', row,
                                               'demand_order.priority.confirmed')
        if not allowed:
            flash('任务分解被审批拦住：%s' % reason, 'error')
            return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
        try:
            created, pname = _create_wbs_tasks(row, pid, tasks)
        except RuntimeError as e:
            _wf_gate_consume(gate_token, False, str(e))
            flash('任务分解失败：%s' % e, 'error')
            return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
        _wf_gate_consume(gate_token, True, '生成 WBS 任务 %d 条' % created)
        sets['wbs_project_id'] = pid
        sets['wbs_project_name'] = pname
        sets['wbs_task_count'] = created
        detail_extra = '，WBS 项目「%s」（#%s）生成 %d 条任务（待 WBS 确认）' % (pname, pid, created)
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
        if not (row['version_no'] or '').strip() or not (row['version_product'] or '').strip():
            flash('这张工单还没有正式排期。请先到版本规划纳入版本，再发起转测', 'error')
            return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
        sets['ready_test_at'] = _now()
    db.execute('UPDATE %s SET %s WHERE id=?' % (_t(L_ORDERS),
               ', '.join('%s=?' % k for k in sets)),
               tuple(sets.values()) + (order_id,))
    db.commit()
    detail = ADVANCE[action][0]
    if action == 'ready_test':
        detail += ('，版本 %s' % ((row['version_no'] or '') + ' / ' + (row['version_product'] or '')))
    if action == 'decompose':
        detail += detail_extra
    _tl(order_id, ADVANCE[action][1], detail)
    log_operation('demand_order', 'advance', '工单 %s → %s' % (row['no'] or order_id, target), operator=_my_name())
    if action == 'decompose':
        _wf('demand_order.task.decomposed', business_key=row['no'] or 'D%d' % order_id, title=row['title'],
            record_id=order_id, context={'no': row['no'], 'wbs_project_id': pid,
                                         'task_count': created})
    if action == 'ready_test':
        _wf('demand_order.dev.ready_test', business_key=row['no'] or 'D%d' % order_id, title=row['title'],
            record_id=order_id, context={'no': row['no'], 'version_no': row['version_no'],
                                         'version_product': row['version_product'],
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
    version_no = (row['version_no'] or '').strip()
    if version_no:
        flash('工单已排入版本「%s / %s」，不能直接关闭。请先到版本规划把需求移出版本，'
              '或在需求池标记不做' % (row['version_product'] or '未记录产品', version_no), 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))
    reason = _form('close_reason')
    if not reason:
        flash('请填写关闭原因', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))
    db = get_db()
    db.execute('UPDATE %s SET status=?, close_reason=?, close_source=?, updated_at=? WHERE id=?'
               % _t(L_ORDERS),
               (STATUS_CLOSED, reason, CLOSE_SOURCE_MANUAL, _now(), order_id))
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
    tr = _transfer_of(order_id)
    if tr and not int(tr['superseded'] or 0):
        flash('这张工单已经发起过转测，如需重测请先退回开发再重新发起', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
    if request.method == 'GET':
        scheme = _current_scheme(order_id)
        pts = [x.strip() for x in ((scheme['qa_test_points'] if scheme else '') or '').splitlines() if x.strip()]
        scope = (scheme['test_scope'] if scheme else '') or ''
        dft_source = '回归缺陷' if scope == '回归缺陷' else '新增设计'
        if row['demand_type'] == '缺陷修复' and not scope:
            dft_source = '回归缺陷'
        return render_template('do_transfer.html', row=row, scheme=scheme, points=pts,
                               qt_base=QT_BASE_URL,
                               qt_priorities=QT_PRIORITIES, qt_req_types=QT_REQ_TYPES,
                               qt_sources=QT_SOURCES, qt_system_types=QT_SYSTEM_TYPES,
                               qt_modules=QT_MODULES,
                               default_priority=QT_PRIORITY_MAP.get(row['priority'], '中'),
                               default_req_type='性能' if row['demand_type'] == '性能优化' else '功能',
                               default_source=dft_source)

    version_no = (row['version_no'] or '').strip()
    if not version_no or not (row['version_product'] or '').strip():
        flash('这张工单还没有正式排期。请先到版本规划纳入版本，再发起转测', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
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

    allowed, reason, gate_token, gate_code = _wf_gate('demand_order.test.submit', row, 'demand_order.dev.ready_test')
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
            'title': row['title'],
            'description': ((row['description'] or '') +
                            ('\n\n【测试范围】' + (scheme['test_scope'] or '') if scheme and scheme['test_scope'] else ''))[:2000],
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


# ---------------------------------------------------------------- 需求完成确认（验收）
# 转测结论出来后不能直接入库：由需求方（提出人/牵头人）确认「这条需求是否真的被响应了」，
# 通过才进「验收通过」→ 入库；不通过退回开发重做。
@blueprint.route('/<int:order_id>/accept', methods=['POST'])
def accept(order_id):
    _ensure_tables()
    row = _get(order_id)
    if row['status'] != '待验收确认':
        flash('只有「待验收确认」的工单能做需求完成确认（当前：%s）' % row['status'], 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
    me = _me()
    if not (_is_admin() or _same_user(me, row['owner']) or _same_user(me, row['proposer'])
            or _same_user(me, row['created_by'])):
        flash('只有需求提出人、牵头人或管理员可以确认需求是否完成', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
    result = _form('result')
    note = _form('accept_note')
    if result not in ('pass', 'rework'):
        flash('请选择「确认完成」或「未达成需求」', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
    if not note:
        flash('验收结论必须写清楚（对照验收标准逐条说是否达成）', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
    allowed, reason, gate_token, gate_code = _wf_gate('demand_order.acceptance.confirm', row,
                                           'demand_order.test.passed')
    if not allowed:
        flash('需求完成确认被审批拦住：%s' % reason, 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
    db = get_db()
    target = '验收通过' if result == 'pass' else '开发中'
    db.execute('UPDATE %s SET status=?, accept_result=?, accept_note=?, accept_by=?, accept_at=?, '
               'updated_at=? WHERE id=?' % _t(L_ORDERS),
               (target, '达成' if result == 'pass' else '未达成', note, _my_name(), _now(), _now(), order_id))
    if result != 'pass':
        db.execute('UPDATE %s SET superseded=1 WHERE order_id=?' % _t(L_TRANSFERS), (order_id,))
    db.commit()
    _wf_gate_consume(gate_token, True, '验收结论 %s' % ('达成' if result == 'pass' else '未达成'))
    _tl(order_id, '需求完成确认' if result == 'pass' else '验收未通过，退回开发', note)
    log_operation('demand_order', 'accept',
                  '工单 %s 验收%s' % (row['no'] or order_id, '通过' if result == 'pass' else '退回'),
                  operator=_my_name())
    _wf('demand_order.acceptance.passed', business_key=row['no'] or 'D%d' % order_id, title=row['title'],
        record_id=order_id, context={'no': row['no'], 'result': 'pass' if result == 'pass' else 'rework',
                                     'version_no': row['version_no'], 'accept_by': _my_name()})
    flash('已确认需求完成，可进入入库' if result == 'pass' else '已标记未达成，退回开发重做', 'success')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))


@blueprint.route('/<int:order_id>/stock_in', methods=['POST'])
def stock_in(order_id):
    """验收通过 → 申请入库。先过审批门禁（与评审并行），再落状态。

    入库字段（v16.0.6.0 按业务要求补全）：库位、接收人、包路径、一句说明。
    """
    _ensure_tables()
    row = _get(order_id)
    if row['status'] != '验收通过':
        flash('只有「验收通过」的工单才能申请入库（当前：%s）' % row['status'], 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
    if not _can_edit(row):
        flash('你没有申请入库的权限', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
    note = _form('stock_note')
    location = _form('stock_location')
    receiver = _form('stock_receiver')
    package = _form('package_path')
    if not location or not receiver or not package:
        flash('库位、接收人、包路径都要填（入库要能追到实物/文件落在哪）', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
    allowed, reason, gate_token, gate_code = _wf_gate(
        'demand_order.stock.in', row, 'demand_order.stock.in', require=True)
    if not allowed:
        if gate_code == 'no_instance':
            started, msg = _wf_start_approval('demand_order.stock.in', row, {
                'no': row['no'], 'version_no': row['version_no'], 'build_no': row['build_no'],
                'stock_location': location, 'stock_receiver': receiver, 'package_path': package})
            flash(msg, 'success' if started else 'error')
        else:
            flash('入库被审批拦住：%s' % reason, 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
    db = get_db()
    db.execute('UPDATE %s SET status=?, stock_location=?, stock_receiver=?, package_path=?, stock_at=?, '
               'updated_at=? WHERE id=?' % _t(L_ORDERS),
               ('已入库', location, receiver, package, _now(), _now(), order_id))
    db.commit()
    _wf_gate_consume(gate_token, True, '工单 %s 入库 %s' % (row['no'] or order_id, location))
    _tl(order_id, '入库', '库位 %s；接收人 %s；包 %s；版本 %s / 构建 %s%s'
        % (location, receiver, package, row['version_no'] or '—', row['build_no'] or '—',
           ('；' + note) if note else ''))
    log_operation('demand_order', 'stock_in', '工单 %s 入库 %s' % (row['no'] or order_id, location),
                  operator=_my_name())
    # 入库事件已由提交前的审批实例承接，这里不再事后补发，避免造出第二个审批实例
    flash('已入库', 'success')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))


@blueprint.route('/<int:order_id>/stock_out', methods=['POST'])
def stock_out(order_id):
    """已入库 → 申请出库。出库本身也要审批：门禁走 demand_order.stock.out 事件。

    口径与入库一致：配了规则且实例在跑就拦；没配规则按「节点走通即无意见」放行。
    """
    _ensure_tables()
    row = _get(order_id)
    if row['status'] != '已入库':
        flash('只有「已入库」的工单才能申请出库（当前：%s）' % row['status'], 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
    if not _can_edit(row):
        flash('你没有申请出库的权限', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
    receiver = _form('out_receiver')
    destination = _form('out_destination')
    note = _form('out_note')
    if not receiver or not destination:
        flash('领用人和出库去向都要填（要能追到谁领走、去了哪里）', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
    vstatus, _vp = _version_state(row)
    if vstatus and vstatus not in ('已发布', '已归档'):
        flash('版本 %s 当前是「%s」，未发布不能出库' % (row['version_no'], vstatus), 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
    allowed, reason, gate_token, gate_code = _wf_gate(
        'demand_order.stock.out', row, 'demand_order.stock.out', require=True)
    if not allowed:
        if gate_code == 'no_instance':
            started, msg = _wf_start_approval('demand_order.stock.out', row, {
                'no': row['no'], 'version_no': row['version_no'], 'build_no': row['build_no'],
                'stock_location': row['stock_location'], 'package_path': row['package_path'],
                'out_receiver': receiver, 'out_destination': destination, 'out_note': note})
            flash(msg, 'success' if started else 'error')
        else:
            flash('出库被审批拦住：%s' % reason, 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='dev'))
    db = get_db()
    db.execute('UPDATE %s SET status=?, out_receiver=?, out_destination=?, out_note=?, out_at=?, '
               'updated_at=? WHERE id=?' % _t(L_ORDERS),
               ('已出库', receiver, destination, note, _now(), _now(), order_id))
    db.commit()
    _wf_gate_consume(gate_token, True, '工单 %s 出库 → %s' % (row['no'] or order_id, destination))
    _tl(order_id, '出库', '领用人 %s；去向 %s%s'
        % (receiver, destination, ('；' + note) if note else ''))
    log_operation('demand_order', 'stock_out', '工单 %s 出库 → %s' % (row['no'] or order_id, destination),
                  operator=_my_name())
    # 出库事件已由提交前的审批实例承接，这里不再事后补发，避免造出第二个审批实例
    flash('已出库', 'success')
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
    target = '待验收确认' if result == 'pass' else '开发中'
    db = get_db()
    db.execute('UPDATE %s SET status=?, updated_at=? WHERE id=?' % _t(L_ORDERS),
               (target, _now(), order_id))
    if result != 'pass':
        # 退回：这次转测作废，允许改完重新发起
        db.execute('UPDATE %s SET superseded=1 WHERE order_id=?' % _t(L_TRANSFERS), (order_id,))
    db.commit()
    _tl(order_id, '转测结论通过，待需求方验收' if result == 'pass' else '转测退回',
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
        elif status == '待优先级确认':
            if not any(x in me_alias for x in (r['owner'], r['created_by'])):
                continue
            who = '优先级最终确认'
        elif status in ('待方案锁定', '方案已锁定'):
            if not any(x in me_alias for x in (r['owner'], r['created_by'])):
                continue
            who = '方案锁定' if status == '待方案锁定' else '任务分解'
        elif status == '待验收确认':
            if not any(x in me_alias for x in (r['owner'], r['proposer'], r['created_by'])):
                continue
            who = '需求完成确认'
        elif status == '验收通过':
            if not any(x in me_alias for x in (r['owner'], r['dev_owner'], r['created_by'])):
                continue
            who = '待入库'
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
            'title': (r['title'] or '未命名需求'),
            'project': '需求工单',
            'code': r['no'] or ('#' + str(r['id'])),
            'action': who,
            'status': status,
            'todo': who,
            'due': due,
            'days_left': days,
            'level': level,
            'url': '/demand_orders/%d?tab=%s' % (
                r['id'],
                'overview' if status in ('待优先级确认', '待验收确认', '验收通过')
                else ('scheme' if status in ('待方案锁定', '方案已锁定') else 'dev')),
        })
    order = {'overdue': 0, 'soon': 1, 'near': 2, 'later': 3, 'none': 4}
    todos.sort(key=lambda x: (order.get(x['level'], 9), x['days_left'] if x['days_left'] is not None else 9999))
    return todos
