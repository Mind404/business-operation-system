# -*- coding: utf-8 -*-
"""锁定变更审批内核（v17.8.28.0）

业务对象一旦锁定/冻结，普通用户不能直接修改，只能提交「解除锁定申请」；
系统管理员或业务管理员审批通过后，才获得一次限时修改窗口，改完必须重新锁定。

这一层只做三件事：
1. 申请单的存取（放在平台主库，跨插件可统一审批）；
2. 状态机：待审批 → 已通过 / 已驳回 / 已取消 / 已使用 / 已失效；
3. 审批通过时调用各插件注册的执行器（grant 或解冻事实），执行器失败则审批不生效。

审批页在平台「变更审批」入口，需求工单、版本规划只负责提交申请和展示自己的申请状态。
"""
try:
    from timeutil import now_str as _bos_now
    from timeutil import today_str as _bos_today
    from timeutil import fmt as bos_fmt
    from timeutil import TS as BOS_TS
except ImportError:
    from app.timeutil import now_str as _bos_now, today_str as _bos_today, fmt as bos_fmt, TS as BOS_TS
import json
import sqlite3
import threading
from datetime import datetime, timedelta

from flask import current_app

# v17.9.49.0 性能：锁定状态在页面上会被查十几次（每个插件入口一个徽标），
# 旧实现每次都新建连接并在同一条连接上跑 CREATE TABLE / CREATE INDEX。
# 建表语句即使已存在也要取一次写锁，20 人同时刷新就等于持续抢锁——
# 表现为「有的页面偶尔卡 1~3 秒」。改为：进程内建表只做一次，连接请求内复用。
_LOCAL = threading.local()
_TABLE_READY = {'done': False}
_LOCAL_LOCK = threading.Lock()


class _KeepOpenConnection(object):
    """连接包装：调用方 close() 变空操作，句柄归属请求或线程，不在这里释放。"""
    __slots__ = ('_wrap_con',)

    def __init__(self, con):
        object.__setattr__(self, '_wrap_con', con)

    def close(self):
        return None

    def __getattr__(self, name):
        return getattr(self._wrap_con, name)

    def __setattr__(self, name, value):
        setattr(self._wrap_con, name, value)

    def __enter__(self):
        self._wrap_con.__enter__()
        return self

    def __exit__(self, *exc):
        return self._wrap_con.__exit__(*exc)

TABLE = 'lock_change_requests'

KIND_LABELS = {
    'demand_scheme_unlock': '解除需求方案锁定',
    'demand_test_plan_unlock': '解除测试方案锁定',
    'version_scope_unfreeze': '解除版本需求冻结',
}

STATUS_PENDING = '待审批'
STATUS_APPROVED = '已通过'
STATUS_REJECTED = '已驳回'
STATUS_CANCELED = '已取消'
STATUS_USED = '已使用'
STATUS_EXPIRED = '已失效'

ACTIVE_STATUSES = (STATUS_APPROVED,)


def _now():
    return _bos_now()


def _con():
    # 请求内复用平台主库的请求级连接（plugin_system._main_db 已按请求缓存），
    # 后台线程/启动阶段退回本线程一条常驻连接。
    try:
        from flask import has_request_context
        if has_request_context():
            import plugin_system
            return _KeepOpenConnection(plugin_system._main_db())
    except Exception:
        pass
    con = getattr(_LOCAL, 'con', None)
    if con is None:
        con = sqlite3.connect(current_app.config['DATABASE'], timeout=10.0)
        con.row_factory = sqlite3.Row
        con.execute('PRAGMA busy_timeout = 10000')
        _LOCAL.con = con
    return _KeepOpenConnection(con)


def ensure_table(con=None):
    own = con is None
    if own:
        con = _con()
    if not _TABLE_READY['done']:
        with _LOCAL_LOCK:
            if not _TABLE_READY['done']:
                con.execute('''CREATE TABLE IF NOT EXISTS %s (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL,
        plugin TEXT DEFAULT '',
        target_id INTEGER DEFAULT 0,
        target_key TEXT DEFAULT '',
        title TEXT DEFAULT '',
        reason TEXT DEFAULT '',
        extra TEXT DEFAULT '',
        status TEXT DEFAULT '待审批',
        requester TEXT DEFAULT '',
        requester_role TEXT DEFAULT '',
        reviewer TEXT DEFAULT '',
        review_comment TEXT DEFAULT '',
        valid_until TEXT DEFAULT '',
        used_at TEXT DEFAULT '',
        created_at TEXT DEFAULT (datetime('now','localtime')),
        reviewed_at TEXT DEFAULT ''
    )''' % TABLE)
                con.execute('CREATE INDEX IF NOT EXISTS idx_lock_req_status ON %s(status, kind)' % TABLE)
                con.execute('CREATE INDEX IF NOT EXISTS idx_lock_req_target ON %s(kind, target_key)' % TABLE)
                try:
                    con.commit()
                except Exception:
                    pass
                _TABLE_READY['done'] = True
    if own:
        try:
            con.commit()
        except Exception:
            pass
        con.close()


def submit_request(kind, plugin, target_id, target_key, title, reason, requester,
                   requester_role='', extra=None):
    """提交申请。同一对象同一类型只允许一条待审批，避免管理员看到重复单。"""
    ensure_table()
    con = _con()
    try:
        dup = con.execute(
            'SELECT id FROM %s WHERE kind=? AND target_key=? AND status=? ORDER BY id DESC LIMIT 1'
            % TABLE, (kind, target_key, STATUS_PENDING)).fetchone()
        if dup:
            return False, '这条对象已有待审批的解除申请（#%s），请等管理员处理后再提交' % dup['id'], dup['id']
        cur = con.execute(
            'INSERT INTO %s (kind, plugin, target_id, target_key, title, reason, extra, requester, requester_role) '
            'VALUES (?,?,?,?,?,?,?,?,?)' % TABLE,
            (kind, plugin, int(target_id or 0), target_key, title, reason,
             json.dumps(extra or {}, ensure_ascii=False), requester, requester_role))
        con.commit()
        return True, '解除申请已提交，等待管理员审批', cur.lastrowid
    finally:
        con.close()


def get_request(req_id):
    ensure_table()
    con = _con()
    try:
        row = con.execute('SELECT * FROM %s WHERE id=?' % TABLE, (req_id,)).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


def list_requests(status=None, kind=None, plugin=None, target_key=None, limit=200):
    ensure_table()
    con = _con()
    try:
        sql = 'SELECT * FROM %s WHERE 1=1' % TABLE
        args = []
        if status:
            sql += ' AND status=?'
            args.append(status)
        if kind:
            sql += ' AND kind=?'
            args.append(kind)
        if plugin:
            sql += ' AND plugin=?'
            args.append(plugin)
        if target_key:
            sql += ' AND target_key=?'
            args.append(target_key)
        sql += ' ORDER BY id DESC LIMIT ?'
        args.append(max(1, min(int(limit or 200), 1000)))
        return [dict(r) for r in con.execute(sql, tuple(args)).fetchall()]
    finally:
        con.close()


def pending_count():
    try:
        ensure_table()
        con = _con()
        try:
            return con.execute('SELECT COUNT(1) FROM %s WHERE status=?'
                               % TABLE, (STATUS_PENDING,)).fetchone()[0]
        finally:
            con.close()
    except Exception:
        return 0


def latest_for_target(kind, target_key):
    rows = list_requests(kind=kind, target_key=target_key, limit=1)
    return rows[0] if rows else None


def pending_for_target(kind, target_key):
    rows = list_requests(status=STATUS_PENDING, kind=kind, target_key=target_key, limit=1)
    return rows[0] if rows else None


def active_for_target(kind, target_key):
    """当前有效的已通过申请（有修改窗口且未使用、未过期）。"""
    row = list_requests(status=STATUS_APPROVED, kind=kind, target_key=target_key, limit=1)
    if not row:
        return None
    row = row[0]
    valid_until = (row.get('valid_until') or '').strip()
    if valid_until and valid_until < _now():
        expire_request(row['id'])
        return None
    return row


def mark_used(req_id):
    if not req_id:
        return
    ensure_table()
    con = _con()
    try:
        con.execute('UPDATE %s SET status=?, used_at=? WHERE id=? AND status=?'
                    % TABLE, (STATUS_USED, _now(), req_id, STATUS_APPROVED))
        con.commit()
    finally:
        con.close()


def expire_request(req_id):
    ensure_table()
    con = _con()
    try:
        con.execute('UPDATE %s SET status=? WHERE id=? AND status=?'
                    % TABLE, (STATUS_EXPIRED, req_id, STATUS_APPROVED))
        con.commit()
    finally:
        con.close()


def cancel_request(req_id, requester):
    ensure_table()
    con = _con()
    try:
        row = con.execute('SELECT * FROM %s WHERE id=?' % TABLE, (req_id,)).fetchone()
        if not row:
            return False, '申请不存在'
        if row['status'] != STATUS_PENDING:
            return False, '只有待审批的申请可以撤回'
        if (row['requester'] or '') != (requester or ''):
            return False, '只能撤回自己提交的申请'
        con.execute('UPDATE %s SET status=? WHERE id=?' % TABLE, (STATUS_CANCELED, req_id))
        con.commit()
        return True, '申请已撤回'
    finally:
        con.close()


# ---------------------------------------------------------------- 执行器注册
_EXECUTORS = {}


def register_executor(kind):
    def deco(fn):
        _EXECUTORS[kind] = fn
        return fn
    return deco


def review_request(req_id, approve, reviewer, comment=''):
    """审批：通过先执行解锁事实，执行成功才落审批结果；驳回只落状态。

    返回 (ok, message)。
    """
    ensure_table()
    row = get_request(req_id)
    if not row or row['status'] != STATUS_PENDING:
        return False, '申请不存在或已被处理'
    if approve:
        fn = _EXECUTORS.get(row['kind'])
        if not fn:
            return False, '没有注册「%s」的执行器，审批未生效' % KIND_LABELS.get(row['kind'], row['kind'])
        try:
            ok, msg, payload = fn(row, reviewer)
        except Exception as exc:
            return False, '执行解锁失败：%s' % exc
        if not ok:
            return False, msg or '执行解锁失败'
        valid_until = (payload or {}).get('valid_until') or ''
        status = STATUS_APPROVED
    else:
        msg = '申请已驳回'
        valid_until = ''
        status = STATUS_REJECTED
    con = _con()
    try:
        con.execute('UPDATE %s SET status=?, reviewer=?, review_comment=?, reviewed_at=?, valid_until=? WHERE id=?'
                    % TABLE, (status, reviewer, comment or '', _now(), valid_until, req_id))
        con.commit()
    finally:
        con.close()
    try:
        from plugin_system import log_operation
        log_operation(row.get('plugin') or 'platform', '锁定变更审批',
                      '#%s %s · %s → %s%s' % (req_id, row.get('title') or '', row.get('kind'),
                                              status, ('：' + comment) if comment else ''),
                      operator=reviewer or '')
    except Exception:
        pass
    return True, msg


def grant_window_hours():
    try:
        return max(1, min(int(current_app.config.get('LOCK_UNLOCK_HOURS', 72)), 24 * 30))
    except Exception:
        return 72


def grant_until():
    return (datetime.now() + timedelta(hours=grant_window_hours())).strftime('%Y-%m-%d %H:%M:%S')
