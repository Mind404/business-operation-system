# -*- coding: utf-8 -*-
"""版本规划管理 · v16.0.7.0 瘦身版

职责边界（与「需求工单」分工）：
    需求工单：需求登记（全员）→ 评审出「做 / 不做」结论 → 优先级 → 方案 → WBS → 转测 → 验收 → 入库
    版本规划：只做版本这一层——版本清单、版本状态流转、需求排期（挂版本）、发布说明、客户矩阵

v16.0.7.0 删除（这些已由评审流程或流程本身取代）：
    需求过滤/评分（进规划池判定）、需求评估、车次日历、装车工作台/载重变更、
    7 项检查、四方签核、客户回告。旧数据表保留，页面提供「历史归档」只读查看。
"""
try:
    from timeutil import now_str as _bos_now
    from timeutil import today_str as _bos_today
    from timeutil import fmt as bos_fmt
    from timeutil import TS as BOS_TS
except ImportError:
    from app.timeutil import now_str as _bos_now, today_str as _bos_today, fmt as bos_fmt, TS as BOS_TS
from plugins import listkit
import csv
import io
import json
import os
import re
import sqlite3
import threading
import time
from datetime import date, datetime

import perms
try:  # v17.11.4.1：缺陷“算不算关闭”只认 status_rules，不再各写一份字符串比较
    from status_rules import defect_closed, defect_open
except ImportError:
    from app.status_rules import defect_closed, defect_open
from flask import (Response, abort, flash, jsonify, redirect, render_template, request, send_file, session, url_for)

from plugin_system import create_plugin_table, get_db, get_plugin_db
from plugins.base import make_blueprint
import lock_service
from demand_status import (CLOSE_SOURCE_LABELS, CLOSE_SOURCE_RELEASE_AUTO, CLOSE_SOURCE_VERSION, DONE_STATUSES,
                           NORMAL_PLANNABLE_STATUSES, OPEN_STATUSES, PLANNABLE_STATUSES,
                           PLAN_BUCKET_HINTS, PLAN_BUCKETS, PLAN_BUCKET_TAG, PLAN_EXCLUDED,
                           PLANNING_READY_STATUSES, PRE_PLAN_STATUSES, RISK_PLANNABLE_STATUSES,
                           STATUS_CLOSED, STATUS_HOLD, missing_plan_fields, blocking_plan_fields,
                           plan_bucket_info)
from version_chain import reconcile_version_status, version_snapshot, wbs_summary

blueprint = make_blueprint('version_plan', __name__)

# 版本详情是读多写少的长页面：需求分组、测试汇总、WBS 汇总每次刷新都会跨插件查库。
# 这里只缓存 45 秒的聚合结果，任何 POST 主动失效，避免写操作后仍展示旧数据。
_DETAIL_READ_CACHE = {}
_DETAIL_READ_LOCK = threading.RLock()


def _detail_cached(key, builder, ttl=45.0):
    now = time.monotonic()
    with _DETAIL_READ_LOCK:
        hit = _DETAIL_READ_CACHE.get(key)
        if hit and hit[0] > now:
            return hit[1]
        value = builder()
        _DETAIL_READ_CACHE[key] = (now + ttl, value)
        return value


def clear_version_detail_cache():
    with _DETAIL_READ_LOCK:
        _DETAIL_READ_CACHE.clear()


@blueprint.before_app_request
def _invalidate_version_detail_on_write():
    # 版本详情的数据来自需求工单、WBS、部门测试等多个插件；任一写请求都可能改变
    # 需求状态、批次或 WBS 汇总，统一清空比逐入口埋点更不容易漏。
    if request.method == 'POST':
        clear_version_detail_cache()


PID = 'version_plan'

L_PRODUCTS = 'version_plan_products'
L_VERSIONS = 'version_plan_versions'
L_CUSTOMERS = 'version_plan_customers'
L_RELEASES = 'version_plan_releases'
L_LOGS = 'version_plan_logs'
L_POOL = 'version_plan_pool'

_T = {}

VERSION_STATUS = ['规划中', '已冻结', '开发中', '测试中', '待发布评审', '已发布', '已归档']
PLAN_STATES = list(PLAN_BUCKETS)
PLAN_STATE_TAG = dict(PLAN_BUCKET_TAG)
VERSION_TYPE = ['迭代', '热修复', '客户定制']
VERSION_FLOW = {
    '规划中': ['已冻结'],
    '已冻结': ['开发中'],
    '开发中': ['测试中'],
    '测试中': [],
    '待发布评审': [],
    '已发布': ['已归档'],
    '已归档': [],
}
STATUS_TAG = {'规划中': 't-plan', '已冻结': 't-hold', '开发中': 't-pool',
              '测试中': 't-wait', '待发布评审': 't-wait', '已发布': 't-done', '已归档': 't-no'}

# 需求工单状态（跨库展示用，按工单插件的状态机）
# 清单统一来自 app/demand_status.py，本插件不再手抄一份。
ORDER_OPEN = list(OPEN_STATUSES)
ORDER_DONE = list(DONE_STATUSES)
# 可排期：方案已锁定/任务分解中，外加开发后无版本的历史风险项；
# 待评审/待优先级确认/待方案锁定不在这里放行。
# 开发中及以后没有版本号的历史数据，也允许纳入，但页面标「补排期风险」并需显式确认。
ORDER_PLANNABLE = list(PLANNABLE_STATUSES)
ORDER_NORMAL = list(NORMAL_PLANNABLE_STATUSES)
ORDER_RISK = list(RISK_PLANNABLE_STATUSES)
# v17 需求状态已收口；老池子里的「开发中/构建/转测/入库」统一回到「交付中」。
V17_ORDER_STATUSES = {'待评审', '待优先级确认', '待方案', '待测试方案', '方案已定', '交付中',
                      '待验收确认', '验收通过', '已发布', '已关闭'}


def _normalize_prior(prior):
    prior = (prior or '').strip()
    if prior == STATUS_HOLD or not prior:
        return '待方案'
    return prior if prior in V17_ORDER_STATUSES else '交付中'

DDL = [
    (L_PRODUCTS, '''CREATE TABLE IF NOT EXISTS version_plan_products (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL UNIQUE,
        owner TEXT DEFAULT '',
        status TEXT DEFAULT '启用',
        description TEXT DEFAULT '',
        created_at TEXT,
        updated_at TEXT)''' ),
    (L_CUSTOMERS, '''CREATE TABLE IF NOT EXISTS version_plan_customers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        current_version_no TEXT DEFAULT '',
        integrating_version_no TEXT DEFAULT '',
        custom_branch_no TEXT DEFAULT '',
        merge_target_no TEXT DEFAULT '',
        merge_deadline TEXT DEFAULT '',
        contact TEXT DEFAULT '',
        note TEXT DEFAULT '',
        product_code TEXT DEFAULT '',
        created_at TEXT,
        updated_at TEXT)''' ),
    (L_VERSIONS, '''CREATE TABLE IF NOT EXISTS version_plan_versions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        version_no TEXT NOT NULL,
        vtype TEXT DEFAULT '迭代',
        product_code TEXT DEFAULT '',
        base_version_no TEXT DEFAULT '',
        freeze_date TEXT DEFAULT '',
        test_date TEXT DEFAULT '',
        release_date TEXT DEFAULT '',
        modules TEXT DEFAULT '',
        interface_change TEXT DEFAULT '',
        regression_scope TEXT DEFAULT '',
        known_issues TEXT DEFAULT '',
        target_customers TEXT DEFAULT '',
        upgrade_path TEXT DEFAULT '',
        merge_target_no TEXT DEFAULT '',
        merge_deadline TEXT DEFAULT '',
        rollback_plan TEXT DEFAULT '',
        status TEXT DEFAULT '规划中',
        frozen_at TEXT DEFAULT '',
        frozen_by TEXT DEFAULT '',
        unfreeze_log TEXT DEFAULT '',
        released_at TEXT DEFAULT '',
        release_type TEXT DEFAULT '',
        release_confirm_json TEXT DEFAULT '',
        regression_only INTEGER DEFAULT 0,
        regression_reason TEXT DEFAULT '',
        composition_snapshot TEXT DEFAULT '',
        composition_hash TEXT DEFAULT '',
        composition_confirmed_by TEXT DEFAULT '',
        composition_confirmed_at TEXT DEFAULT '',
        created_at TEXT,
        updated_at TEXT,
        UNIQUE(product_code, version_no))''' ),
    (L_RELEASES, '''CREATE TABLE IF NOT EXISTS version_plan_releases (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        version_no TEXT NOT NULL,
        product_code TEXT DEFAULT '',
        content TEXT DEFAULT '',
        status TEXT DEFAULT '草稿',
        rollback_plan TEXT DEFAULT '',
        created_at TEXT,
        updated_at TEXT,
        finalized_by TEXT DEFAULT '',
        UNIQUE(product_code, version_no))''' ),
    (L_LOGS, '''CREATE TABLE IF NOT EXISTS version_plan_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        obj_type TEXT DEFAULT '',
        obj_no TEXT DEFAULT '',
        action TEXT DEFAULT '',
        detail TEXT DEFAULT '',
        operator TEXT DEFAULT '',
        created_at TEXT)''' ),
    (L_POOL, '''CREATE TABLE IF NOT EXISTS version_plan_pool (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id INTEGER NOT NULL UNIQUE,
        product_code TEXT DEFAULT '',
        state TEXT DEFAULT '规划池',
        note TEXT DEFAULT '',
        prior_status TEXT DEFAULT '',
        decided_by TEXT DEFAULT '',
        created_at TEXT,
        updated_at TEXT)''' ),
]


# ---------------------------------------------------------------- 基础工具
_ENSURE_DONE = False
_ENSURE_LOCK = threading.Lock()


def _ensure():
    """建表/补列是进程级一次性工作。
    v17.9.49.0：旧实现没有完成标记，每个版本页请求都会重新走一遍
    create_plugin_table + 三个 ALTER 迁移（一次请求 6 次开库、多次取写锁），
    多进程多线程下会互相抢锁，用户侧看到的就是「隔一会儿卡一两秒」。"""
    global _ENSURE_DONE
    if _ENSURE_DONE:
        return
    with _ENSURE_LOCK:
        if _ENSURE_DONE:
            return
        for logical, ddl in DDL:
            if logical in _T:
                continue
            _T[logical] = create_plugin_table(PID, logical, ddl)
        _migrate_customers_product()
        _migrate_release_review()
        _migrate_pool_hold()
        _ENSURE_DONE = True


def _migrate_customers_product():
    """v17.8.3.2：客户表 product_code 在旧库/新库可能缺列。

    种子数据和多产品客户矩阵都按 product_code 归属；缺列会让新建客户直接 500。
    幂等补列，已有数据 product_code 为空，页面按“未归属产品”展示。
    """
    try:
        con = get_plugin_db(PID)
        cols = {r['name'] for r in con.execute('PRAGMA table_info(%s)' % _t(L_CUSTOMERS)).fetchall()}
        if 'product_code' not in cols:
            con.execute('ALTER TABLE %s ADD COLUMN product_code TEXT DEFAULT \'\'' % _t(L_CUSTOMERS))
            con.commit()
    except Exception:
        pass


_RELEASE_COLUMNS = [
    ('scope_frozen_at', "TEXT DEFAULT ''"),
    ('release_review_status', "TEXT DEFAULT '未提交'"),
    ('release_reviewer', "TEXT DEFAULT ''"),
    ('release_review_by', "TEXT DEFAULT ''"),
    ('release_review_at', "TEXT DEFAULT ''"),
    ('release_review_note', "TEXT DEFAULT ''"),
    ('release_review_submitted_by', "TEXT DEFAULT ''"),
    ('release_review_submitted_at', "TEXT DEFAULT ''"),
    ('release_review_submit_note', "TEXT DEFAULT ''"),
    ('release_type', "TEXT DEFAULT ''"),
    ('release_confirm_json', "TEXT DEFAULT ''"),
    ('regression_only', 'INTEGER DEFAULT 0'),
    ('regression_reason', "TEXT DEFAULT ''"),
    ('status_override', "TEXT DEFAULT ''"),
    ('composition_snapshot', "TEXT DEFAULT ''"),
    ('composition_hash', "TEXT DEFAULT ''"),
    ('composition_confirmed_by', "TEXT DEFAULT ''"),
    ('composition_confirmed_at', "TEXT DEFAULT ''"),
]


def _migrate_pool_hold():
    """v17.1：挂起写回需求唯一状态，版本池只保留 prior_status 供恢复。
    历史上「池子挂起、需求却在交付中」的 020 这类数据，在这里一次性对齐。
    """
    try:
        pcon = get_plugin_db(PID)
        dcon = get_plugin_db('demand_order')
    except Exception:
        return
    try:
        rows = pcon.execute('SELECT * FROM %s WHERE state=?' % _t(L_POOL), ('挂起',)).fetchall()
        fixed = 0
        for rec in rows:
            order = dcon.execute('SELECT * FROM demand_order_orders WHERE id=?',
                                 (rec['order_id'],)).fetchone()
            if not order or (order['status'] or '') == STATUS_HOLD:
                continue
            prior = _normalize_prior((rec['prior_status'] or '').strip() or (order['status'] or '').strip())
            pcon.execute('UPDATE %s SET prior_status=?, updated_at=? WHERE order_id=?'
                         % _t(L_POOL), (prior, _now(), rec['order_id']))
            dcon.execute('UPDATE demand_order_orders SET status=?, updated_at=? WHERE id=?',
                         (STATUS_HOLD, _now(), rec['order_id']))
            dcon.execute('INSERT INTO demand_order_timeline (order_id, action, detail, operator, created_at) '
                         'VALUES (?,?,?,?,?)',
                         (rec['order_id'], '版本规划挂起', '同步为需求状态「挂起」，原状态「%s」' % prior,
                          '系统迁移', _now()))
            fixed += 1
        pcon.commit()
        dcon.commit()
    except Exception:
        try:
            pcon.rollback()
            dcon.rollback()
        except Exception:
            pass
    finally:
        try:
            pcon.close()
            dcon.close()
        except Exception:
            pass


def _migrate_release_review():
    """v17：版本表补发布评审字段；老库幂等补列。"""
    try:
        con = get_plugin_db(PID)
    except Exception:
        return
    try:
        table = _t(L_VERSIONS)
        have = {r[1] for r in con.execute('PRAGMA table_info(%s)' % table).fetchall()}
        for name, ddl in _RELEASE_COLUMNS:
            if name not in have:
                con.execute('ALTER TABLE %s ADD COLUMN %s %s' % (table, name, ddl))
        # 已发布/已归档版本的历史发布说明不能还停在「草稿」。
        for v in con.execute('SELECT version_no, product_code, status, release_type FROM %s '
                             "WHERE status IN ('已发布','已归档')" % table).fetchall():
            con.execute('UPDATE %s SET status=?, updated_at=? WHERE version_no=? '
                        'AND COALESCE(product_code,"")=?'
                        % _t(L_RELEASES), (v['status'], _now(), v['version_no'],
                                           v['product_code'] or ''))
            if not (v['release_type'] or '').strip():
                con.execute('UPDATE %s SET release_type=? WHERE version_no=? '
                            'AND COALESCE(product_code,"")=?'
                            % table, ('完整发布', v['version_no'], v['product_code'] or ''))
        con.commit()
    except Exception:
        pass
    finally:
        try:
            con.close()
        except Exception:
            pass


def _t(logical):
    return _T.get(logical, logical)


def _now():
    return _bos_now()


def _today():
    return date.today().isoformat()


def _me():
    return session.get('username') or ''


def _my_name():
    return session.get('display_name') or _me()


def _is_guest():
    """访客只读：版本、需求池可看，但不能新建版本或改业务数据。"""
    return ((session.get('username') or '').lower().startswith('guest')
            or (session.get('user_role') or session.get('role') or '') == 'guest')


def _is_admin():
    # 平台登录写的是 session['user_role']；老代码读 session['role'] 导致永远判成非管理员，
    # 已发布版本改不了元数据、已冻结版本也解不了冻。两个都认，兼容外来登录态。
    return perms.is_admin()


def _is_platform_admin():
    """删除产品是平台管理员的纠错动作，普通管理员不参与。"""
    return perms.is_platform_admin()


def _me_aliases():
    """账号/姓名都可能被填进负责人字段，比较时都认。"""
    return {x for x in (session.get('username') or '', session.get('display_name') or '',
                        session.get('user_name') or '') if x}


def _product_row(code):
    """产品主数据在版本插件库；工作台请求的 get_db() 是主库，
    直接用它会把“产品负责人”查成空，发布提醒因此漏人。"""
    try:
        con = get_plugin_db(PID) or get_db()
        row = con.execute('SELECT * FROM %s WHERE code=?' % _t(L_PRODUCTS), (code or '',)).fetchone()
        return dict(row) if row else None
    except Exception:
        return None


def _can_manage_product(code):
    """产品负责人是版本动作的真实锚点；没有负责人时只有平台管理员可动。"""
    if _is_admin():
        return True
    p = _product_row(code)
    if not p:
        return False
    owner = (p.get('owner') or '').strip()
    return bool(owner and owner in _me_aliases())


def _can_manage_version(v):
    return bool(v and _can_manage_product(v.get('product_code') or ''))


def _owned_products():
    rows = _products()
    if _is_admin():
        return rows
    return [p for p in rows if (p.get('owner') or '').strip() in _me_aliases()]


def _all_products():
    """读权限：版本、需求池、测试任务都是公开业务，所有登录用户都能看到全部产品。"""
    return _products()


@blueprint.context_processor
def _vp_template_context():
    """新建版本只允许产品负责人发起；普通用户只读并提示联系对应负责人。"""
    try:
        can_create = bool(_owned_products()) and not _is_guest()
    except Exception:
        can_create = False
    return {'can_create_version': can_create, 'can_manage_versions': bool(_owned_products())}


def _form(key, default=''):
    return (request.form.get(key) or default).strip()


def _as_int(value, default=0):
    """表单数字参数坏值不抛 500，按默认值交给后续业务校验。"""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError, AttributeError):
        return default


def _log(obj_type, obj_no, action, detail=''):
    try:
        db = get_db()
        db.execute('INSERT INTO %s (obj_type, obj_no, action, detail, operator, created_at) VALUES (?,?,?,?,?,?)'
                   % _t(L_LOGS), (obj_type, obj_no, action, detail, _my_name(), _now()))
        db.commit()
    except Exception:
        pass


def _orders_db():
    """需求工单是独立库（data/demand_order.db），这里只跨库读写排期字段 version_no。"""
    try:
        return get_plugin_db('demand_order')
    except Exception:
        return None


def _orders(where='', params=()):
    con = _orders_db()
    if con is None:
        return []
    try:
        sql = ('SELECT id, no, title, status, priority, version_no, version_product, product_code, '
               'customer_name, contact_name, demand_type, owner, scheme_owner, expected_date, complete_date, '
               'created_at, updated_at, raised_at, level, source, source_ref, description, acceptance, '
               'accept_result, accept_by, accept_at, close_reason, close_source '
               'FROM demand_order_orders %s' % where)
        return [dict(r) for r in con.execute(sql, params).fetchall()]
    except Exception:
        return []
    finally:
        con.close()


def _orders_of_version(version_no, product_code=''):
    # 排期归属 = 产品 + 版本号（v16.0.7.1 按确认后的口径改）。
    # 工单上的 version_product 为空时按旧数据兼容：只按版本号匹配。
    if product_code:
        return _orders("WHERE COALESCE(version_no,'')=? AND "
                       "(COALESCE(version_product,'')='' OR version_product=?) ORDER BY id",
                       (version_no or '', product_code))
    return _orders("WHERE COALESCE(version_no,'')=? ORDER BY id", (version_no or '',))


def _composition_schemes(order_ids):
    """版本构成只读需求工单当前方案，不在版本页重复维护第二份。"""
    ids = [int(x) for x in (order_ids or []) if str(x).strip()]
    if not ids:
        return {}
    con = _orders_db()
    if con is None:
        return {}
    try:
        marks = ','.join('?' * len(ids))
        rows = con.execute(
            'SELECT * FROM demand_order_schemes WHERE order_id IN (%s) '
            'AND COALESCE(is_current,1)=1 ORDER BY id DESC' % marks, tuple(ids)).fetchall()
        out = {}
        for r in rows:
            d = dict(r)
            out.setdefault(int(d['order_id']), d)
        return out
    except Exception:
        return {}
    finally:
        try:
            con.close()
        except Exception:
            pass


def _version_composition(no, product=''):
    """版本详情“版本构成”：需求、模块、客户、修改范围、测试范围、未关闭缺陷自动汇总。"""
    import hashlib
    v = _get_version(no, product or None) or {}
    demands = _orders_of_version(no, product or '')
    schemes = _composition_schemes([d['id'] for d in demands])
    modules, customers, changes, tests, open_defects = [], [], [], [], []
    case_total = 0
    missing_changes = 0
    missing_tests = 0

    def add_unique(target, value):
        for piece in re.split(r'[，,、;；\n]+', value or ''):
            piece = piece.strip()
            if piece and piece not in target:
                target.append(piece)

    # v17.9.50.0：原来在需求循环里逐条查用例 —— 1050 条需求的版本要开 1050 次库、
    # 跑 1050 次联表查询（部门测试任务详情页实测 1074 次开库、2.3s）。
    # 改成一次性取回本版本相关用例，再在内存里按需求分组，口径完全不变。
    case_index = {}
    try:
        _dids = []
        _dnos = []
        for _d in demands:
            try:
                _dids.append(int(_d['id']))
            except Exception:
                pass
            _no = str(_d.get('no') or '').strip()
            if _no:
                _dnos.append(_no)
        if _dids or _dnos:
            _parts, _args = [], []
            if _dids:
                _m = ','.join('?' * len(_dids))
                _parts.append('c.demand_id IN (%s)' % _m)
                _args.extend(_dids)
                _parts.append('r.demand_id IN (%s)' % _m)
                _args.extend(_dids)
            if _dnos:
                _m = ','.join('?' * len(_dnos))
                _parts.append('c.demand_no IN (%s)' % _m)
                _args.extend(_dnos)
                _parts.append('r.demand_no IN (%s)' % _m)
                _args.extend(_dnos)
            _args.extend([product or '', product or ''])
            _sql = ('SELECT DISTINCT c.id,c.code,c.title,c.module,c.demand_id,c.demand_no,'
                    'r.demand_id AS rid,r.demand_no AS rno FROM qt_cases c '
                    'LEFT JOIN qt_requirements r ON r.id=c.requirement_id '
                    'WHERE c.deleted_at IS NULL AND (%s) '
                    'AND (COALESCE(c.product_code,"")=? OR COALESCE(c.product_code,"")="") '
                    'ORDER BY c.id' % ' OR '.join(_parts))
            _rows = get_plugin_db('dept_testing').execute(_sql, tuple(_args)).fetchall()
            for _r in _rows:
                _row = dict(_r)
                _case = {'id': _row.get('id'), 'code': _row.get('code'),
                         'title': _row.get('title'), 'module': _row.get('module')}
                for _key in (('id', _row.get('demand_id')), ('no', _row.get('demand_no')),
                             ('id', _row.get('rid')), ('no', _row.get('rno'))):
                    if _key[1] in (None, ''):
                        continue
                    try:
                        _k = (_key[0], int(_key[1]) if _key[0] == 'id' else str(_key[1]).strip())
                    except Exception:
                        _k = (_key[0], str(_key[1]).strip())
                    _bucket = case_index.setdefault(_k, [])
                    if _case['id'] not in [_x['id'] for _x in _bucket]:
                        _bucket.append(_case)
    except Exception:
        case_index = {}

    for d in demands:
        scheme = schemes.get(int(d['id'])) or {}
        try:
            import test_design
            summary = test_design.summary_for(d)
        except Exception:
            summary = {}
        # 需求工单的测试方案还没回写测试插件时，直接按 demand_id/单号补齐用例数与模块。
        if not (summary.get('cases') or []):
            try:
                rows = []
                _seen_ids = set()
                for _k in (('id', int(d['id'])), ('no', str(d.get('no') or '').strip())):
                    for _c in case_index.get(_k) or []:
                        if _c['id'] in _seen_ids:
                            continue
                        _seen_ids.add(_c['id'])
                        rows.append(dict(_c))
                rows.sort(key=lambda x: x.get('id') or 0)
                if rows:
                    summary['cases'] = rows
                    summary['case_count'] = len(rows)
                    summary['case_total'] = len(rows)
            except Exception:
                pass
        change = (scheme.get('change_scope') or summary.get('change_scope') or
                  scheme.get('dev_plan') or summary.get('dev_plan') or '').strip()
        if change:
            changes.append('%s %s：%s' % (d.get('no') or '#%s' % d['id'], d.get('title') or '', change[:1000]))
        else:
            missing_changes += 1
        test = (scheme.get('test_scope') or scheme.get('qa_test_points') or
                scheme.get('test_plan_note') or summary.get('test_scope') or
                summary.get('qa_test_points') or summary.get('test_plan_note') or '').strip()
        case_list = summary.get('cases') or []
        if not test and case_list:
            # 需求方案只写了测试点、用例已锁定但没有 test_scope 文本时，
            # “测试/回归范围”不能再判为缺失；直接用已关联用例生成可追溯摘要。
            labels = []
            for c in case_list[:8]:
                code = (c.get('code') or '#%s' % c.get('id') or '').strip()
                title = (c.get('title') or '').strip()
                labels.append(('%s %s' % (code, title)).strip())
            test = '已关联用例 %d 条：%s%s' % (
                len(case_list), '；'.join(labels),
                '；…' if len(case_list) > len(labels) else '')
        if test:
            tests.append('%s %s：%s' % (d.get('no') or '#%s' % d['id'], d.get('title') or '', test[:1000]))
        else:
            missing_tests += 1
        add_unique(customers, d.get('customer_name') or '')
        add_unique(modules, d.get('module') or '')
        for c in case_list:
            add_unique(modules, c.get('module') or '')
        case_total += int(summary.get('case_count') or 0)

    add_unique(modules, v.get('modules') or '')
    add_unique(customers, v.get('target_customers') or '')
    try:
        con = get_plugin_db('dept_testing')
        # 同一版本号可能出现在不同产品；用测试任务所属产品做隔离，避免跨产品串缺陷。
        # 没有测试任务归属的孤立缺陷不进入任何版本的“未关闭缺陷”，防止误挂。
        for r in con.execute(
                "SELECT d.bug_no,d.description,d.status,d.severity FROM qt_defects d "
                "JOIN qt_campaigns c ON c.id=d.campaign_id "
                "WHERE COALESCE(d.found_version,'')=? AND COALESCE(c.product_code,'')=? "
                "AND d.status NOT IN ('已关闭') "
                "ORDER BY d.id DESC LIMIT 30", (no or '', product or '')).fetchall():
            open_defects.append(dict(r))
        con.close()
    except Exception:
        pass

    base = {
        'version_no': no or '',
        'product_code': product or '',
        'demand_count': len(demands),
        'demand_ids': [int(d['id']) for d in demands],
        'modules': modules,
        'customers': customers,
        'changes': changes,
        'tests': tests,
        'case_total': case_total,
        'open_defects': open_defects,
        'base_version_no': v.get('base_version_no') or '',
        'freeze_date': v.get('freeze_date') or '',
        'test_date': v.get('test_date') or '',
        'release_date': v.get('release_date') or '',
    }
    # 缺陷状态是动态执行信息，不进“版本构成”指纹；否则关一个缺陷就提示构成变化。
    hash_base = {k: base[k] for k in ('version_no', 'product_code', 'demand_count', 'demand_ids',
                                      'modules', 'customers', 'changes', 'tests',
                                      'base_version_no', 'freeze_date', 'test_date', 'release_date')}
    raw = json.dumps(hash_base, ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha256(raw.encode('utf-8')).hexdigest()
    stored = (v.get('composition_hash') or '').strip()
    return dict(base, hash=digest, confirmed=bool(stored and stored == digest),
                confirmed_by=v.get('composition_confirmed_by') or '',
                confirmed_at=v.get('composition_confirmed_at') or '',
                changed=bool(stored and stored != digest),
                missing_change=missing_changes, missing_test=missing_tests,
                snapshot_raw=v.get('composition_snapshot') or '')



def _unplanned(product_code=None, limit=0):
    sql = "WHERE COALESCE(version_no,'')='' AND status IN (%s) " % ','.join("'%s'" % x for x in ORDER_PLANNABLE)
    params = []
    if product_code is not None:
        sql += "AND COALESCE(product_code,'')=? "
        params.append((product_code or '').strip())
    sql += "ORDER BY CASE priority WHEN '紧急' THEN 1 WHEN '高' THEN 2 WHEN '中' THEN 3 ELSE 4 END, id DESC"
    rows = _orders(sql, tuple(params))
    excluded = _plan_excluded_ids()
    rows = [r for r in rows if r['id'] not in excluded]
    return rows[:limit] if limit else rows


def _orders_by_ids(ids):
    """按 id 批量取工单；只用于建版本/纳入版本前的风险与权限校验。"""
    ids = [int(x) for x in (ids or []) if str(x).strip()]
    if not ids:
        return []
    marks = ','.join('?' * len(ids))
    return _orders('WHERE id IN (%s)' % marks, tuple(ids))


def _version_candidates(product_code):
    """新建版本/版本详情共用候选清单：只挡真正影响排期的字段。

    需求来源、业务价值缺失只作为提示，不能把方案已锁定、测试方案已固定的需求
    排除在版本候选之外；否则现场会以为“需求丢了”，又回去重复登记。
    """
    rows = _unplanned(product_code)
    result = []
    for d in rows:
        hard = blocking_plan_fields(d)
        if hard:
            continue
        d['missing'] = _demand_gate(d)
        d['hard_missing'] = hard
        d['risk'] = (d.get('status') or '') in ORDER_RISK
        result.append(d)
    return result


def _plan_map():
    try:
        return {r['order_id']: dict(r) for r in get_db().execute(
            'SELECT * FROM %s' % _t(L_POOL)).fetchall()}
    except Exception:
        return {}


def _plan_excluded_ids():
    """挂起/不做是版本规划层的决定，不能进入可排期队列。"""
    try:
        return {r['order_id'] for r in get_db().execute(
            "SELECT order_id FROM %s WHERE state IN ('挂起','不做')" % _t(L_POOL)).fetchall()}
    except Exception:
        return set()


def _version_status_map():
    """版本号 -> 版本状态，用于把已发布/已归档排期降级为灰色历史。"""
    try:
        con = get_db()
        rows = con.execute('SELECT version_no, product_code, status FROM %s' % _t(L_VERSIONS)).fetchall()
        return {(r['version_no'] or '', r['product_code'] or ''): (r['status'] or '') for r in rows}
    except Exception:
        return {}


def _plan_state(order, record=None, version_status='', missing=None):
    """兼容旧调用：只返回 5 桶名；完整原因用 plan_bucket_info。"""
    return plan_bucket_info(order, record, version_status=version_status, missing=missing)['bucket']


def _demand_gate(order):
    """规划池准入资料；与需求工单共用 demand_status.missing_plan_fields。"""
    return missing_plan_fields(order)


def _pool_record(order_id):
    return _plan_map().get(order_id)


def _upsert_pool(order_id, product_code, state, note='', prior_status=''):
    db = get_db()
    db.execute(
        'INSERT INTO %s (order_id, product_code, state, note, prior_status, decided_by, created_at, updated_at) '
        'VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(order_id) DO UPDATE SET state=excluded.state, '
        'note=excluded.note, prior_status=CASE WHEN excluded.prior_status<>\'\' THEN excluded.prior_status '
        'ELSE prior_status END, decided_by=excluded.decided_by, updated_at=excluded.updated_at'
        % _t(L_POOL), (order_id, product_code or '', state, note, prior_status, _my_name(), _now(), _now()))
    db.commit()


def _set_order_status(order_id, status, close_reason='', close_source=''):
    con = _orders_db()
    if con is None:
        return False
    try:
        con.execute('UPDATE demand_order_orders SET status=?, close_reason=?, close_source=?, updated_at=? '
                    'WHERE id=?',
                    (status, close_reason or '', close_source or '', _now(), order_id))
        con.commit()
        return True
    except Exception:
        try:
            con.rollback()
        except Exception:
            pass
        return False
    finally:
        con.close()


def _record_release_acceptance(order_id, reviewer):
    """发布评审确认闭环时，若老数据只有「验收通过」没有验收记录，补一条确认留痕。

    不伪造历史验收时间：只有 accept_result / accept_by / accept_at 全为空才补，
    补的是本次发布评审的确认人、时间和结论「达成」。
    """
    con = _orders_db()
    if con is None:
        return
    try:
        con.execute(
            'UPDATE demand_order_orders SET accept_result=?, accept_by=?, accept_at=?, updated_at=? '
            'WHERE id=? AND COALESCE(accept_result,"")="" '
            'AND COALESCE(accept_by,"")="" AND COALESCE(accept_at,"")=""',
            ('达成', reviewer or '发布评审', _now(), _now(), order_id))
        con.commit()
    except Exception:
        try:
            con.rollback()
        except Exception:
            pass
    finally:
        con.close()


def _order_timeline(order_id, action, detail):
    con = _orders_db()
    if con is None:
        return
    try:
        con.execute('INSERT INTO demand_order_timeline (order_id, action, detail, operator, created_at) '
                    'VALUES (?,?,?,?,?)', (order_id, action, detail, _my_name(), _now()))
        con.commit()
    except Exception:
        pass
    finally:
        con.close()


def _auto_close_released_demands(version_no, product_code, demands, operator='发布评审'):
    """版本发布评审通过后，自动关闭本版已满足（已验收）的需求。

    有条件发布时只关闭已验收的需求；未验收的仍留在需求工单，后续验收通过时
    由 sync_release_after_accept 再次触发自动关闭。这里按“总表”状态处理，
    不替未验收需求伪造关闭。
    """
    if not demands:
        return []
    con = _orders_db()
    if con is None:
        return []
    closed = []
    try:
        for d in demands:
            status = (d.get('status') or '').strip()
            if status == '已关闭':
                continue
            passed, _label = _demand_accept_state(d)
            if not passed:
                continue
            reason = '版本 %s 发布评审通过，需求已验收，系统自动关闭' % (version_no or '')
            # 老数据只有“验收通过”没有验收记录时，补本次发布评审的确认留痕。
            if not ((d.get('accept_result') or '').strip() or (d.get('accept_by') or '').strip()
                    or (d.get('accept_at') or '').strip()):
                con.execute('UPDATE demand_order_orders SET accept_result=?, accept_by=?, accept_at=? '
                            'WHERE id=?', ('达成', operator or '发布评审', _now(), int(d['id'])))
            con.execute('UPDATE demand_order_orders SET status=?, close_reason=?, close_source=?, '
                        'complete_date=?, updated_at=? WHERE id=?',
                        ('已关闭', reason, CLOSE_SOURCE_RELEASE_AUTO, _now(), _now(), int(d['id'])))
            con.execute('INSERT INTO demand_order_timeline (order_id, action, detail, operator, created_at) '
                        'VALUES (?,?,?,?,?)',
                        (int(d['id']), '版本发布自动关闭', '%s｜产品：%s' % (reason, product_code or ''),
                         operator or '发布评审', _now()))
            closed.append(int(d['id']))
        con.commit()
    except Exception:
        try:
            con.rollback()
        except Exception:
            pass
        return []
    finally:
        try:
            con.close()
        except Exception:
            pass
    return closed


def auto_close_all_released_demands():
    """一次性把历史已发布版本中已验收/已发布的需求转为已关闭。

    只处理版本状态为已发布/已归档且需求已满足的记录；未验收需求不动。
    启动时执行，幂等；用于 v17.9.16.7 之前已经发布、但停在“验收通过/已发布”的存量数据。
    """
    try:
        vdb = get_plugin_db('version_plan')
        versions = [dict(r) for r in vdb.execute(
            'SELECT version_no, product_code FROM %s WHERE status IN ("已发布","已归档")'
            % _t(L_VERSIONS)).fetchall()]
        vdb.close()
    except Exception:
        return 0
    closed = 0
    for v in versions:
        demands = _orders_of_version(v.get('version_no') or '', v.get('product_code') or '')
        closed += len(_auto_close_released_demands(v.get('version_no') or '',
                                                   v.get('product_code') or '', demands, '系统迁移'))
    return closed
def _same_no_count(version_no):
    try:
        return get_db().execute('SELECT COUNT(*) c FROM %s WHERE version_no=?'
                                % _t(L_VERSIONS), (version_no,)).fetchone()['c']
    except Exception:
        return 0


def _set_order_version(order_id, version_no, product_code=''):
    con = _orders_db()
    if con is None:
        return False
    try:
        con.execute('UPDATE demand_order_orders SET version_no=?, version_product=?, updated_at=? WHERE id=?',
                    (version_no, product_code or '', datetime.now().strftime('%Y-%m-%d %H:%M:%S'), order_id))
        con.commit()
        return True
    except Exception:
        try:
            con.rollback()
        except Exception:
            pass
        return False
    finally:
        con.close()


def _products():
    return [dict(r) for r in get_db().execute('SELECT * FROM %s ORDER BY code' % _t(L_PRODUCTS)).fetchall()]


def _product_map():
    return {p['code']: p for p in _products()}


def _customers():
    return [dict(r) for r in get_db().execute('SELECT * FROM %s ORDER BY name' % _t(L_CUSTOMERS)).fetchall()]


def _get_version(no, product=None):
    # 版本号不再全局唯一：同一版本号可以出现在不同产品下（如 NB 的 3.2.1 与 NB2 的 3.2.1），
    # 所以必须带产品编号定位；没带时优先取产品为空/最早建的那条，避免被后建的同名版本顶掉。
    # 版本库必须显式取：这个 helper 也会被需求工单等跨插件请求调用。
    db = get_plugin_db('version_plan')
    if product:
        row = db.execute('SELECT * FROM %s WHERE version_no=? AND COALESCE(product_code,"")=? '
                         'ORDER BY id LIMIT 1' % _t(L_VERSIONS), (no, product)).fetchone()
    else:
        rows = db.execute('SELECT * FROM %s WHERE version_no=? ORDER BY id' % _t(L_VERSIONS),
                          (no,)).fetchall()
        if len(rows) > 1:
            return None   # 同名版本跨产品，没带产品就不猜，避免打开/导出错产品的数据
        row = rows[0] if rows else None
    return dict(row) if row else None


def _ver_product():
    return (request.values.get('product') or '').strip()


def _release_of(version_no, product_code=''):
    row = get_plugin_db('version_plan').execute(
        'SELECT * FROM %s WHERE version_no=? AND COALESCE(product_code,"")=?'
        % _t(L_RELEASES), (version_no, product_code or '')).fetchone()
    return dict(row) if row else None


# ---------------------------------------------------------------- 工作台
@blueprint.route('/version_plan/')
def index():
    _ensure()
    db = get_db()
    # 首页默认不逐个版本重算全链路快照；写操作已 reconcile，需要强制对齐时点「刷新状态」。
    if request.args.get('refresh') == '1':
        for r in db.execute('SELECT version_no, product_code FROM %s' % _t(L_VERSIONS)).fetchall():
            reconcile_version_status(r['version_no'], r['product_code'] or '')
    versions = [dict(r) for r in db.execute('SELECT * FROM %s ORDER BY COALESCE(release_date,"9999"), version_no'
                                            % _t(L_VERSIONS)).fetchall()]
    stats = {s: sum(1 for v in versions if v['status'] == s) for s in VERSION_STATUS}
    # 一次性读出已排期需求，再按版本号分组，避免每个版本各做一次全表查询。
    # 8,000 条需求、20 个版本时，原逻辑会重复扫描 20 次；这里只扫描 1 次。
    scheduled = _orders()
    by_version = {}
    for o in scheduled:
        by_version.setdefault((o.get('version_no') or ''), []).append(o)
    for v in versions:
        vp = (v.get('product_code') or '')
        ds = by_version.get(v.get('version_no') or '', [])
        if vp:
            ds = [d for d in ds if not (d.get('version_product') or '') or d.get('version_product') == vp]
        v['demand_total'] = len(ds)
        v['demand_done'] = sum(1 for d in ds if d['status'] in ORDER_DONE)
    unplanned_all = _unplanned()
    queue = unplanned_all[:6]
    for d in queue:
        d['missing'] = _demand_gate(d)
    _, pool_counts = _pool_orders()
    return render_template('vp_index.html', active='index', versions=versions, stats=stats,
                           total=len(versions), queue=queue, unplanned_count=len(unplanned_all),
                           pool_counts=pool_counts, PLAN_STATES=PLAN_STATES,
                           products=_product_map(), STATUS_TAG=STATUS_TAG)


# ---------------------------------------------------------------- 需求池
PRIORITY_ORDER = {'紧急': 0, '高': 1, '中': 2, '低': 3}
BOARD_COL_CAP = 50


def _pool_data(product='', keyword=''):
    """需求池的可见范围与分层数据。

    返回 active（当前 5 桶）、history（已发布/归档的已排期）、excluded（不纳入规划）。
    主数量只统计 active；history / excluded 单独计数，页面灰色折叠。
    """
    # 读权限对全部登录用户开放：需求池是跨产品公共视图。动作仍由各产品负责人收口。
    allowed = {p['code'] for p in _products()}
    plans = _plan_map()
    vstatus = _version_status_map()
    active, history, excluded = [], [], []
    kw = (keyword or '').strip().lower()
    # v17.9.37.0：产品与关键词下推到 SQL，不再把整个需求库读进内存再逐行 in 判断。
    where, params = [], []
    if product:
        where.append("COALESCE(product_code,'')=?")
        params.append(product)
    _kw_sql, _kw_args = listkit.like_any(keyword, ['no', 'title', 'customer_name', 'source_ref', 'source'])
    if _kw_sql:
        where.append(_kw_sql)
        params.extend(_kw_args)
    _where_sql = ('WHERE ' + ' AND '.join(where)) if where else ''
    for o in _orders(_where_sql, tuple(params)):
        op = (o.get('product_code') or '').strip()
        if not _is_admin() and op not in allowed:
            continue
        if product and op != product:
            continue
        if kw and kw not in ' '.join([(o.get('no') or ''), (o.get('title') or ''),
                                      (o.get('customer_name') or ''), (o.get('source_ref') or ''),
                                      (o.get('source') or '')]).lower():
            continue
        plan = plans.get(o['id'])
        missing = _demand_gate(o)
        info = plan_bucket_info(
            o, plan,
            version_status=vstatus.get((o.get('version_no') or '',
                                        o.get('version_product') or o.get('product_code') or ''), ''),
            missing=missing)
        bucket = info['bucket']
        if not bucket:
            if info.get('excluded'):
                o.update({'plan_state': PLAN_EXCLUDED, 'plan_reason': info.get('reason') or '不纳入规划',
                          'plan_history': False, 'missing': missing,
                          'plan_note': (plan or {}).get('note') or '',
                          'plan_prior': (plan or {}).get('prior_status') or '',
                          'plan_source': o.get('close_source') or ''})
                excluded.append(o)
            continue
        o['plan_state'] = bucket
        o['plan_reason'] = info.get('reason') or ''
        o['plan_history'] = bool(info.get('history'))
        o['plan_note'] = (plan or {}).get('note') or ''
        o['plan_prior'] = (plan or {}).get('prior_status') or ''
        o['plan_source'] = o.get('close_source') or (
            CLOSE_SOURCE_VERSION if (plan or {}).get('state') == '不做' else '')
        o['missing'] = missing
        (history if o['plan_history'] else active).append(o)
    key = lambda x: (PLAN_STATES.index(x['plan_state']) if x['plan_state'] in PLAN_STATES else 9,
                     PRIORITY_ORDER.get(x.get('priority'), 9), -int(x.get('id') or 0))
    active.sort(key=key)
    history.sort(key=key)
    excluded.sort(key=key)
    counts = {s: 0 for s in PLAN_STATES}
    history_counts = {s: 0 for s in PLAN_STATES}
    for r in active:
        counts[r['plan_state']] = counts.get(r['plan_state'], 0) + 1
    for r in history:
        history_counts[r['plan_state']] = history_counts.get(r['plan_state'], 0) + 1
    return {'active': active, 'history': history, 'excluded': excluded,
            'counts': counts, 'history_counts': history_counts,
            'excluded_count': len(excluded)}


def _pool_orders(product='', keyword='', state=''):
    """兼容旧调用：只返回 active 与主计数。"""
    data = _pool_data(product=product, keyword=keyword)
    return data['active'], data['counts']


@blueprint.route('/version_plan/pool')
def pool():
    _ensure()
    state_arg = (request.args.get('state') or '').strip()
    state = state_arg or '规划池'
    if state not in PLAN_STATES + [PLAN_EXCLUDED]:
        state = '规划池'
    view = (request.args.get('view') or 'list').strip()
    if view not in ('list', 'board'):
        view = 'list'
    show_history = (request.args.get('history') or '') == '1'
    product = (request.args.get('product') or '').strip()
    keyword = (request.args.get('q') or '').strip()
    page = request.args.get('page', 1, type=int) or 1
    per = 20
    data = _pool_data(product=product, keyword=keyword)
    if not _is_admin() and product:
        allowed = {p['code'] for p in _products()}
        if product not in allowed:
            product = ''
            data = _pool_data(product=product, keyword=keyword)

    active, history, excluded = data['active'], data['history'], data['excluded']
    board_rows = {}
    counts = data['counts']
    history_counts = data['history_counts']
    # v17.8.3.2：默认落在“规划池”时，如果当前没有规划池需求，自动落到第一个有数的桶，
    # 避免首次进入需求池看到空页（数据里常见：全部已排期、待过滤有遗留）。
    if not state_arg and not counts.get(state):
        for _s in PLAN_STATES:
            if counts.get(_s):
                state = _s
                break
    if view == 'board':
        rows = active
        page, pages, total = 1, 1, len(active)
        # 每列最多渲染 50 张卡，超出用「还有 N 条 → 看列表」兜住，避免上千条时看板整页拖死。
        board_rows = {s: [r for r in active if r['plan_state'] == s][:BOARD_COL_CAP]
                      for s in PLAN_STATES}
    elif state == PLAN_EXCLUDED:
        rows = excluded
        total = len(rows)
        pages = max(1, (total + per - 1) // per)
        page = min(max(page, 1), pages)
        rows = rows[(page - 1) * per: page * per]
    else:
        rows = [r for r in active if r['plan_state'] == state]
        if state == '已排期' and show_history:
            rows = sorted(rows + history, key=lambda x: (
                PRIORITY_ORDER.get(x.get('priority'), 9), -int(x.get('id') or 0)))
        total = len(rows)
        pages = max(1, (total + per - 1) // per)
        page = min(max(page, 1), pages)
        rows = rows[(page - 1) * per: page * per]
    return render_template('vp_pool.html', active='pool', state=state, product=product, q=keyword,
                           view=view, show_history=show_history,
                           rows=rows, history_rows=history, excluded_rows=excluded,
                           counts=counts, history_counts=history_counts,
                           excluded_count=data['excluded_count'],
                           total=total, page=page, pages=pages, board_rows=board_rows,
                           board_col_cap=BOARD_COL_CAP,
                           products=_products(),
                           PLAN_STATES=PLAN_STATES, PLAN_STATE_TAG=PLAN_STATE_TAG,
                           PLAN_BUCKET_HINTS=PLAN_BUCKET_HINTS,
                           PLAN_EXCLUDED=PLAN_EXCLUDED,
                           PRIORITIES=['紧急', '高', '中', '低'],
                           close_source_labels=CLOSE_SOURCE_LABELS,
                           is_admin=_is_admin(), can_manage=_owned_products())


def _pool_action_guard(order_id, action_label):
    """挂起/不做只允许从规划池发起，且不能对已排期需求操作。"""
    o = (_orders("WHERE id=?", (order_id,)) or [None])[0]
    if not o:
        flash('需求工单不存在', 'error')
        return None, redirect(url_for('version_plan.pool', state='规划池'))
    if not _can_manage_product(o.get('product_code') or ''):
        flash('你不是产品「%s」的负责人，不能%s这条需求'
              % (o.get('product_code') or '未指定', action_label), 'error')
        return None, redirect(url_for('version_plan.pool', state='规划池',
                                      product=o.get('product_code') or ''))
    if (o.get('version_no') or '').strip():
        flash('这条需求已经排入版本，要先从版本移出，才能%s' % action_label, 'error')
        return None, redirect(url_for('version_plan.pool', state='已排期',
                                      product=o.get('product_code') or ''))
    info = plan_bucket_info(o, _pool_record(order_id), missing=_demand_gate(o))
    if info.get('bucket') != '规划池':
        flash('只有「规划池」中的需求可以%s；当前归属：%s'
              % (action_label, info.get('bucket') or info.get('reason') or '不纳入规划'), 'error')
        return None, redirect(url_for('version_plan.pool', state='规划池',
                                      product=o.get('product_code') or ''))
    return o, None


@blueprint.route('/version_plan/pool/<int:order_id>/hold', methods=['POST'])
def pool_hold(order_id):
    _ensure()
    o, err = _pool_action_guard(order_id, '挂起')
    if err:
        return err
    reason = (request.form.get('reason') or '').strip()
    if not reason:
        flash('挂起必须填写原因', 'error')
        return redirect(url_for('version_plan.pool', state='规划池', product=o.get('product_code') or ''))
    prior = (o.get('status') or '').strip()
    if not _set_order_status(order_id, STATUS_HOLD):
        flash('挂起失败：写需求工单库失败', 'error')
        return redirect(url_for('version_plan.pool', state='规划池', product=o.get('product_code') or ''))
    _upsert_pool(order_id, o.get('product_code') or '', '挂起', reason, prior)
    _order_timeline(order_id, '版本规划挂起', reason)
    _log('demand', o.get('no') or ('#%s' % order_id), '需求池挂起', reason)
    flash('已挂起，原因已记录', 'success')
    return redirect(url_for('version_plan.pool', state='挂起', product=o.get('product_code') or ''))


@blueprint.route('/version_plan/pool/<int:order_id>/drop', methods=['POST'])
def pool_drop(order_id):
    _ensure()
    o, err = _pool_action_guard(order_id, '标记不做')
    if err:
        return err
    reason = (request.form.get('reason') or '').strip()
    if not reason:
        flash('标记不做必须填写原因', 'error')
        return redirect(url_for('version_plan.pool', state='规划池', product=o.get('product_code') or ''))
    prior = (o.get('status') or '').strip()
    if not _set_order_status(order_id, STATUS_CLOSED, reason, CLOSE_SOURCE_VERSION):
        flash('标记不做失败：写需求工单库失败', 'error')
        return redirect(url_for('version_plan.pool', state='规划池', product=o.get('product_code') or ''))
    _upsert_pool(order_id, o.get('product_code') or '', '不做', reason, prior)
    _order_timeline(order_id, '版本规划不做', reason)
    _log('demand', o.get('no') or ('#%s' % order_id), '需求池不做', reason)
    flash('已标记不做，可在「不做」中恢复', 'success')
    return redirect(url_for('version_plan.pool', state='不做', product=o.get('product_code') or ''))


@blueprint.route('/version_plan/pool/<int:order_id>/remove-version', methods=['POST'])
def pool_remove_version(order_id):
    """已排期需求移出版本；已发布/已归档版本不允许从这里回退。"""
    _ensure()
    o = (_orders('WHERE id=?', (order_id,)) or [None])[0]
    if not o:
        flash('需求工单不存在', 'error')
        return redirect(url_for('version_plan.pool', state='已排期'))
    if not _can_manage_product(o.get('product_code') or ''):
        flash('你不是产品「%s」的负责人，不能移出这条需求' % (o.get('product_code') or '未指定'), 'error')
        return redirect(url_for('version_plan.pool', state='已排期', product=o.get('product_code') or ''))
    version_no = (o.get('version_no') or '').strip()
    if not version_no:
        flash('这条需求还没有排入版本', 'error')
        return redirect(url_for('version_plan.pool', state='规划池', product=o.get('product_code') or ''))
    v = _get_version(version_no, o.get('version_product') or o.get('product_code') or None)
    if not v:
        flash('需求引用的版本 %s 不存在，请先修复版本引用' % version_no, 'error')
        return redirect(url_for('version_plan.pool', state='已排期', product=o.get('product_code') or ''))
    if v['status'] in ('已发布', '已归档'):
        flash('版本 %s 已发布/归档，不能从需求池移出；请到版本详情按发布流程处理' % version_no, 'error')
        return redirect(url_for('version_plan.pool', state='已排期', product=o.get('product_code') or ''))
    if v['status'] != '规划中':
        flash('只有「规划中」的版本可以移出需求；当前版本状态：%s' % v['status'], 'error')
        return redirect(url_for('version_plan.pool', state='已排期', product=o.get('product_code') or ''))
    if not _set_order_version(order_id, '', ''):
        flash('移出版本失败：写需求工单库失败', 'error')
        return redirect(url_for('version_plan.pool', state='已排期', product=o.get('product_code') or ''))
    _order_timeline(order_id, '移出版本', '从版本 %s 移出，回到规划池' % version_no)
    _log('version', version_no, '需求移出版本', '工单 #%s' % order_id)
    flash('已从版本 %s 移出，返回规划池' % version_no, 'success')
    return redirect(url_for('version_plan.pool', state='规划池', product=o.get('product_code') or ''))


def _pool_order_or_redirect(order_id, next_state):
    o = (_orders("WHERE id=?", (order_id,)) or [None])[0]
    if not o:
        flash('需求工单不存在：%s' % order_id, 'error')
        return None, redirect(url_for('version_plan.pool', state=next_state))
    if not _can_manage_product(o.get('product_code') or ''):
        flash('你不是产品「%s」的负责人，不能处理这条需求' % (o.get('product_code') or '未指定'), 'error')
        return None, redirect(url_for('version_plan.pool', state=next_state))
    if (o.get('version_no') or '').strip():
        flash('这条需求已经排入版本，不能在这里恢复；请先在版本里移出', 'error')
        return None, redirect(url_for('version_plan.pool', state=next_state))
    return o, None


@blueprint.route('/version_plan/pool/<int:order_id>/resume', methods=['POST'])
def pool_resume(order_id):
    _ensure()
    o, err = _pool_order_or_redirect(order_id, '挂起')
    if err:
        return err
    rec = _pool_record(order_id) or {}
    if rec.get('state') not in ('挂起', '不做'):
        flash('这条需求不在挂起/不做状态，不能恢复', 'error')
        return redirect(url_for('version_plan.pool', state='规划池', product=o.get('product_code') or ''))
    if rec.get('state') == '不做':
        prior = (rec.get('prior_status') or '').strip()
        if not prior:
            flash('这条需求不是从版本规划标记不做的，不能在这里恢复；请到需求工单重新评审', 'error')
            return redirect(url_for('version_plan.pool', state='不做', product=o.get('product_code') or ''))
        prior = _normalize_prior(prior)
        # 新数据必须带 version_plan_drop；历史显式记录没有 close_source，按 pool.state 兼容；
        # 评审驳回/人工关闭绝不在这里恢复。
        source = (o.get('close_source') or '').strip()
        if source and source != CLOSE_SOURCE_VERSION:
            flash('这条需求的关闭来源是「%s」，不是版本规划不做，不能在这里恢复'
                  % CLOSE_SOURCE_LABELS.get(source, source), 'error')
            return redirect(url_for('version_plan.pool', state='不做', product=o.get('product_code') or ''))
        if not _set_order_status(order_id, prior):
            flash('恢复失败：写需求工单库失败', 'error')
            return redirect(url_for('version_plan.pool', state='不做', product=o.get('product_code') or ''))
        _order_timeline(order_id, '版本规划恢复', '恢复为「%s」' % prior)
        o['status'] = prior
    else:
        # 挂起已写回需求唯一状态，恢复必须同步写回，不能只改池子记录。
        prior = _normalize_prior(rec.get('prior_status') or '')
        if not _set_order_status(order_id, prior):
            flash('恢复失败：写需求工单库失败', 'error')
            return redirect(url_for('version_plan.pool', state='挂起', product=o.get('product_code') or ''))
        _order_timeline(order_id, '版本规划恢复', '从挂起恢复为「%s」' % prior)
        o['status'] = prior
    # 历史挂起/不做可能停在「待方案锁定」甚至「开发中」：
    # 恢复到原状态后，只有方案已锁定/任务分解中才回规划池；其余回待过滤或补排期风险。
    prior = _normalize_prior(rec.get('prior_status') or o.get('status') or '')
    dest = '规划池' if prior in PLANNING_READY_STATUSES else ('待过滤' if prior in PRE_PLAN_STATUSES else '')
    _upsert_pool(order_id, o.get('product_code') or '', '', '')
    _log('demand', o.get('no') or ('#%s' % order_id), '需求池恢复', '恢复为「%s」' % prior)
    if dest:
        flash('已恢复为「%s」，回到「%s」' % (prior, dest), 'success')
        return redirect(url_for('version_plan.pool', state=dest, product=o.get('product_code') or ''))
    flash('已恢复为「%s」；该状态没有版本号，已进入新建版本页的补排期风险' % prior, 'success')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='overview'))


# ---------------------------------------------------------------- 版本
@blueprint.route('/version_plan/versions')
def versions():
    _ensure()
    status = (request.args.get('status') or '').strip()
    product = (request.args.get('product') or '').strip()
    db = get_db()
    # 列表页默认不逐个版本重算全链路快照（27 个版本 × 需求/WBS/测试三库 ≈ 170ms），
    # 状态变更动作本身已 reconcile；需要强制对齐时点「刷新状态」。
    if request.args.get('refresh') == '1':
        for r in db.execute('SELECT version_no, product_code FROM %s' % _t(L_VERSIONS)).fetchall():
            reconcile_version_status(r['version_no'], r['product_code'] or '')
    keyword = (request.args.get('q') or '').strip()
    conds, params = [], []
    if status:
        conds.append('status=?')
        params.append(status)
    if product:
        conds.append('product_code=?')
        params.append(product)
    if keyword:
        _qc, _qa = listkit.like_any(keyword, ['version_no', 'product_code', 'modules',
                                             'target_customers', 'regression_scope',
                                             'known_issues', 'upgrade_path'])
        conds.append(_qc)
        params.extend(_qa)
    where_sql = (' WHERE ' + ' AND '.join(conds)) if conds else ''
    # v17.9.37.0：版本列表加搜索 + 分页；总数单独 COUNT(*)，不再一次性渲染全部版本
    total = db.execute('SELECT COUNT(*) FROM %s%s' % (_t(L_VERSIONS), where_sql),
                       tuple(params)).fetchone()[0]
    sql = 'SELECT * FROM %s%s' % (_t(L_VERSIONS), where_sql)
    page, per = listkit.parse_page(request.args, size=30, max_size=100)
    pages = max(1, (int(total) + per - 1) // per)
    page = min(page, pages)
    sql += ' ORDER BY COALESCE(release_date,"9999"), version_no LIMIT ? OFFSET ?'
    rows = [dict(r) for r in db.execute(sql, tuple(params) + (per, (page - 1) * per)).fetchall()]
    # 一次聚合所有版本的需求数，替代每个版本各开一次需求库连接。
    demand_counts = {}
    con = _orders_db()
    if con is not None:
        try:
            for r in con.execute(
                    "SELECT COALESCE(version_no,'') vno, COALESCE(version_product,'') vp, status, COUNT(*) n "
                    "FROM demand_order_orders WHERE COALESCE(version_no,'')<>'' "
                    "GROUP BY COALESCE(version_no,''), COALESCE(version_product,''), status").fetchall():
                item = demand_counts.setdefault((r['vno'], r['vp']), {'total': 0, 'done': 0})
                item['total'] += r['n']
                if r['status'] in ORDER_DONE:
                    item['done'] += r['n']
        finally:
            con.close()
    for v in rows:
        exact = demand_counts.get((v['version_no'], v.get('product_code') or ''), {'total': 0, 'done': 0})
        legacy = demand_counts.get((v['version_no'], ''), {'total': 0, 'done': 0})
        v['demand_total'] = exact['total'] + (legacy['total'] if (v.get('product_code') or '') else 0)
        v['demand_done'] = exact['done'] + (legacy['done'] if (v.get('product_code') or '') else 0)
    counts = {s: db.execute('SELECT COUNT(*) c FROM %s WHERE status=?' % _t(L_VERSIONS), (s,)).fetchone()['c']
              for s in VERSION_STATUS}
    return render_template('vp_versions.html', active='versions', rows=rows, status=status, product=product,
                           q=keyword, total=int(total), page=page, pages=pages, size=per,
                           qs=listkit.pager_qs(request.query_string),
                           statuses=VERSION_STATUS, counts=counts, products=_products(),
                           owned_products=_owned_products(), can_create=bool(_owned_products()),
                           STATUS_TAG=STATUS_TAG, VERSION_TYPE=VERSION_TYPE, is_platform_admin=_is_platform_admin())


def _parse_order_ids():
    ids = request.form.getlist('order_ids')
    if not ids:
        one = request.form.get('order_id', type=int)
        ids = [str(one)] if one else []
    try:
        return sorted({int(x) for x in ids if str(x).strip()})
    except Exception:
        return None


def _version_status_of(version_no, product_code=''):
    """只读版本主状态，给“能不能从原版本改挂”判断用。"""
    version_no = (version_no or '').strip()
    if not version_no:
        return ''
    try:
        db = get_db()
        row = db.execute('SELECT status FROM %s WHERE version_no=? AND (?="" OR COALESCE(product_code,"")=?) '
                         'ORDER BY id DESC LIMIT 1'
                         % _t(L_VERSIONS), (version_no, product_code or '', product_code or '')).fetchone()
        return (row['status'] or '').strip() if row else ''
    except Exception:
        return ''


def _attach_demand_to_version(v, oid, risk_ack=False):
    """版本详情、新建版本共用的一套准入和写入。

    返回 (ok, error, order)。跨库不能保证整体事务，调用方负责逐条汇总失败。
    """
    no = (v.get('version_no') or '').strip()
    vp = (v.get('product_code') or '').strip()
    cur = _orders('WHERE id=?', (oid,))
    o = cur[0] if cur else None
    if not o:
        return False, '#%s 工单不存在' % oid, None
    op = (o.get('product_code') or '').strip()
    if op != vp:
        return False, ('#%s %s 产品是「%s」，与本版本「%s」不一致'
                       % (oid, o.get('no') or '', op or '未填', vp)), None
    if (o.get('version_no') or '') == no and (o.get('version_product') or '') == vp:
        return False, '#%s 已在当前版本，未重复加入' % oid, None
    moved_from = ''
    if (o.get('version_no') or '') and o.get('version_no') != no:
        old_no = o.get('version_no') or ''
        old_status = _version_status_of(old_no, o.get('version_product') or vp)
        # v17.11.7.0：已发布/已归档版本上的需求，允许直接被新版本“改挂”，不再要求先移出。
        # 关闭不再要求移出版本，未关闭也不再影响后续被新版本纳入，这条是最后一个死锁口。
        if old_status not in ('已发布', '已归档'):
            return False, ('#%s 已排在「%s / %s」，请先移出原版本'
                           % (oid, o.get('version_product') or '未记录产品', old_no)), None
        moved_from = '%s / %s' % (o.get('version_product') or '未记录产品', old_no)
    status = (o.get('status') or '')
    if status not in ORDER_PLANNABLE:
        return False, ('#%s 当前状态「%s」还不能排期（需方案已锁定或任务分解中）'
                       % (oid, status or '未知')), None
    if status in ORDER_RISK and not risk_ack:
        return False, ('#%s 已进入「%s」但还没有版本，属于补排期风险；请勾选「我确认补排期风险」后再纳入'
                       % (oid, status)), None
    pst = _plan_state(o, _pool_record(oid))
    if pst in ('挂起', '不做'):
        return False, '#%s 当前在需求池「%s」，请先在需求池恢复' % (oid, pst), None
    missing = blocking_plan_fields(o)
    if missing:
        return False, '#%s 还缺排期必需资料（%s），请先补全' % (oid, '、'.join(missing)), None
    if not _set_order_version(oid, no, vp):
        return False, '#%s 写入需求工单库失败' % oid, None
    if moved_from:
        _order_timeline(oid, '版本改挂',
                        '从已发布版本改挂到 %s / %s（原：%s），原版本发布记录不改写'
                        % (vp or '未填', no, moved_from))
    else:
        _order_timeline(oid, '版本规划纳入', '纳入 %s / %s' % (vp or '未填', no))
    return True, '', o


@blueprint.route('/version_plan/api/version-check')
def version_check():
    """版本号失焦预检：只读，不写库。"""
    _ensure()
    product = (request.args.get('product') or '').strip()
    no = (request.args.get('version_no') or '').strip()
    if not product or not no:
        return jsonify({'ok': False, 'exists': False, 'msg': '请先选择产品并填写版本号'})
    try:
        row = get_db().execute('SELECT 1 FROM %s WHERE version_no=? AND COALESCE(product_code,"")=?'
                               % _t(L_VERSIONS), (no, product)).fetchone()
        exists = bool(row)
        return jsonify({'ok': True, 'exists': exists,
                        'msg': ('该产品下版本 %s 已存在，请换一个版本号' % no) if exists else '版本号可用'})
    except Exception as exc:
        return jsonify({'ok': False, 'exists': False, 'msg': '版本号校验失败：%s' % exc})


@blueprint.route('/version_plan/versions/new', methods=['GET', 'POST'])
def version_new():
    _ensure()
    # 新建版本只允许该产品的负责人操作；管理员保留平台兜底能力。
    if _is_guest():
        flash('访客只能查看，不能新建版本', 'error')
        return redirect(url_for('version_plan.versions'))
    owned = _owned_products()
    if not owned:
        flash('新建版本仅产品负责人可操作。当前账号不是任何产品的负责人，请联系对应产品负责人创建，或由管理员将该产品负责人设为你。', 'error')
        return redirect(url_for('version_plan.versions'))

    if request.method == 'GET':
        product_code = (request.args.get('product') or '').strip()
        if product_code not in {p['code'] for p in owned}:
            mine = _owned_products()
            # 新建页只对产品负责人开放，默认落到“我负责的第一个产品”，
            # 避免从顶部入口进来时落到一个无关产品。
            product_code = mine[0]['code'] if mine else ''
        candidates = _version_candidates(product_code)
        normal = [d for d in candidates if not d.get('risk')]
        risk = [d for d in candidates if d.get('risk')]
        selected_ids = set()
        for raw in request.args.getlist('order_ids'):
            try:
                selected_ids.add(int(raw))
            except (TypeError, ValueError):
                pass
        return render_template('vp_version_new.html', active='versions', products=owned,
                               product_code=product_code, normal=normal, risk=risk,
                               normal_count=len(normal), risk_count=len(risk),
                               VERSION_TYPE=VERSION_TYPE, selected_ids=selected_ids,
                               version_value=(request.args.get('version_no') or '').strip(),
                               freeze_value=(request.args.get('freeze_date') or '').strip(),
                               test_value=(request.args.get('test_date') or '').strip(),
                               release_value=(request.args.get('release_date') or '').strip())

    version_no = _form('version_no')
    product_code = _form('product_code')
    if not version_no:
        flash('版本号必填', 'error')
        return redirect(url_for('version_plan.version_new', product=product_code))
    if not product_code:
        flash('请选择所属产品', 'error')
        return redirect(url_for('version_plan.version_new'))
    if product_code not in {p['code'] for p in owned}:
        flash('产品「%s」不存在或未启用，不能在该产品下新建版本' % product_code, 'error')
        return redirect(url_for('version_plan.versions'))
    db = get_db()
    exists = db.execute('SELECT 1 FROM %s WHERE version_no=? AND COALESCE(product_code,"")=?'
                        % _t(L_VERSIONS), (version_no, product_code)).fetchone()
    if exists:
        flash('该产品下版本 %s 已存在；已保留你勾选的需求和版本信息，请改版本号后重提。' % version_no, 'error')
        return redirect(url_for('version_plan.version_new', product=product_code, version_no=version_no,
                                order_ids=request.form.getlist('order_ids'),
                                freeze_date=_form('freeze_date'), test_date=_form('test_date'),
                                release_date=_form('release_date')))

    mode = _form('create_mode', 'with_demands')
    ids = _parse_order_ids()
    if ids is None:
        flash('需求参数不合法，未创建版本', 'error')
        return redirect(url_for('version_plan.version_new', product=product_code))
    if mode == 'empty':
        if ids:
            flash('「仅创建空版本」模式不会纳入已勾选需求；如要纳入，请用「提交并冻结需求」', 'error')
            return redirect(url_for('version_plan.version_new', product=product_code))
    else:
        mode = 'with_demands'
        if not ids:
            flash('默认新建版本至少要纳入 1 条需求；如果只想先占版本号，请点「仅创建空版本」', 'error')
            return redirect(url_for('version_plan.version_new', product=product_code))

    risk_ack = _form('risk_ack') == '1'
    if mode == 'with_demands':
        selected = _orders_by_ids(ids)
        risk_rows = [o for o in selected if (o.get('status') or '') in ORDER_RISK]
        if risk_rows and not risk_ack:
            flash('所选需求里有 %d 条「已进入开发/已验收但未排期」的补排期风险项，'
                  '请先勾选「我确认补排期风险」再提交' % len(risk_rows), 'error')
            return redirect(url_for('version_plan.version_new', product=product_code))

    try:
        # 需求冻结日不再手填：带需求提交时直接记录当天；空版本暂不冻结，留空。
        freeze_day = _today() if mode == 'with_demands' else ''
        db.execute('INSERT INTO %s (version_no, product_code, vtype, base_version_no, freeze_date, test_date, '
                   'release_date, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)' % _t(L_VERSIONS),
                   (version_no, product_code, _form('vtype', '迭代'), _form('base_version_no'),
                    freeze_day, _form('test_date'), _form('release_date'), '规划中', _now(), _now()))
        db.commit()
    except sqlite3.IntegrityError:
        # 并发双击/重复提交：数据库唯一约束兜底，只保留第一个版本，不返回 500。
        db.rollback()
        flash('该产品下版本 %s 已存在（并发提交只保留一个）；已保留你勾选的需求和版本信息，请改版本号后重提。' % version_no, 'error')
        return redirect(url_for('version_plan.version_new', product=product_code, version_no=version_no,
                                order_ids=request.form.getlist('order_ids'),
                                freeze_date=_form('freeze_date'), test_date=_form('test_date'),
                                release_date=_form('release_date')))
    v = _get_version(version_no, product_code)

    if mode == 'empty':
        _log('version', version_no, '新建版本', '产品 %s（空版本）' % (product_code or '未填'))
        flash('空版本 %s 已创建；后续可在版本详情继续纳入需求' % version_no, 'success')
        return redirect(url_for('version_plan.version_detail', no=version_no, product=product_code))

    added, errors = [], []
    for oid in ids:
        ok, msg, o = _attach_demand_to_version(v, oid, risk_ack)
        if ok:
            added.append(o)
        else:
            errors.append(msg)

    if not added:
        # 所选需求全部未通过：不留下空壳版本，避免“建了版本却没需求”的幽灵数据。
        db.execute('DELETE FROM %s WHERE id=?' % _t(L_VERSIONS), (v['id'],))
        db.commit()
        flash('版本未创建：所选需求都没有通过准入。%s' % '；'.join(errors), 'error')
        return redirect(url_for('version_plan.version_new', product=product_code))

    if errors:
        _log('version', version_no, '新建版本',
             '产品 %s · 纳入 %d 条需求（部分未纳入）' % (product_code or '未填', len(added)))
        _log('version', version_no, '需求纳入版本',
             '新建版本并纳入工单 #%s · 产品 %s' % (','.join(str(x['id']) for x in added), product_code))
        flash('版本 %s 已创建并纳入 %d 条；未纳入 %d 条，暂不自动冻结：%s'
              % (version_no, len(added), len(errors), '；'.join(errors)), 'warning')
    else:
        # “提交并冻结需求”即冻结：创建成功后一次写成需求范围快照，
        # 不再要求用户回到详情页再点一次“冻结需求范围”，避免忘点卡流程。
        composition = _version_composition(version_no, product_code)
        comp_json = json.dumps(composition, ensure_ascii=False)
        db.execute('UPDATE %s SET status=?, status_override="", frozen_at=?, frozen_by=?, '
                   'scope_frozen_at=?, composition_snapshot=?, composition_hash=?, '
                   'composition_confirmed_by=?, composition_confirmed_at=?, updated_at=? WHERE id=?'
                   % _t(L_VERSIONS),
                   ('已冻结', _now(), _my_name(), _now(), comp_json, composition['hash'],
                    _my_name(), _now(), _now(), v['id']))
        db.commit()
        _log('version', version_no, '新建版本并冻结需求范围',
             '产品 %s · 纳入 %d 条需求 · 构成已确认' % (product_code or '未填', len(added)))
        _log('version', version_no, '需求纳入版本',
             '新建版本并冻结 · 工单 #%s · 产品 %s' % (','.join(str(x['id']) for x in added), product_code))
        flash('版本 %s 已创建，纳入 %d 条需求并冻结需求范围；可直接去展开 WBS'
              % (version_no, len(added)), 'success')
    return redirect(url_for('version_plan.version_detail', no=version_no, product=product_code))


@blueprint.route('/version_plan/versions/<no>/expand-wbs', methods=['POST'])
def version_expand_wbs(no):
    """版本详情直接展开到 WBS：选已有项目或按本版一键新建项目。"""
    _ensure()
    v = _get_version(no, _ver_product() or None)
    if not v:
        flash('版本不存在，不能展开到 WBS', 'error')
        return redirect(url_for('version_plan.versions'))
    product = v['product_code'] or ''
    if not _can_manage_version(v):
        flash('只有产品「%s」的负责人或平台管理员可以从版本详情展开 WBS' % (product or '未指定'), 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=product))
    if v['status'] in ('已发布', '已归档', '待发布评审'):
        flash('版本当前是「%s」，已进入发布流程，不能再展开 WBS' % v['status'], 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=product))
    from plugins.wbs.routes import (wbs_create_project_for_version, wbs_expand_version_tasks,
                                   wbs_version_project_options)
    mode = _form('project_mode', 'existing')
    pid = request.form.get('project_id', type=int) or 0
    if mode == 'new':
        pid, created = wbs_create_project_for_version(product, no, _form('new_project_name'),
                                                      v.get('freeze_date') or v.get('test_date') or _today(),
                                                      v.get('release_date') or '')
        if created:
            flash('已创建 WBS 项目「%s」，正在展开本版需求。' % (_form('new_project_name') or ('%s %s 版本交付' % (product, no))),
                  'success')
        else:
            flash('本版已有 WBS 项目 #%s，已直接复用，不会重复建项目。' % pid, 'warning')
    if not pid:
        flash('请选择已有 WBS 项目，或选择“新建项目”', 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=product, expand_wbs=1))
    result = wbs_expand_version_tasks(pid, product, no)
    if result['error']:
        flash(result['error'], 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=product, expand_wbs=1))
    try:
        reconcile_version_status(no, product)
    except Exception:
        pass
    _log('version', no, '展开到 WBS',
         '项目 #%s：新增 %s 条，跳过 %s 条' % (pid, len(result['created']), len(result['skipped'])))
    if result['created']:
        flash('已展开 %d 条需求到 WBS 项目 #%s%s；版本状态已按 WBS 事实刷新。'
              % (len(result['created']), pid,
                 ('，%d 条已存在被跳过' % len(result['skipped'])) if result['skipped'] else ''),
              'success')
    else:
        flash('所选 WBS 项目里已存在本版全部需求（跳过 %d 条），没有新增任务；请直接到项目里完成任务。'
              % len(result['skipped']), 'warning')
    # 以刚刚使用的项目为准，回版本详情继续看卡点
    return redirect(url_for('version_plan.version_detail', no=no, product=product,
                            expand_wbs=1, wbs_project_id=pid))


def _version_demands_detail(no, product, version_status):
    """版本详情的需求行：方案/用例摘要只在读页面时补齐，并按 45 秒缓存。"""
    demands = _orders_of_version(no, product)
    try:
        import test_design
        for d in demands:
            summary = test_design.summary_for(d)
            d['dev_plan'] = summary.get('dev_plan') or ''
            d['test_case_count'] = summary.get('case_count') or 0
            d['test_case_locked'] = summary.get('locked')
    except Exception:
        for d in demands:
            d.setdefault('dev_plan', '')
            d.setdefault('test_case_count', 0)
            d.setdefault('test_case_locked', False)
    for d in demands:
        d['missing'] = _demand_gate(d)
        d['hard_missing'] = blocking_plan_fields(d)
        d['plan_state'] = plan_bucket_info(d, version_status=version_status,
                                           missing=d['missing']).get('bucket') or '已排期'
    return demands


def _test_batch_split(batches):
    """把批次拆成「发布前测试」和「发布后回归」两行，避免合计掩盖回归未执行。"""
    out = {}
    for phase in ('pre', 'post'):
        out[phase] = {'batches': 0, 'done': 0, 'case_total': 0, 'case_executed': 0,
                      'case_pass': 0, 'case_fail': 0, 'case_block': 0}
    for b in batches:
        phase = 'post' if '-REG' in (b.get('version_no') or '') else 'pre'
        row = out[phase]
        row['batches'] += 1
        if (b.get('status') or '') in ('测试完成', '已完成'):
            row['done'] += 1
        row['case_total'] += int(b.get('case_total') or 0)
        row['case_executed'] += int(b.get('case_executed') or 0)
        row['case_pass'] += int(b.get('case_pass') or 0)
        row['case_fail'] += int(b.get('case_fail') or 0)
        row['case_block'] += int(b.get('case_block') or 0)
    return out


@blueprint.route('/version_plan/versions/<no>', methods=['GET', 'POST'])
def version_detail(no):
    _ensure()
    db = get_db()
    v = _get_version(no, _ver_product() or None)
    if not v:
        dup = db.execute('SELECT COUNT(*) c FROM %s WHERE version_no=?' % _t(L_VERSIONS),
                         (no,)).fetchone()['c']
        flash(('版本 %s 有 %d 个产品同名，请从列表按产品打开' % (no, dup)) if dup > 1
              else ('版本不存在：%s' % no), 'error')
        return redirect(url_for('version_plan.versions'))
    reconcile_version_status(no, v['product_code'] or '')
    v = _get_version(no, v['product_code'] or None) or v
    product = v['product_code'] or ''
    if request.method == 'POST':
        if not _can_manage_version(v):
            flash('你不是产品「%s」的负责人，不能修改这个版本' % (product or '未指定'), 'error')
            return redirect(url_for('version_plan.version_detail', no=no, product=product))
        if not _is_admin() and v['status'] in ('已发布', '已归档'):
            flash('已发布/已归档版本不可改元数据', 'error')
            return redirect(url_for('version_plan.version_detail', no=no, product=product))
        fields = ('base_version_no', 'freeze_date', 'test_date', 'release_date', 'modules',
                  'interface_change', 'regression_scope', 'known_issues', 'target_customers',
                  'upgrade_path', 'merge_target_no', 'merge_deadline', 'rollback_plan',
                  'regression_only', 'regression_reason')
        sets, args = [], []
        for f in fields:
            if f in request.form:
                sets.append('%s=?' % f)
                args.append(_form(f))
        if sets:
            db.execute('UPDATE %s SET %s, updated_at=? WHERE id=?' % (_t(L_VERSIONS), ', '.join(sets)),
                       tuple(args) + (_now(), v['id']))
            db.commit()
            _log('version', no, '更新版本风险补充', '产品 %s' % (v['product_code'] or '未填'))
            flash('已保存', 'success')
        return redirect(url_for('version_plan.version_detail', no=no, product=product))
    demands = _detail_cached(('demands', no, product, v['status']),
                             lambda: _version_demands_detail(no, product, v['status']))
    # 已发布不等于需求已完成：有条件发布时，未验收需求仍要留在“当前进行”，
    # 否则会被折叠进“已完成”，和发布说明里的开放需求矛盾。
    done_demands = [d for d in demands if d['status'] in ORDER_DONE]
    active_demands = [d for d in demands if d not in done_demands]
    release = _release_of(no, product)
    unplanned = _version_candidates(product)
    risk_count = sum(1 for d in unplanned if d.get('risk'))
    test_batches = _detail_cached(('test_batches', no, product),
                                  lambda: _test_batches(no, product))
    test_split = _test_batch_split(test_batches)
    # 顶部提示按当前真实验收状态算；发布前只提示将按有条件发布，发布后提示验收后自动关闭。
    # 未关闭需求（旧字段名保留，语义已改为“未关闭”，不再指未验收）
    unaccepted_demands = [d for d in demands
                          if (d.get('status') or '') != '已关闭' and not _demand_accept_state(d)[0]]
    release_blockers = _release_blockers(v)[0] if v['status'] in ('测试中', '待发布评审') else []
    release_package = _release_test_package(no, product) if v['status'] in ('测试中', '待发布评审') else {}
    release_demands, release_defects = ([], [])
    release_draft = ''
    latest_round = _latest_round(v)
    if v['status'] in ('测试中', '待发布评审'):
        release_demands, release_defects = _release_closure(v)
        facts = _demand_case_facts(no, product)
        for _dm in release_demands:
            _dm['accept_ok'], _dm['accept_label'] = _demand_accept_state(_dm)
            _dm['closed'] = bool(_dm.get('accept_ok'))
            _dm['facts'] = facts.get(int(_dm['id'])) or {}
        checked_demands = {int(d['id']) for d in release_demands if d.get('closed')}
        checked_defects = {int(d['id']) for d in release_defects if defect_closed(d.get('status'))}
        release_draft = _compose_release_content((release or {}).get('content') or '', v,
                                                 checked_demands, checked_defects,
                                                 release_demands, release_defects)
    release_open_demands = [d for d in release_demands if not d.get('closed')]
    release_open_defects = [d for d in release_defects if defect_open(d.get('status'))]
    leftover_demands, leftover_defects = _release_leftover(v, release) if release else ([], [])
    chain = _detail_cached(('chain', no, product),
                           lambda: version_snapshot(no, product))
    wbs_projects = []
    try:
        from plugins.wbs.routes import wbs_version_project_options
        wbs_projects = wbs_version_project_options(product, no)
    except Exception:
        wbs_projects = []
    can_expand_wbs = bool(_can_manage_version(v) and v['status'] not in ('已发布', '已归档', '待发布评审')
                          and not chain.get('regression_only'))
    composition = _version_composition(no, product)
    return render_template('vp_version_detail.html', active='versions', v=v, demands=active_demands,
                           done_demands=done_demands, demand_total=len(demands),
                           release=release, unplanned=unplanned, products=_product_map(),
                           STATUS_TAG=STATUS_TAG, VERSION_FLOW=VERSION_FLOW, VERSION_TYPE=VERSION_TYPE,
                           ORDER_DONE=ORDER_DONE, risk_count=risk_count,
                           is_admin=_is_admin(), is_platform_admin=_is_platform_admin(), test_batches=test_batches,
                           test_split=test_split, unaccepted_demands=unaccepted_demands,
                           release_blockers=release_blockers, release_package=release_package,
                           review_users=_review_users(),
                           release_demands=release_demands, release_defects=release_defects,
                           latest_round=latest_round,
                           release_open_demands=release_open_demands, release_open_defects=release_open_defects,
                           release_draft=release_draft, leftover_demands=leftover_demands,
                           leftover_defects=leftover_defects,
                           can_submit_release=_release_submitter_allowed(v),
                           can_review_release=_release_reviewer_allowed(v),
                           product_owner_name=_product_owner_name(v.get('product_code')),
                           test_owner_name=_release_test_owner(v),
                           unfreeze_info=_version_unfreeze_view(v),
                           can_manage=_can_manage_version(v), today=_today(), chain=chain,
                           composition=composition,
                           wbs_projects=wbs_projects, can_expand_wbs=can_expand_wbs, wbs_default_new=not wbs_projects,
                           wbs_project_id=request.args.get('wbs_project_id', type=int) or 0,
                           can_withdraw_demand=_can_withdraw_demand(v))


@blueprint.route('/version_plan/versions/<no>/demand/add', methods=['POST'])
def version_add_demand(no):
    _ensure()
    v = _get_version(no, _ver_product() or None)
    if not v:
        flash('版本不存在', 'error')
        return redirect(url_for('version_plan.versions'))
    if not _can_manage_version(v):
        flash('你不是产品「%s」的负责人，不能往这个版本里拉需求' % (v['product_code'] or '未指定'), 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    if v['status'] != '规划中' and not _is_admin():
        flash('只有「规划中」的版本可以挂需求，当前：%s（需求构成已锁定）' % v['status'], 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    ids = _parse_order_ids()
    if ids is None:
        flash('需求参数不合法，未做任何修改', 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    if not ids:
        flash('请选择要纳入的需求', 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))

    risk_ack = _form('risk_ack') == '1'
    selected = _orders_by_ids(ids)
    risk_rows = [o for o in selected if (o.get('status') or '') in ORDER_RISK]
    if risk_rows and not risk_ack:
        flash('选中包含 %d 条补排期风险需求，请先勾选「我确认补排期风险」再纳入' % len(risk_rows), 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))

    added, errors = [], []
    for oid in ids:
        ok, msg, o = _attach_demand_to_version(v, oid, risk_ack)
        if ok:
            added.append(o)
        else:
            errors.append(msg)
    if added:
        _log('version', no, '需求纳入版本',
             '工单 #%s · 产品 %s' % (','.join(str(x['id']) for x in added), v['product_code'] or '未填'))
        flash('已纳入 %d 条需求%s'
              % (len(added), ('；未纳入 %d 条：%s' % (len(errors), '；'.join(errors))) if errors else ''),
              'success')
    else:
        flash('没有需求被纳入：%s' % '；'.join(errors), 'error')
    return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))


def _can_withdraw_demand(v):
    """本版需求能不能在这一页直接移出：规划中随时可以；开发中只要还没转测也可以撤回。"""
    if not v:
        return False
    status = (v.get('status') or '')
    if status == '规划中':
        return True
    if status != '开发中':
        return False
    camps, rounds = _version_test_facts(v.get('version_no') or '', v.get('product_code') or '')
    return not camps and not rounds


def _version_test_facts(no, product):
    """该版本是否已经进入测试：返回 (测试任务数, 迭代数)。

    插件不可用时返回 (0, 0)，按“还没转测”处理，避免因为别的插件停用把版本彻底锁死。
    """
    try:
        con = get_plugin_db('dept_testing')
        camps = con.execute(
            'SELECT COUNT(*) FROM qt_campaigns WHERE COALESCE(target_version,"")=? '
            'AND COALESCE(product_code,"")=?', (no or '', product or '')).fetchone()[0]
        rounds = con.execute(
            'SELECT COUNT(*) FROM qt_rounds r JOIN qt_campaigns c ON c.id=r.campaign_id '
            'WHERE COALESCE(r.version_no,"")=? AND COALESCE(c.product_code,"")=?',
            (no or '', product or '')).fetchone()[0]
        con.close()
        return int(camps or 0), int(rounds or 0)
    except Exception:
        return 0, 0


def _mark_wbs_tasks_withdrawn(no, product, demand_no):
    """需求从版本撤回后，把已展开的 WBS 任务标注出来，不留看不见的孤儿。

    只写备注，不改任务状态和负责人：任务是否继续由项目负责人决定，系统不代替业务判断。
    """
    demand_no = (demand_no or '').strip()
    if not demand_no:
        return 0
    try:
        con = get_plugin_db('wbs')
        rows = con.execute(
            'SELECT id, remark FROM wbs_tasks WHERE COALESCE(demand_no,"")=? '
            'AND COALESCE(version_no,"")=? AND COALESCE(version_product,"")=?',
            (demand_no, no or '', product or '')).fetchall()
        stamp = _today()
        marked = 0
        for tid, remark in rows:
            remark = (remark or '').strip()
            if '已移出版本' in remark:
                continue
            tag = ('【已移出版本 %s】需求 %s 已从版本 %s 撤回，本任务保留，请项目负责人确认是否继续'
                   % (stamp, demand_no, no or ''))
            con.execute('UPDATE wbs_tasks SET remark=? WHERE id=?',
                        ((tag + ('；' + remark if remark else ''))[:500], tid))
            marked += 1
        con.commit()
        con.close()
        return marked
    except Exception:
        return 0


@blueprint.route('/version_plan/versions/<no>/demand/remove', methods=['POST'])
def version_remove_demand(no):
    _ensure()
    v = _get_version(no, _ver_product() or None)
    if not v:
        flash('版本不存在', 'error')
        return redirect(url_for('version_plan.versions'))
    if not _can_manage_version(v):
        flash('你不是产品「%s」的负责人，不能调整这个版本的需求' % (v['product_code'] or '未指定'), 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    # 需求构成锁定：规划中随便调；开发中只要还没转测（没有测试任务/迭代）也允许撤回，
    # 避免版本刚展开 WBS 就被永久锁死、只剩改库一条路。
    withdraw_mode = ''
    if v['status'] != '规划中':
        camps, rounds = _version_test_facts(no, v['product_code'] or '')
        if v['status'] == '开发中' and not camps and not rounds:
            withdraw_mode = '开发中未转测'
        else:
            flash('版本已%s，需求构成锁定，不能移出%s' % (
                v['status'],
                '（该版本已有测试任务/迭代，要在测试范围里处理）' if (camps or rounds) else
                '（需调整请先回退到规划中）'), 'error')
            return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    oid = request.form.get('order_id', type=int)
    cur = _orders("WHERE id=?", (oid,)) if oid else []
    o = cur[0] if cur else None
    if not o:
        flash('需求工单不存在：%s' % oid, 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    if (o['version_no'] or '') != no:
        flash('这条需求不在本版本（它在「%s / %s」），未做任何修改' % (o['version_product'] or '未记录产品',
                                                                o['version_no'] or '未排期'), 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    if (o['version_product'] or '') and (o['version_product'] or '') != (v['product_code'] or ''):
        flash('这条需求属于产品 %s，不是本产品的同名版本，未做任何修改' % o['version_product'], 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    if not (o['version_product'] or '') and _same_no_count(no) > 1:
        flash('历史数据没有记录产品，且存在多个同名版本，直接移出会误伤其他产品；'
              '请先在本版本重新纳入一次完成绑定', 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    if oid and not _set_order_version(oid, '', ''):
        flash('移出失败：写需求工单库失败', 'error')
    else:
        marked = _mark_wbs_tasks_withdrawn(no, v['product_code'] or '', (o.get('no') or '').strip())
        _log('version', no, '需求移出版本',
             '工单 #%s · 产品 %s%s' % (oid, v['product_code'] or '未填',
                                    ('· %s · WBS 标注 %d 个任务' % (withdraw_mode, marked)) if withdraw_mode else ''))
        if withdraw_mode:
            flash('已移出本版本（版本尚未转测，按撤回处理）%s'
                  % (('；WBS 里 %d 个相关任务已标注「已移出版本」，任务保留待项目负责人确认' % marked)
                     if marked else '；该需求还没有展开 WBS 任务，无需清理'), 'success')
        else:
            flash('已移出本版本', 'success')
    return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))


@blueprint.route('/version_plan/versions/<no>/status', methods=['POST'])
def version_status(no):
    _ensure()
    v = _get_version(no, _ver_product() or None)
    if not v:
        flash('版本不存在', 'error')
        return redirect(url_for('version_plan.versions'))
    if not _can_manage_version(v):
        flash('你不是产品「%s」的负责人，不能推进这个版本的状态' % (v['product_code'] or '未指定'), 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    target = _form('to')
    # v17.8.22：主状态由全链路事实自动推进，页面只保留两个低频边界动作：
    # 冻结需求范围（可在规划中/开发中/测试中/待发布评审补做）、已发布→已归档（流程收尾）。
    # 开发中及以后补做冻结只写冻结时间，不改主状态，避免流程被拉回规划中。
    allowed_manual = {('规划中', '已冻结'), ('已发布', '已归档'),
                      ('开发中', '已冻结'), ('测试中', '已冻结'), ('待发布评审', '已冻结')}
    if (v['status'], target) not in allowed_manual:
        flash('版本状态由需求、WBS、测试与评审的实际进度自动推进，不能手工流转到「%s」。' % target, 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    db = get_db()
    if target == '已冻结':
        problems = []
        freeze_day = v['freeze_date'] or _today()
        if not _orders_of_version(no, v['product_code'] or '') and not int(v.get('regression_only') or 0):
            problems.append('没挂需求（至少 1 条）')
        if int(v.get('regression_only') or 0) and not (v.get('regression_reason') or '').strip():
            problems.append('纯回归版本必须写明原因/范围')
        if _form('composition_confirm') != '1':
            problems.append('请先确认「版本构成」无误')
        if problems:
            flash('冻结前还有未满足项：%s' % '；'.join(problems), 'error')
            return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
        composition = _version_composition(no, v['product_code'] or '')
        comp_json = json.dumps(composition, ensure_ascii=False)
        if v['status'] == '规划中':
            db.execute('UPDATE %s SET status=?, status_override="", freeze_date=?, frozen_at=?, frozen_by=?, '
                       'scope_frozen_at=?, composition_snapshot=?, composition_hash=?, composition_confirmed_by=?, '
                       'composition_confirmed_at=?, updated_at=? WHERE id=?'
                       % _t(L_VERSIONS), (target, freeze_day, _now(), _my_name(), _now(), comp_json,
                                         composition['hash'], _my_name(), _now(), _now(), v['id']))
        else:
            # 开发中/测试中/待发布评审阶段补做冻结：只登记冻结事实，主状态不动，继续按事实自动推进。
            db.execute('UPDATE %s SET freeze_date=?, frozen_at=?, frozen_by=?, scope_frozen_at=?, '
                       'composition_snapshot=?, composition_hash=?, composition_confirmed_by=?, '
                       'composition_confirmed_at=?, updated_at=? WHERE id=?'
                       % _t(L_VERSIONS), (freeze_day, _now(), _my_name(), _now(), comp_json,
                                         composition['hash'], _my_name(), _now(), _now(), v['id']))
    elif target == '已发布':
        flash('发布不能直接点：请走「发布评审」，评审通过后由系统发布', 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    else:
        db.execute('UPDATE %s SET status=?, status_override="", updated_at=? WHERE id=?' % _t(L_VERSIONS),
                   (target, _now(), v['id']))
    db.commit()
    if target == '已冻结':
        # 重新冻结即收回上次审批的解冻窗口，避免第二次解冻被旧“已通过”申请卡住。
        try:
            active = lock_service.active_for_target('version_scope_unfreeze', _version_lock_key(v))
            if active:
                lock_service.mark_used(active['id'])
        except Exception:
            pass
    # v17.1 收敛：需求工单不手动点「开始交付」。版本真正进入开发后，由这里统一回写为交付中。
    if target in ('开发中', '测试中'):
        for d in _orders_of_version(no, v['product_code'] or ''):
            if (d.get('status') or '') == '方案已定':
                try:
                    _set_order_status(d['id'], '交付中')
                    _order_timeline(d['id'], '进入交付', '版本 %s / %s 进入「%s」，需求自动转为交付中'
                                    % (v['product_code'] or '未指定', no, target))
                except Exception:
                    pass
    _log('version', no, '状态流转', '%s → %s（产品 %s）' % (v['status'], target, v['product_code'] or '未填'))
    if target == '已冻结' and v['status'] != '规划中':
        flash('已补做需求范围冻结（版本仍在「%s」，冻结时间已记录）' % v['status'], 'success')
    else:
        flash('版本状态：%s → %s' % (v['status'], target), 'success')
    return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))


# ---------------------------------------------------------------- 发布评审（v17）
def _review_users():
    try:
        rows = get_db().execute(
            "SELECT username, display_name FROM users WHERE COALESCE(deleted,0)=0 "
            "ORDER BY COALESCE(NULLIF(display_name,''), username)").fetchall()
        return [{'username': r['username'] or '', 'display_name': r['display_name'] or ''} for r in rows]
    except Exception:
        return []


def _test_batches(no, product):
    """读部门测试插件里这个版本的批次；插件没装/没表时返回空。"""
    try:
        con = get_plugin_db('dept_testing')
        rows = con.execute(
            'SELECT * FROM dt_batches WHERE (version_no=? OR version_no LIKE ?) '
            'AND COALESCE(product_code, "")=? ORDER BY id DESC',
            (no, (no or '') + '-%', product or '')).fetchall()
        batches = [dict(r) for r in rows]
        # dt_batches.passed/failed 是“需求条目”口径（dt_items 一行=一个需求），
        # 版本页不能拿它冒充用例数。这里按轮次读执行明细，补一份用例口径。
        for b in batches:
            b.update(case_total=0, case_pass=0, case_fail=0, case_block=0,
                     case_executed=0)
            rid = int(b.get('round_id') or 0)
            if not rid:
                continue
            try:
                total = con.execute(
                    'SELECT COUNT(DISTINCT case_id) c FROM qt_iter_cases WHERE round_id=?',
                    (rid,)).fetchone()
                b['case_total'] = int((total['c'] if total else 0) or 0)
                latest = {}
                for x in con.execute(
                        'SELECT case_id, result FROM qt_executions WHERE round_id=? '
                        'AND COALESCE(result,"")<>"" ORDER BY id', (rid,)).fetchall():
                    latest[int(x['case_id'])] = (x['result'] or '').lower()
                b['case_executed'] = len(latest)
                b['case_pass'] = sum(1 for v in latest.values() if v == 'pass')
                b['case_fail'] = sum(1 for v in latest.values() if v == 'fail')
                b['case_block'] = sum(1 for v in latest.values() if v == 'block')
                b['case_total'] = max(b['case_total'], len(latest))
            except Exception:
                pass
        return batches
    except Exception:
        return []


def _product_owner_name(code):
    p = _product_row(code or '') or {}
    return (p.get('owner') or '').strip()


def _is_product_owner(code):
    return _is_admin() or (_can_manage_product(code or ''))


def _release_test_owner(v):
    """取本版本测试任务的负责人名字，用于页面上说清楚该找谁提交。"""
    try:
        con = get_plugin_db('dept_testing')
        rows = con.execute(
            'SELECT owner FROM qt_campaigns WHERE COALESCE(target_version,"")=? '
            'AND COALESCE(product_code,"")=? AND COALESCE(archived_at,"")=""',
            (v.get('version_no') or '', v.get('product_code') or '')).fetchall()
        names = []
        for r in rows:
            name = (r['owner'] or '').strip()
            if name and name not in names:
                names.append(name)
        return '、'.join(names)
    except Exception:
        return ''


def _release_submitter_allowed(v):
    """发布申请由测试侧发起：本版本测试任务负责人或平台管理员；产品负责人只审不交。"""
    if _is_admin():
        return True
    try:
        con = get_plugin_db('dept_testing')
        rows = con.execute(
            'SELECT owner FROM qt_campaigns WHERE COALESCE(target_version,"")=? '
            'AND COALESCE(product_code,"")=? AND COALESCE(archived_at,"")=""',
            (v.get('version_no') or '', v.get('product_code') or '')).fetchall()
        return any((r['owner'] or '').strip() in _me_aliases() for r in rows)
    except Exception:
        return False


def _release_reviewer_allowed(v):
    """发布审批固定落在产品负责人；管理员可兜底。"""
    return _is_admin() or _can_manage_product(v.get('product_code') or '')


def _release_defects(version_no, product_code=''):
    """本版本部门测试任务下的全部缺陷，按任务/版本归属。"""
    try:
        con = get_plugin_db('dept_testing')
        rows = con.execute(
            'SELECT d.*, c.name AS campaign_name, c.target_version, r.code AS req_code, r.title AS req_title, '
            'cs.code AS case_code, cs.title AS case_title FROM qt_defects d '
            'JOIN qt_campaigns c ON c.id=d.campaign_id '
            'LEFT JOIN qt_requirements r ON r.id=d.requirement_id '
            'LEFT JOIN qt_cases cs ON cs.id=d.case_id '
            'WHERE COALESCE(c.target_version,"")=? AND COALESCE(c.product_code,"")=? '
            'ORDER BY CASE d.status WHEN "已关闭" THEN 2 ELSE 0 END, d.id DESC',
            (version_no or '', product_code or '')).fetchall()
        return [dict(x) for x in rows]
    except Exception:
        return []


def _release_closure(v):
    """发布审批要逐项勾选的两张清单：版本关联需求 + 本版缺陷。"""
    demands = _orders_of_version(v.get('version_no') or '', v.get('product_code') or '')
    defects = _release_defects(v.get('version_no') or '', v.get('product_code') or '')
    return demands, defects


def _demand_accept_state(d):
    """需求在发布评审里是否已闭环。

    v17.11.7.0：验收环节取消，闭环只剩一个判断——需求是否已关闭。
    未关闭的需求不阻断发布，但会计入「有条件发布」，并在发布后待办里保留。
    """
    status = (d.get('status') or '').strip()
    if status == '已关闭':
        return True, '已关闭'
    if status == '已发布':
        return True, '已发布（旧状态）'
    return False, status or '未关闭'


def _demand_case_facts(version_no, product_code=''):
    """本版每条需求在本版最新一轮的用例通过情况，给发布评审一屏做只读证据。"""
    version_no = (version_no or '').strip()
    if not version_no:
        return {}
    try:
        con = get_plugin_db('dept_testing')
        if con is None:
            return {}
        batch = con.execute(
            'SELECT * FROM dt_batches WHERE (version_no=? OR version_no LIKE ?) '
            'AND (?="" OR COALESCE(product_code,"")=?) AND COALESCE(status,"")!="已作废" '
            'ORDER BY COALESCE(completed_at,"") DESC, id DESC LIMIT 1',
            (version_no, version_no + '-%', product_code or '', product_code or '')).fetchone()
        if not batch:
            return {}
        out = {}
        for row in con.execute('SELECT * FROM dt_items WHERE batch_id=?', (batch['id'],)).fetchall():
            if not row['order_id']:
                continue
            out[int(row['order_id'])] = {
                'result': row['result'] or '待测试',
                'total': int(row['case_total'] or 0), 'pass': int(row['case_pass'] or 0),
                'fail': int(row['case_fail'] or 0), 'block': int(row['case_blocked'] or 0),
                'batch_no': batch['batch_no'] or '',
            }
        return out
    except Exception:
        return {}


def _latest_round(v):
    """本版最新一轮测试结论（只读）；没有测试数据时返回空。"""
    try:
        from plugins.dept_testing import qt_db as _qtdb
        return _qtdb.latest_round_summary(v.get('version_no') or '', v.get('product_code') or '')
    except Exception:
        return {}


def _close_demands_at_release(v, demands, order_ids, operator, note):
    """发布评审勾选关闭需求：写完整关闭字段与履历，返回 (已关闭id, 失败id)。"""
    want = {int(x) for x in (order_ids or []) if str(x).isdigit()}
    if not want:
        return [], []
    con = _orders_db()
    if con is None:
        return [], sorted(want)
    closed, failed = [], []
    try:
        for d in demands:
            oid = int(d.get('id') or 0)
            if oid not in want:
                continue
            if (d.get('status') or '') == '已关闭':
                closed.append(oid)
                continue
            reason = ('版本 %s 发布评审确认关闭（完成结项）｜产品：%s｜确认人：%s｜%s'
                      % (v.get('version_no') or '', v.get('product_code') or '', operator or '',
                         (note or '').strip()[:120]))
            con.execute('UPDATE demand_order_orders SET status=?, close_reason=?, close_source=?, '
                        'close_type=?, close_force=?, close_prev_status=?, complete_date=?, updated_at=? '
                        'WHERE id=?',
                        ('已关闭', reason, CLOSE_SOURCE_RELEASE_AUTO, 'done', 0,
                         (d.get('status') or '').strip(), _now(), _now(), oid))
            con.execute('INSERT INTO demand_order_timeline (order_id, action, detail, operator, created_at) '
                        'VALUES (?,?,?,?,?)',
                        (oid, '版本发布评审关闭', reason, operator or '发布评审', _now()))
            closed.append(oid)
        con.commit()
    except Exception as exc:
        try:
            con.rollback()
        except Exception:
            pass
        failed = sorted(want - set(closed))
        closed = []
    finally:
        try:
            con.close()
        except Exception:
            pass
    return closed, failed


RELEASE_AUTO_START = '【系统自动生成·闭环摘要】'
RELEASE_AUTO_END = '【系统自动生成结束】'


def _strip_release_auto(content):
    """去掉上一次的系统摘要块，保留产品负责人自己写的段落。"""
    text = (content or '').strip()
    if RELEASE_AUTO_START not in text:
        return text
    before, rest = text.split(RELEASE_AUTO_START, 1)
    after = ''
    if RELEASE_AUTO_END in rest:
        after = rest.split(RELEASE_AUTO_END, 1)[1].strip()
    return (before.strip() + ('\n\n' + after if after else '')).strip()


def _compose_release_content(base, v, checked_demands=None, checked_defects=None, demands=None, defects=None):
    """把测试情况 + 需求/缺陷勾选结果写成可读的版本说明，并允许产品负责人在块外微调。"""
    demands = demands if demands is not None else _orders_of_version(v.get('version_no') or '',
                                                                        v.get('product_code') or '')
    defects = defects if defects is not None else _release_defects(v.get('version_no') or '',
                                                                   v.get('product_code') or '')
    checked_demands = set(int(x) for x in (checked_demands or set()) if str(x).isdigit())
    checked_defects = set(int(x) for x in (checked_defects or set()) if str(x).isdigit())
    open_demands = [d for d in demands if int(d['id']) not in checked_demands]
    open_defects = [d for d in defects if int(d['id']) not in checked_defects]
    release_type = '完整发布' if (not open_demands and not open_defects) else '有条件发布'
    note = (v.get('release_review_submit_note') or '').strip() or '测试侧未填写测试情况'
    lines = [RELEASE_AUTO_START,
             '测试情况：%s' % note,
             '需求闭环：共 %d 条，已关闭 %d 条，未关闭 %d 条。'
             % (len(demands), len(demands) - len(open_demands), len(open_demands))]
    if demands and open_demands:
        lines.append('未关闭需求：' + '、'.join('%s %s' % (d.get('no') or '', d.get('title') or '')
                                                for d in open_demands[:12])
                     + (' 等 %d 条' % len(open_demands) if len(open_demands) > 12 else ''))
    elif not demands:
        lines.append('本版为纯回归版本，无版本规划需求。')
    lines.append('缺陷闭环：共 %d 条，已关闭 %d 条，未关闭 %d 条。'
                 % (len(defects), len(defects) - len(open_defects), len(open_defects)))
    if open_defects:
        lines.append('未关闭缺陷：' + '、'.join(str(d.get('bug_no') or ('BUG-%04d' % int(d['id'])))
                                                for d in open_defects[:12])
                     + (' 等 %d 条' % len(open_defects) if len(open_defects) > 12 else ''))
    elif not defects:
        lines.append('本版未登记缺陷。')
    lines += ['按当前验收/关闭状态判定：%s。' % release_type]
    pkg = _release_test_package(v.get('version_no') or '', v.get('product_code') or '')
    if pkg:
        lines.append('发布版本包：%s / %s / SHA256 %s（复用测试迭代上传件，未重复上传）'
                     % (pkg.get('bundle', {}).get('bundle_no') or '-',
                        pkg.get('file_name') or '-', pkg.get('sha256') or '-'))
    lines += [RELEASE_AUTO_END]
    base_text = _strip_release_auto(base)
    return (base_text + ('\n\n' if base_text else '') + '\n'.join(lines)).strip()


def _release_leftover(v, release=None):
    """发布后仍待收口的项：按当前真实状态算，不拿冻结时的旧清单糊弄人。"""
    # v17.11.7.0：遗留清单 = 未关闭需求 + 未关闭缺陷（验收已取消，不再有“未验收”这一档）
    demands = [d for d in _orders_of_version(v.get('version_no') or '', v.get('product_code') or '')
               if (d.get('status') or '') not in ('已关闭', '已发布')]
    defects = [d for d in _release_defects(v.get('version_no') or '', v.get('product_code') or '')
               if defect_open(d.get('status'))]
    # v17.9.43.0：缺陷状态统一显示口径（内部码 '已解决' → “待验证”）
    try:
        from plugins.dept_testing import qt_db as _qtdb
        for d in defects:
            d['status_ui'] = _qtdb.status_label(d.get('status'))
    except Exception:
        pass
    return demands, defects


def sync_release_after_accept(version_no, product=''):
    """产品验收后刷新发布口径，并自动关闭已满足的需求。

    版本发布时未验收的需求留在需求工单；产品负责人后续验收通过后调用这里，
    立即自动关闭该需求，同时按当前真实状态把“有条件发布”刷新为“完整发布”。
    """
    v = _get_version(version_no, product or None)
    if not v or (v.get('status') or '') != '已发布':
        return
    demands = _orders_of_version(v['version_no'], v.get('product_code') or '')
    defects = _release_defects(v['version_no'], v.get('product_code') or '')
    checked_d = [d for d in demands if _demand_accept_state(d)[0]]
    open_demands = [d for d in demands if not _demand_accept_state(d)[0]]
    open_defects = [d for d in defects if defect_open(d.get('status'))]
    checked_f = [int(d['id']) for d in defects if int(d['id']) not in {int(x['id']) for x in open_defects}]
    closed_ids = set(_auto_close_released_demands(v['version_no'], v.get('product_code') or '',
                                                  checked_d, _my_name()))
    # 发布时冻结的需求履历会停在“待验收确认”。验收后自动关闭时补一份“验收后”快照，
    # 让网页履历的最终状态与需求工单一致；发布终稿包内的历史快照保持发布当时原样。
    if closed_ids:
        try:
            from plugins.file_center import trace as trace_mod
            for d in demands:
                if int(d.get('id') or 0) in closed_ids and d.get('no'):
                    trace_mod.freeze_demand(d['no'], actor=_my_name(), source='acceptance')
        except Exception:
            pass
    release_type = '完整发布' if (not open_demands and not open_defects) else '有条件发布'
    data = {
        'demand_total': len(demands), 'demand_closed': len(demands) - len(open_demands),
        'defect_total': len(defects), 'defect_closed': len(defects) - len(open_defects),
        'satisfied_demand_ids': [int(d['id']) for d in checked_d],
        'open_demand_ids': [int(d['id']) for d in open_demands],
        'open_defect_ids': [int(d['id']) for d in open_defects],
    }
    rel = _release_of(v['version_no'], v.get('product_code') or '') or {}
    content = _compose_release_content((rel or {}).get('content') or '', v,
                                       [int(d['id']) for d in checked_d], checked_f,
                                       demands, defects)
    # 这个函数可能由需求工单请求调用，不能按“当前请求插件”取库，必须显式取版本库。
    db = get_plugin_db('version_plan')
    db.execute('UPDATE %s SET release_type=?, release_confirm_json=?, updated_at=? WHERE id=?'
               % _t(L_VERSIONS), (release_type, json.dumps(data, ensure_ascii=False), _now(), v['id']))
    if rel:
        db.execute('UPDATE %s SET content=?, status=?, updated_at=? WHERE version_no=? AND COALESCE(product_code,"")=?'
                   % _t(L_RELEASES), (content, '已发布', _now(), v['version_no'], v.get('product_code') or ''))
    db.commit()

def _release_test_package(no, product):
    """取本版本最近一次已完成测试迭代登记的发布版本包。

    发布评审不重复上传：直接复用部门测试“转测/迭代”里上传的被测包。
    优先取最新已完成批次对应的有效转测包及其主文件；找不到返回空。
    """
    try:
        con = get_plugin_db('dept_testing')
        # 补测/回归轮次的 version_no 是 5.0.0-R2 / 5.0.0-REG，精确相等只会拿到
        # 首轮 RC1，发布页就会把已经修过缺陷的版本仍指向旧包。按基础版本聚合，
        # 取最近完成的迭代包作为发布依据。
        batches = [dict(r) for r in con.execute(
            'SELECT * FROM dt_batches WHERE (version_no=? OR version_no LIKE ?) '
            'AND COALESCE(product_code, "")=? '
            'AND COALESCE(status, "") IN ("测试完成", "已完成", "有条件通过") '
            'ORDER BY COALESCE(completed_at, "") DESC, id DESC',
            (no, (no or '') + '-%', product or '')).fetchall()]
        # 已发布版本不能把“发布后回归”的包当成发布依据。发布说明冻结在评审时刻，
        # 这里同样按 release_review_at 截止，之后补跑的 REG 只进批次历史，不改发布包。
        cutoff = ''
        try:
            vrow = get_db().execute(
                'SELECT release_review_at FROM %s WHERE version_no=? AND COALESCE(product_code,"")=? LIMIT 1'
                % _t(L_VERSIONS), (no, product or '')).fetchone()
            cutoff = (dict(vrow).get('release_review_at') or '') if vrow else ''
        except Exception:
            cutoff = ''
        if cutoff:
            batches = [b for b in batches if not (b.get('completed_at') or '') or (b.get('completed_at') or '') <= cutoff]
        for batch in batches:
            rid = batch.get('round_id')
            if not rid:
                continue
            bundle = con.execute(
                'SELECT * FROM qt_transfer_bundles WHERE round_id=? AND COALESCE(status, "有效")="有效" '
                'ORDER BY id DESC LIMIT 1', (rid,)).fetchone()
            if not bundle:
                continue
            bundle = dict(bundle)
            artifact = None
            if bundle.get('primary_artifact_id'):
                artifact = con.execute(
                    'SELECT * FROM qt_artifacts WHERE id=?', (bundle['primary_artifact_id'],)).fetchone()
            if artifact:
                artifact = dict(artifact)
            elif bundle.get('external_link'):
                artifact = {'file_name': '外部下载链接', 'sha256': '', 'id': None}
            download_url = ''
            if artifact and artifact.get('id'):
                download_url = url_for('dept_testing.artifact_download', aid=artifact['id'])
            return {
                'batch': batch, 'bundle': bundle, 'artifact': artifact or {},
                'download_url': download_url,
                'external_link': bundle.get('external_link') or '',
                'sha256': (artifact or {}).get('sha256') or '',
                'file_name': (artifact or {}).get('file_name') or '',
                'version_no': batch.get('version_no') or '',
            }
    except Exception:
        return {}
    return {}


def _release_blockers(v):
    """发布前的结构门禁；需求/缺陷是否关闭不在这里拦，由发布页按真实状态判定完整/有条件。"""
    no, product = v['version_no'], v['product_code'] or ''
    blockers = []
    if not (v['frozen_at'] or '').strip():
        blockers.append('版本范围未冻结')
    demands = _orders_of_version(no, product)
    if not demands and not int(v.get('regression_only') or 0):
        blockers.append('本版没有需求；若是纯回归/纯补丁版本，请先在版本构成的风险补充里标记「纯回归版本」并写明原因')
    batches = _test_batches(no, product)
    active_batches = [b for b in batches if (b.get('status') or '') != '已作废']
    done_batches = [b for b in active_batches if (b.get('status') or '') in ('测试完成', '已完成')]
    if not done_batches:
        blockers.append('部门测试还没有已完成的批次')
    elif len(done_batches) < len(active_batches):
        blockers.append('还有 %d 个测试批次未完成' % (len(active_batches) - len(done_batches)))
    # v17.8.28.4：发布必须引用测试迭代上传的版本包，不再在发布页重复上传。
    pkg = _release_test_package(no, product)
    if not pkg:
        blockers.append('测试迭代还没有登记发布版本包；请先在部门测试迭代中上传被测版本包')
    elif not (pkg.get('download_url') or pkg.get('external_link')):
        blockers.append('测试迭代的发布版本包缺少可下载文件')
    elif not pkg.get('sha256'):
        blockers.append('测试迭代的发布版本包缺少 SHA256 校验值')
    # v17.8.28.3：版本级交付任务（客户验证包、发布材料）是发布前的实物，
    # 不能出现“测试已完成、版本已发布，WBS 交付任务还剩一半”的自相矛盾状态。
    wbs = wbs_summary([], no, product)
    if wbs.get('version_total') and wbs.get('version_done') < wbs['version_total']:
        blockers.append('版本交付任务还有 %d/%d 未完成；请先完成客户验证包与发布评审材料'
                        % (wbs['version_total'] - wbs['version_done'], wbs['version_total']))
    # 发布说明在评审通过时由需求/缺陷勾选结果自动生成，提交评审前不要求提前填写。
    return blockers, demands, batches


@blueprint.route('/version_plan/versions/<no>/release/submit', methods=['POST'])
def version_release_submit(no):
    _ensure()
    v = _get_version(no, _ver_product() or None)
    if not v:
        flash('版本不存在', 'error')
        return redirect(url_for('version_plan.versions'))
    if not _release_submitter_allowed(v):
        flash('只有这个版本的测试负责人、产品负责人或平台管理员可以提交发布评审', 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    if v['status'] not in ('测试中', '待发布评审') and not _is_admin():
        flash('只有测试阶段或待发布评审的版本可以提交发布评审，当前：%s' % v['status'], 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    if (v.get('release_review_status') or '') == '待评审':
        flash('发布评审已经提交，等待产品负责人确认，不能重复提交', 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    blockers, demands, batches = _release_blockers(v)
    if blockers:
        flash('提交发布评审前还有未闭环项：%s' % '；'.join(blockers), 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    reviewer = _product_owner_name(v.get('product_code'))
    if not reviewer:
        flash('版本所属产品还没有产品负责人，无法发起发布审批；请先在版本规划里指定产品负责人', 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    note = _form('note')
    if not note:
        flash('测试负责人必须填写测试情况：测了哪些范围、结论是什么、还有哪些风险', 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    rollback = _form('rollback_plan').strip()
    if rollback:
        db0 = get_db()
        db0.execute('UPDATE %s SET rollback_plan=?, updated_at=? WHERE id=?' % _t(L_VERSIONS),
                    (rollback, _now(), v['id']))
        db0.commit()
        v['rollback_plan'] = rollback
    if not (v.get('rollback_plan') or '').strip():
        flash('提交发布评审前必须填写回滚方案：出问题怎么退、退到哪个版本、谁执行', 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    db = get_db()
    db.execute('UPDATE %s SET status=?, release_review_status=?, release_reviewer=?, '
               'release_review_submitted_by=?, release_review_submitted_at=?, release_review_submit_note=?, '
               'updated_at=? WHERE id=?' % _t(L_VERSIONS),
               ('待发布评审', '待评审', reviewer, _my_name(), _now(), note, _now(), v['id']))
    db.execute('UPDATE %s SET status=?, updated_at=? WHERE version_no=? AND COALESCE(product_code,"")=?'
               % _t(L_RELEASES), ('待评审', _now(), no, v['product_code'] or ''))
    db.commit()
    try:
        from plugins.file_center.bundle import ensure_bundle
        ensure_bundle(v['product_code'] or '', no, 'review', _my_name())
    except Exception:
        pass
    _log('version', no, '提交发布评审', '评审人 %s（产品 %s）' % (reviewer, v['product_code'] or '未填'))
    flash('已提交发布评审，评审资料包已生成；等待 %s 评审' % reviewer, 'success')
    return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))


def _record_release_decision(db, v, result, reviewer, note, release_type=''):
    """把发布评审结果写成检查项和签核记录，供资料中心/履历直接读取。

    评审记录是评审后的产物：评审通过或驳回时写一条，不要求送审前上传。
    历史版本没有这两张表的记录时，report.py 会从版本表字段还原，不重复补造。
    """
    no = v.get('version_no') or ''
    product = v.get('product_code') or ''
    verdict = '通过' if result == 'pass' else '驳回'
    try:
        db.execute('DELETE FROM %s WHERE version_no=? AND COALESCE(product_code,"")=?'
                   % _t('version_plan_release_checks'), (no, product))
        db.execute('INSERT INTO %s (version_no, product_code, item_no, label, result, evidence, checked_by, checked_at) '
                   'VALUES (?,?,?,?,?,?,?,?)' % _t('version_plan_release_checks'),
                   (no, product, 1, '发布评审', verdict, release_type or '', reviewer, _now()))
        db.execute('DELETE FROM %s WHERE version_no=? AND COALESCE(product_code,"")=?'
                   % _t('version_plan_release_signoffs'), (no, product))
        db.execute('INSERT INTO %s (version_no, product_code, role, reviewer, verdict, comment, signed_at) '
                   'VALUES (?,?,?,?,?,?,?)' % _t('version_plan_release_signoffs'),
                   (no, product, '产品负责人', reviewer, verdict, note or '', _now()))
        return True
    except Exception:
        # 评审记录写失败不能反向阻断版本发布；资料中心会从版本表字段还原。
        return False


@blueprint.route('/version_plan/versions/<no>/release/review', methods=['POST'])
def version_release_review(no):
    _ensure()
    v = _get_version(no, _ver_product() or None)
    if not v:
        flash('版本不存在', 'error')
        return redirect(url_for('version_plan.versions'))
    if v['status'] != '待发布评审' or (v.get('release_review_status') or '') != '待评审':
        flash('当前没有待产品负责人确认的发布评审（版本 %s / 评审 %s）'
              % (v['status'], v.get('release_review_status') or '未提交'), 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    if not _release_reviewer_allowed(v):
        flash('发布审批只能由产品「%s」的负责人确认；当前账号无权操作' % (v['product_code'] or '未指定'), 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    result = _form('result')
    note = _form('note')
    if result not in ('pass', 'reject'):
        flash('请选择评审通过或驳回', 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    if not note:
        flash('发布评审必须写评审意见', 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    # v17.11.7.0：一屏三点——勾选关闭需求 / 确认测试情况 / 确认发布。
    if result == 'pass' and _form('test_confirm') != '1':
        flash('发布前请先勾选「我已核对本轮测试结论与遗留缺陷」', 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    close_ids = {int(x) for x in request.form.getlist('close_ids') if str(x).isdigit()}
    risk_note = _form('risk_note')
    latest = _latest_round(v)
    latest_conclusion = (latest.get('conclusion') or '').strip()
    risky = latest_conclusion != '通过'
    if result == 'pass' and risky:
        if _form('risk_ack') != '1':
            flash('本轮测试结论为「%s」，不能按正常发布处理：请勾选「我已知悉并接受遗留风险」'
                  '（带遗留发布由产品负责人承担）' % (latest_conclusion or '未判定'), 'error')
            return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
        if len(risk_note) < 10:
            flash('带遗留发布必须写明接受的风险与兜底安排，至少 10 个字', 'error')
            return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    db = get_db()
    try:
        if result == 'pass':
            blockers, demands, batches = _release_blockers(v)
            if blockers:
                flash('发布门禁未通过：%s' % '；'.join(blockers), 'error')
                return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
            _ignored, defects = _release_closure(v)
            plan_closed = {int(d['id']) for d in demands
                           if int(d['id']) in close_ids or (d.get('status') or '') == '已关闭'}
            open_demands = [d for d in demands if int(d['id']) not in plan_closed]
            open_defects = [d for d in defects if defect_open(d.get('status'))]
            closed_defects = [d for d in defects if not defect_open(d.get('status'))]
            # v17.11.7.0：本轮结论不是「通过」（带遗留发布）时不能记成“完整发布”，
            # 否则发布说明与确认单会自相矛盾。
            release_type = ('完整发布' if (not open_demands and not open_defects and not risky)
                            else '有条件发布')
            rel = _release_of(no, v['product_code'] or '') or {}
            base_content = _form('release_content') or (rel.get('content') or '')
            release_content = _compose_release_content(base_content, v, plan_closed,
                                                       {int(d['id']) for d in closed_defects},
                                                       demands, defects)
            if risky:
                release_content = (release_content + '\n\n【产品负责人接受遗留风险】%s'
                                   % risk_note.strip()).strip()
            confirm_json = json.dumps({
                'demand_total': len(demands), 'demand_closed': len(demands) - len(open_demands),
                'defect_total': len(defects), 'defect_closed': len(closed_defects),
                'closed_demand_ids': sorted(plan_closed),
                'open_demand_ids': [d['id'] for d in open_demands],
                'open_defect_ids': [d['id'] for d in open_defects],
                'test_conclusion': latest_conclusion or '未判定',
                'test_round': latest.get('round_name') or latest.get('version_no') or '',
                'risk_ack': bool(risky),
                'risk_note': risk_note if risky else '',
                'test_confirmed': True,
            }, ensure_ascii=False)
            db.execute('UPDATE %s SET status=?, status_override="", release_review_status=?, release_review_by=?, '
                       'release_review_at=?, release_review_note=?, release_type=?, release_confirm_json=?, '
                       'released_at=?, updated_at=? WHERE id=?'
                       % _t(L_VERSIONS),
                       ('已发布', '已通过', _my_name(), _now(),
                        (note + ('｜带遗留发布：' + risk_note if risky else '')), release_type,
                        confirm_json, _now(), _now(), v['id']))
            if rel:
                db.execute('UPDATE %s SET status=?, content=?, rollback_plan=?, updated_at=? '
                           'WHERE version_no=? AND COALESCE(product_code,"")=?'
                           % _t(L_RELEASES), ('已发布', release_content, v.get('rollback_plan') or '',
                                              _now(), no, v['product_code'] or ''))
            else:
                db.execute('INSERT INTO %s (version_no, product_code, content, status, rollback_plan, '
                           'created_at, updated_at, finalized_by) VALUES (?,?,?,?,?,?,?,?)'
                           % _t(L_RELEASES), (no, v['product_code'] or '', release_content, '已发布',
                                              v.get('rollback_plan') or '', _now(), _now(), _my_name()))
            _record_release_decision(db, v, 'pass', _my_name(), note, release_type)
            db.commit()
            # 勾选的需求在发布后统一关闭，留完整关闭字段与履历；关闭失败不影响已发布事实。
            closed_ids, close_failed = _close_demands_at_release(
                v, demands, plan_closed, _my_name(), note)
            try:
                from plugins.file_center.bundle import ensure_bundle
                ensure_bundle(v['product_code'] or '', no, 'final', _my_name())
            except Exception as e:
                flash('版本已发布，但终稿资料包生成失败：%s；可到资料中心重新生成' % e, 'warning')
            if close_failed:
                flash('版本已发布，但有 %d 条需求关闭失败（#%s），请到需求工单手动关闭'
                      % (len(close_failed), '、'.join(str(x) for x in close_failed)), 'warning')
            _log('version', no, '发布评审通过',
                 '%s；本轮结论 %s；关闭需求 %d/%d；未关闭 %d 条；缺陷关闭 %d/%d；评审人 %s%s'
                 % (release_type, latest_conclusion or '未判定', len(closed_ids), len(demands),
                    len(open_demands), len(closed_defects), len(defects), _my_name(),
                    ('；带遗留发布：' + risk_note if risky else '')))
            flash('版本已发布：%s。本轮测试结论「%s」；已关闭 %d 条需求，未关闭 %d 条（仍可被后续版本/独立测试纳入）。'
                  '%s'
                  % (release_type, latest_conclusion or '未判定', len(closed_ids), len(open_demands),
                     ('本版为带遗留发布，风险说明已写入发布说明。' if risky else '')), 'success')
        else:
            db.execute('UPDATE %s SET status=?, release_review_status=?, release_review_by=?, '
                       'release_review_at=?, release_review_note=?, release_type="", release_confirm_json="", '
                       'updated_at=? WHERE id=?'
                       % _t(L_VERSIONS), ('测试中', '已驳回', _my_name(), _now(), note, _now(), v['id']))
            db.execute('UPDATE %s SET status=?, updated_at=? WHERE version_no=? AND COALESCE(product_code,"")=?'
                       % _t(L_RELEASES), ('草稿', _now(), no, v['product_code'] or ''))
            _record_release_decision(db, v, 'reject', _my_name(), note)
            _log('version', no, '发布评审驳回', '评审人 %s：%s' % (_my_name(), note))
            flash('发布评审已驳回，版本回到「测试中」', 'success')
        db.commit()
    except Exception as exc:
        try:
            db.rollback()
        except Exception:
            pass
        import traceback
        traceback.print_exc()
        try:
            from flask import current_app
            current_app.logger.exception('版本发布评审失败：%s %s', no, v.get('product_code') or '')
        except Exception:
            pass
        # 提交可能已经成功，后续资料包/日志/自动关闭失败不能谎报“没有发布”。
        try:
            after = db.execute('SELECT status, release_review_status FROM %s WHERE id=?' % _t(L_VERSIONS),
                               (v['id'],)).fetchone()
            published = bool(after and (after['status'] or '') == '已发布')
        except Exception:
            published = False
        if published:
            flash('版本已发布，但发布后处理未全部完成：%s；请到资料中心检查终稿资料包，或重新生成' % exc, 'warning')
        else:
            flash('发布失败：%s；版本仍停在「待发布评审」，数据未写入，可修正后重试' % exc, 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))


@blueprint.route('/version_plan/versions/<no>/release/leftover/close', methods=['POST'])
def version_release_leftover_close(no):
    """有条件发布后的遗留项收口：关一条需求/缺陷，全部关完后自动转完整发布。"""
    _ensure()
    v = _get_version(no, _ver_product() or None)
    if not v:
        flash('版本不存在', 'error')
        return redirect(url_for('version_plan.versions'))
    if not _can_manage_version(v):
        flash('只有产品负责人或管理员可以关闭发布遗留项', 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    if (v.get('release_type') or '') != '有条件发布':
        flash('当前版本不是有条件发布，没有遗留项需要收口', 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    kind = _form('kind')
    try:
        item_id = _as_int(_form('item_id') or 0)
    except ValueError:
        item_id = 0
    if kind not in ('demand', 'defect') or item_id <= 0:
        flash('遗留项参数不完整', 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    rel = _release_of(no, v['product_code'] or '') or {}
    try:
        data = json.loads(v.get('release_confirm_json') or '{}')
    except Exception:
        data = {}
    key = 'open_demand_ids' if kind == 'demand' else 'open_defect_ids'
    ids = {int(x) for x in (data.get(key) or []) if str(x).isdigit()}
    demands, defects = _release_leftover(v, rel)
    # v17.11.7.0：发布后又被纳入/改挂进来的需求不在发布时刻的快照里，
    # 只要它现在确实还没关闭、还挂在这个版本上，就允许在这里收口，不能只认快照。
    ids |= {int(x['id']) for x in (demands if kind == 'demand' else defects)}
    if item_id not in ids:
        flash('这条遗留项已经关闭或不在本版遗留清单里', 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    item = next((x for x in (demands if kind == 'demand' else defects) if int(x['id']) == item_id), None)
    if not item:
        flash('遗留项在当前数据里找不到，可能已被删除或改挂其他版本', 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    if kind == 'demand':
        # v17.11.7.0：验收取消后，需求可以直接在版本页收口关闭（与发布评审勾选关闭同一套写法）。
        _closed, _failed = _close_demands_at_release(
            v, [item], [item_id], _my_name(), '发布后遗留收口（版本 %s）' % no)
        if _failed:
            flash('需求关闭失败，请到需求工单手动关闭', 'error')
            return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
        label = item.get('no') or ('#%s' % item_id)
    else:
        qcon = get_plugin_db('dept_testing')
        try:
            qcon.execute('UPDATE qt_defects SET status=?, verified_by=?, verified_by_name=?, verified_at=?, updated_at=? WHERE id=?',
                         ('已关闭', _me(), _my_name(), _now(), _now(), item_id))
            qcon.commit()
        finally:
            try:
                qcon.close()
            except Exception:
                pass
        label = item.get('bug_no') or ('BUG-%04d' % item_id)
    ids = [x for x in ids if x != item_id]
    data[key] = ids
    data['demand_closed'] = int(data.get('demand_total') or 0) - len([x for x in (data.get('open_demand_ids') or []) if str(x).isdigit()])
    data['defect_closed'] = int(data.get('defect_total') or 0) - len([x for x in (data.get('open_defect_ids') or []) if str(x).isdigit()])
    complete = not data.get('open_demand_ids') and not data.get('open_defect_ids')
    # 版本说明必须和收口结果同步：每关一条就重算自动摘要，避免“已经转完整发布，
    # 版本说明里还写着有条件发布 / 还列着已关闭的遗留项”。
    all_demands = _orders_of_version(no, v['product_code'] or '')
    all_defects = _release_defects(no, v['product_code'] or '')
    checked_d = [d['id'] for d in all_demands if str(d['id']) not in {str(x) for x in (data.get('open_demand_ids') or [])}]
    checked_f = [d['id'] for d in all_defects if str(d['id']) not in {str(x) for x in (data.get('open_defect_ids') or [])}]
    new_content = _compose_release_content((rel or {}).get('content') or '', v,
                                           checked_d, checked_f, all_demands, all_defects)
    db = get_db()
    db.execute('UPDATE %s SET release_confirm_json=?, release_type=?, updated_at=? WHERE id=?'
               % _t(L_VERSIONS), (json.dumps(data, ensure_ascii=False),
                                  '完整发布' if complete else '有条件发布', _now(), v['id']))
    db.execute('UPDATE %s SET content=?, status=?, updated_at=? WHERE version_no=? AND COALESCE(product_code,"")=?'
               % _t(L_RELEASES), (new_content, '已发布' if complete else '待发布',
                                  _now(), no, v['product_code'] or ''))
    db.commit()
    _log('version', no, '发布遗留项收口', '%s：%s；%s' % (kind, label, '已转为完整发布' if complete else '仍有遗留项'))
    flash(('遗留项已全部收口，版本已转为完整发布' if complete else '已关闭遗留项：%s' % label), 'success')
    return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))


def _version_lock_key(v):
    return '%s|%s' % ((v.get('product_code') or '').strip(), (v.get('version_no') or '').strip())


def _version_unfreeze_view(v):
    """版本详情页的解除冻结状态：待审批申请 + 最近一次结果。"""
    key = _version_lock_key(v)
    return {'pending': lock_service.pending_for_target('version_scope_unfreeze', key),
            'latest': lock_service.latest_for_target('version_scope_unfreeze', key),
            'kind': 'version_scope_unfreeze'}


@blueprint.route('/version_plan/versions/<no>/unfreeze-request', methods=['POST'])
def version_unfreeze_request(no):
    """普通产品负责人提交解除需求冻结申请；管理员审批通过后才回到规划中。"""
    _ensure()
    v = _get_version(no, _ver_product() or None)
    if not v:
        flash('版本不存在', 'error')
        return redirect(url_for('version_plan.versions'))
    if not _can_manage_version(v):
        flash('你不是产品「%s」的负责人，不能申请解除冻结' % (v['product_code'] or '未指定'), 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    if _is_admin():
        flash('系统管理员可直接强制解冻，无需提交申请', 'info')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    if v['status'] == '规划中' and not (v['frozen_at'] or '').strip():
        flash('版本当前是「规划中」，需求构成未冻结，可以直接增删需求', 'info')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    if v['status'] == '已归档':
        flash('已归档版本不能再解除冻结', 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    key = _version_lock_key(v)
    if lock_service.active_for_target('version_scope_unfreeze', key):
        flash('当前已有管理员批准的窗口，可以直接增删需求；调整完请重新冻结', 'info')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    reason = _form('reason')
    if len(reason) < 5:
        flash('请写清为什么要解除冻结（新增/移出哪些需求及原因），至少 5 个字', 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    detail_url = url_for('version_plan.version_detail', no=no, product=v['product_code'])
    ok, msg, req_id = lock_service.submit_request(
        'version_scope_unfreeze', 'version_plan', v['id'], key,
        '%s / %s · 解除需求冻结' % (v['product_code'] or '未指定产品', no), reason,
        _my_name(), session.get('user_role') or '', {'url': detail_url})
    if not ok:
        flash(msg, 'error')
        return redirect(detail_url)
    _log('version', no, '提交解除冻结申请', '申请单 #%s：%s' % (req_id, reason))
    flash('解除冻结申请已提交，等待系统管理员审批；通过后版本回到「规划中」', 'success')
    return redirect(detail_url)


@blueprint.route('/version_plan/versions/<no>/unfreeze-cancel', methods=['POST'])
def version_unfreeze_cancel(no):
    _ensure()
    v = _get_version(no, _ver_product() or None)
    if not v:
        abort(404)
    req_id = request.form.get('request_id', type=int)
    ok, msg = lock_service.cancel_request(req_id, _my_name())
    flash(msg, 'success' if ok else 'error')
    return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))


@lock_service.register_executor('version_scope_unfreeze')
def _exec_version_scope_unfreeze(req, reviewer):
    # 审批入口在平台主库；版本规划有自己的库，必须显式取插件库执行解冻与留痕。
    con = get_plugin_db('version_plan')
    try:
        vid = int(req.get('target_id') or 0)
        row = con.execute('SELECT * FROM %s WHERE id=?' % _t(L_VERSIONS), (vid,)).fetchone()
        if not row:
            return False, '版本不存在或已删除', None
        v = dict(row)
        if v['status'] == '已归档':
            return False, '已归档版本不能再解除冻结', None
        if v['status'] == '规划中' and not (v['frozen_at'] or '').strip():
            return False, '版本当前已是「规划中」，无需解冻', None
        logline = '[%s] %s 审批解除冻结：%s\n' % (_now(), reviewer, req.get('reason') or '')
        con.execute('UPDATE %s SET status=?, status_override=?, frozen_at="", frozen_by="", '
                    'scope_frozen_at="", unfreeze_log=COALESCE(unfreeze_log,"")||?, updated_at=? WHERE id=?'
                    % _t(L_VERSIONS), ('规划中', '规划中', logline, _now(), vid))
        con.execute('INSERT INTO %s (obj_type, obj_no, action, detail, operator, created_at) VALUES (?,?,?,?,?,?)'
                    % _t(L_LOGS), ('version', v['version_no'], '审批解除冻结',
                                   '%s（产品 %s）' % (req.get('reason') or '', v['product_code'] or '未填'),
                                   reviewer, _now()))
        con.commit()
    finally:
        con.close()
    return True, '已批准，版本回到「规划中」，可以增删需求；调整完请重新冻结', {'valid_until': ''}


@blueprint.route('/version_plan/versions/<no>/unfreeze', methods=['POST'])
def version_unfreeze(no):
    _ensure()
    v = _get_version(no, _ver_product() or None)
    if not v or not _is_admin():
        flash('只有管理员可以强制解冻', 'error')
        return redirect(url_for('version_plan.versions'))
    reason = _form('reason')
    if not reason:
        flash('强制解冻必须填原因', 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    db = get_db()
    logline = '[%s] %s 强制解冻：%s\n' % (_now(), _my_name(), reason)
    # v17.8.28.0：解冻必须清掉冻结事实，否则页面会继续按 frozen_at 认为“已冻结”，
    # 导致解冻后重新冻结入口消失（残留状态）。冻结日志保留在 unfreeze_log。
    db.execute('UPDATE %s SET status=?, status_override=?, frozen_at="", frozen_by="", '
               'scope_frozen_at="", unfreeze_log=COALESCE(unfreeze_log,"")||?, updated_at=? WHERE id=?'
               % _t(L_VERSIONS), ('规划中', '规划中', logline, _now(), v['id']))
    db.commit()
    _log('version', no, '强制解冻', '%s（产品 %s）' % (reason, v['product_code'] or '未填'))
    flash('已强制解冻，版本回到「规划中」；调整完需求后可重新冻结', 'success')
    return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))


@blueprint.route('/version_plan/versions/<no>/auto-status', methods=['POST'])
def version_auto_status(no):
    """解除人工锁定，立即按需求/WBS/测试事实重新对齐主状态。"""
    _ensure()
    v = _get_version(no, _ver_product() or None)
    if not v:
        flash('版本不存在', 'error')
        return redirect(url_for('version_plan.versions'))
    if not (_can_manage_version(v) or _is_admin()):
        flash('只有产品负责人或管理员可以恢复自动流转', 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    db = get_db()
    db.execute('UPDATE %s SET status_override="", updated_at=? WHERE id=?' % _t(L_VERSIONS), (_now(), v['id']))
    db.commit()
    target = reconcile_version_status(no, v['product_code'] or '', _my_name())
    _log('version', no, '恢复自动流转', '按全链路事实对齐为「%s」' % target)
    flash('已恢复自动流转，当前状态：%s' % target, 'success')
    return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))


# ---------------------------------------------------------------- 发布说明
@blueprint.route('/version_plan/versions/<no>/release', methods=['POST'])
def version_release(no):
    _ensure()
    v = _get_version(no, _ver_product() or None)
    if not v:
        flash('版本不存在', 'error')
        return redirect(url_for('version_plan.versions'))
    if not _can_manage_version(v):
        flash('你不是产品「%s」的负责人，不能修改这个版本的发布说明' % (v['product_code'] or '未指定'), 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    if v['status'] not in ('已发布', '已归档'):
        flash('发布说明在发布评审通过后由系统按需求、缺陷和测试结果自动生成；当前阶段不能提前编写', 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))
    db = get_db()
    content = _form('content')
    rollback = _form('rollback_plan')
    rel = _release_of(no, v['product_code'] or '')
    if rel:
        db.execute('UPDATE %s SET content=?, rollback_plan=?, updated_at=? WHERE id=?'
                   % _t(L_RELEASES), (content, rollback, _now(), rel['id']))
    else:
        db.execute('INSERT INTO %s (version_no, product_code, content, status, rollback_plan, created_at, '
                   'updated_at, finalized_by) VALUES (?,?,?,?,?,?,?,?)' % _t(L_RELEASES),
                   (no, v['product_code'] or '', content, '草稿', rollback, _now(), _now(), _my_name()))
    db.commit()
    _log('version', no, '更新发布说明', '产品 %s' % (v['product_code'] or '未填'))
    flash('发布说明已保存', 'success')
    return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code']))


@blueprint.route('/version_plan/versions/<no>/release.md')
def version_release_md(no):
    _ensure()
    v = _get_version(no, _ver_product() or None)
    if not v:
        return Response('版本不存在', mimetype='text/plain; charset=utf-8')
    if v['status'] not in ('已发布', '已归档'):
        return Response('发布说明在测试完成并经发布评审通过后生成，当前阶段不能导出。',
                        status=403, mimetype='text/plain; charset=utf-8')
    rel = _release_of(no, v['product_code'] or '') or {}
    ds = _orders_of_version(no, v['product_code'] or '')
    lines = ['# %s %s 发布说明' % (v['product_code'] or '', no), '',
             '- 版本类型：%s' % v['vtype'],
             '- 状态：%s' % v['status'],
             '- 需求冻结日：%s　提测日：%s　发布日：%s' % (v['freeze_date'] or '-', v['test_date'] or '-',
                                              v['release_date'] or '-'),
             '- 目标客户：%s' % (v['target_customers'] or '-'), '',
             '## 需求清单（%d 条）' % len(ds), '']
    for d in ds:
        lines.append('- %s %s（%s）' % (d.get('no') or '待编号', d['title'], d['status']))
    lines += ['', '## 发布内容', '', rel.get('content') or '（未填写）', '',
              '## 回滚方案', '', rel.get('rollback_plan') or v.get('rollback_plan') or '（未填写）']
    # 发布说明必须能追溯过程：版本、需求、测试任务、缺陷、资料包都给绝对链接。
    base = request.host_url.rstrip('/')
    detail = base + url_for('version_plan.version_detail', no=no, product=v['product_code'])
    campaign_id = 0
    try:
        qdb = get_plugin_db('dept_testing')
        row = qdb.execute('SELECT id FROM qt_campaigns WHERE COALESCE(product_code,"")=? '
                          'AND COALESCE(target_version,"")=? ORDER BY id DESC LIMIT 1',
                          (v['product_code'] or '', no)).fetchone()
        campaign_id = int(row['id']) if row else 0
    except Exception:
        campaign_id = 0
    lines += ['', '## 过程追溯', '',
              '- 版本详情：%s' % detail,
              '- 需求清单：%s#version-demands' % detail,
              '- 部门测试任务：%s' % ((base + url_for('dept_testing.task_detail', cid=campaign_id))
                                      if campaign_id else '（本版没有测试任务）'),
              '- 缺陷台账：%s' % ((base + url_for('dept_testing.defects') + '?campaign_id=%s' % campaign_id)
                                  if campaign_id else '（本版没有测试任务）'),
              '- 发布资料包：%s' % (base + url_for('file_center.bundles'))]
    return Response('\n'.join(lines), mimetype='text/markdown; charset=utf-8',
                    headers={'Content-Disposition': 'attachment; filename="release_%s_%s.md"'
                             % ((v['product_code'] or 'NA').replace('/', '_'), no.replace('/', '_'))})


# ---------------------------------------------------------------- 产品
@blueprint.route('/version_plan/products', methods=['GET', 'POST'])
def products():
    _ensure()
    if request.method == 'POST':
        if not _is_admin():
            flash('只有平台管理员可以新增产品档案', 'error')
            return redirect(url_for('version_plan.products'))
        code = _form('code')
        name = _form('name')
        if not code or not name:
            flash('产品编号与名称都必填', 'error')
        else:
            db = get_db()
            try:
                db.execute('INSERT INTO %s (code, name, owner, status, description, created_at, updated_at) '
                           'VALUES (?,?,?,?,?,?,?)' % _t(L_PRODUCTS),
                           (code, name, _form('owner'), _form('status', '启用'), _form('description'),
                            _now(), _now()))
                db.commit()
                flash('产品已新增', 'success')
            except sqlite3.IntegrityError:
                flash('产品编号或名称已存在', 'error')
        return redirect(url_for('version_plan.products'))
    return render_template('vp_products.html', active='products', rows=_products(),
                           is_admin=_is_admin(), is_platform_admin=_is_platform_admin())


@blueprint.route('/version_plan/products/<code>/edit', methods=['POST'])
def product_edit(code):
    _ensure()
    if not _is_admin():
        flash('只有平台管理员可以修改产品档案', 'error')
        return redirect(url_for('version_plan.products'))
    db = get_db()
    row = db.execute('SELECT * FROM %s WHERE code=?' % _t(L_PRODUCTS), (code,)).fetchone()
    if not row:
        flash('产品不存在', 'error')
        return redirect(url_for('version_plan.products'))
    db.execute('UPDATE %s SET name=?, owner=?, status=?, description=?, updated_at=? WHERE code=?'
               % _t(L_PRODUCTS),
               (_form('name', row['name']), _form('owner'), _form('status', '启用'),
                _form('description'), _now(), code))
    db.commit()
    flash('产品已更新', 'success')
    return redirect(url_for('version_plan.products'))


def _version_delete_blockers(v):
    """平台管理员删除错误版本前的下游引用检查。

    版本号只在产品内唯一；所有检查都必须带产品，避免误伤其他产品的同名版本。
    任一检查无法执行时按“有引用”处理，宁可拦住也不静默放过。
    """
    vno = v['version_no']
    pcode = v['product_code'] or ''
    vid = int(v['id'])
    refs = []
    db = get_db()
    try:
        n = db.execute(
            'SELECT COUNT(*) FROM %s WHERE id<>? AND COALESCE(product_code,"")=? '
            'AND (COALESCE(base_version_no,"")=? OR COALESCE(merge_target_no,"")=?)'
            % _t(L_VERSIONS), (vid, pcode, vno, vno)).fetchone()[0]
        if n:
            refs.append('%d 个其他版本把它作为基线/合回目标' % n)
    except Exception:
        refs.append('无法核对其他版本引用')
    try:
        n = db.execute(
            'SELECT COUNT(*) FROM %s WHERE COALESCE(product_code,"")=? AND '
            '(COALESCE(current_version_no,"")=? OR COALESCE(integrating_version_no,"")=? '
            'OR COALESCE(merge_target_no,"")=?)'
            % _t(L_CUSTOMERS), (pcode, vno, vno, vno)).fetchone()[0]
        if n:
            refs.append('%d 个客户档案正在使用该版本' % n)
    except Exception:
        refs.append('无法核对客户档案引用')
    try:
        dcon = get_plugin_db('demand_order')
        n = dcon.execute(
            'SELECT COUNT(*) FROM demand_order_orders WHERE version_no=? AND '
            '(COALESCE(product_code,"")=? OR COALESCE(version_product,"")=?)',
            (vno, pcode, pcode)).fetchone()[0]
        if n:
            refs.append('%d 条需求工单' % n)
    except Exception:
        refs.append('无法核对需求工单引用')
    try:
        wcon = get_plugin_db('wbs')
        n = wcon.execute(
            'SELECT COUNT(*) FROM wbs_projects WHERE version_no=? AND COALESCE(product_code,"")=?',
            (vno, pcode)).fetchone()[0]
        if n:
            refs.append('%d 个 WBS 项目' % n)
        n = wcon.execute(
            'SELECT COUNT(*) FROM wbs_tasks WHERE version_no=? AND COALESCE(version_product,"")=?',
            (vno, pcode)).fetchone()[0]
        if n:
            refs.append('%d 个 WBS 任务' % n)
    except Exception:
        refs.append('无法核对 WBS 引用')
    try:
        qcon = get_plugin_db('dept_testing')
        n = qcon.execute(
            'SELECT COUNT(*) FROM qt_campaigns WHERE target_version=? AND COALESCE(product_code,"")=?',
            (vno, pcode)).fetchone()[0]
        if n:
            refs.append('%d 个测试任务' % n)
        n = qcon.execute(
            'SELECT COUNT(*) FROM qt_rounds r JOIN qt_campaigns c ON c.id=r.campaign_id '
            'WHERE r.version_no=? AND COALESCE(c.product_code,"")=?',
            (vno, pcode)).fetchone()[0]
        if n:
            refs.append('%d 个测试迭代' % n)
    except Exception:
        refs.append('无法核对测试任务/迭代引用')
    try:
        fcon = get_plugin_db('file_center')
        n = fcon.execute(
            'SELECT COUNT(*) FROM fc_files WHERE version_no=? AND COALESCE(product_code,"")=?',
            (vno, pcode)).fetchone()[0]
        if n:
            refs.append('%d 个资料文件' % n)
        n = fcon.execute(
            'SELECT COUNT(*) FROM fc_bundles WHERE version_no=? AND COALESCE(product_code,"")=?',
            (vno, pcode)).fetchone()[0]
        if n:
            refs.append('%d 个资料包' % n)
    except Exception:
        refs.append('无法核对资料中心引用')
    return refs


@blueprint.route('/version_plan/versions/<no>/delete', methods=['POST'])
def version_delete(no):
    """平台管理员纠错：删除错误创建的版本，已产生下游事实的版本必须拦截。"""
    _ensure()
    if not _is_platform_admin():
        flash('只有平台管理员可以删除版本', 'error')
        return redirect(url_for('version_plan.versions'))
    product = (_form('product') or '').strip()
    v = _get_version(no, product or None)
    if not v:
        flash('版本不存在，或同名版本需要指定产品后再删除', 'error')
        return redirect(url_for('version_plan.versions'))
    refs = _version_delete_blockers(v)
    if refs:
        flash('版本 %s 仍被引用（%s），不能删除。请先把需求移出版本、清理 WBS/测试任务/资料包引用，或改为归档。'
              % (no, '、'.join(refs)), 'error')
        return redirect(url_for('version_plan.version_detail', no=no, product=v['product_code'] or ''))
    db = get_db()
    db.execute('DELETE FROM %s WHERE version_no=? AND COALESCE(product_code,"")=?'
               % _t(L_RELEASES), (no, v['product_code'] or ''))
    db.execute('DELETE FROM %s WHERE id=?' % _t(L_VERSIONS), (v['id'],))
    db.commit()
    try:
        from plugin_system import log_operation
        log_operation('version_plan', 'admin_delete',
                      '平台管理员删除版本 %s（%s）' % (no, v['product_code'] or '未指定产品'),
                      operator=_my_name())
    except Exception:
        pass
    flash('版本 %s 已删除。' % no, 'success')
    return redirect(url_for('version_plan.versions'))


@blueprint.route('/version_plan/products/<code>/delete', methods=['POST'])
def product_delete(code):
    _ensure()
    if not _is_platform_admin():
        flash('只有平台管理员可以删除产品', 'error')
        return redirect(url_for('version_plan.products'))
    db = get_db()
    row = db.execute('SELECT * FROM %s WHERE code=?' % _t(L_PRODUCTS), (code,)).fetchone()
    if not row:
        flash('产品不存在', 'error')
        return redirect(url_for('version_plan.products'))

    refs = []
    used = db.execute('SELECT COUNT(*) c FROM %s WHERE product_code=?' % _t(L_VERSIONS),
                      (code,)).fetchone()['c']
    if used:
        refs.append('%d 个版本' % used)
    try:
        dcon = get_plugin_db('demand_order')
        n = dcon.execute('SELECT COUNT(*) FROM demand_order_orders WHERE product_code=? '
                         'OR version_product=?', (code, code)).fetchone()[0]
        if n:
            refs.append('%d 条需求工单' % n)
    except Exception:
        pass
    try:
        qcon = get_plugin_db('dept_testing')
        n = qcon.execute('SELECT COUNT(*) FROM qt_campaigns WHERE product_code=?',
                         (code,)).fetchone()[0]
        if n:
            refs.append('%d 个测试任务' % n)
        n = qcon.execute('SELECT COUNT(*) FROM qt_modules WHERE product_code=?',
                         (code,)).fetchone()[0]
        if n:
            refs.append('%d 个用例模块' % n)
        n = qcon.execute('SELECT COUNT(*) FROM qt_cases WHERE product_code=?',
                         (code,)).fetchone()[0]
        if n:
            refs.append('%d 条用例' % n)
        n = qcon.execute('SELECT COUNT(*) FROM qt_case_suites WHERE product_code=?',
                         (code,)).fetchone()[0]
        if n:
            refs.append('%d 个用例套件' % n)
    except Exception:
        pass
    try:
        n = db.execute('SELECT COUNT(*) FROM version_plan_customer_products WHERE product_code=?',
                       (code,)).fetchone()[0]
        if n:
            refs.append('%d 条客户在用记录' % n)
        n = db.execute('SELECT COUNT(*) FROM version_plan_customers WHERE product_code=?',
                       (code,)).fetchone()[0]
        if n:
            refs.append('%d 个客户档案' % n)
    except Exception:
        refs.append('无法核对客户档案引用')
    try:
        fcon = get_plugin_db('file_center')
        n = fcon.execute('SELECT COUNT(*) FROM fc_files WHERE product_code=?', (code,)).fetchone()[0]
        if n:
            refs.append('%d 个资料文件' % n)
        n = fcon.execute('SELECT COUNT(*) FROM fc_bundles WHERE product_code=?', (code,)).fetchone()[0]
        if n:
            refs.append('%d 个资料包' % n)
    except Exception:
        refs.append('无法核对资料中心引用')
    if refs:
        flash('产品「%s」仍被引用（%s），不能删除。请先迁移/删除这些关联，或把产品改为「停用」。'
              % (code, '、'.join(refs)), 'error')
        return redirect(url_for('version_plan.products'))

    db.execute('DELETE FROM %s WHERE code=?' % _t(L_PRODUCTS), (code,))
    db.commit()
    try:
        from plugin_system import log_operation
        log_operation('version_plan', 'admin_delete',
                      '平台管理员删除产品 %s（%s）' % (code, row['name']), operator=_my_name())
    except Exception:
        pass
    flash('产品「%s」已删除。' % code, 'success')
    return redirect(url_for('version_plan.products'))


# ---------------------------------------------------------------- 客户
@blueprint.route('/version_plan/customers', methods=['GET', 'POST'])
def customers():
    _ensure()
    if request.method == 'POST':
        if not _is_admin():
            flash('客户档案只有平台管理员可以维护', 'error')
            return redirect(url_for('version_plan.customers'))
        name = _form('name')
        if not name:
            flash('客户名称必填', 'error')
            return redirect(url_for('version_plan.customers'))
        db = get_db()
        fields = ('current_version_no', 'integrating_version_no', 'custom_branch_no',
                  'merge_target_no', 'merge_deadline', 'contact', 'note')
        existed = db.execute('SELECT 1 FROM %s WHERE name=?' % _t(L_CUSTOMERS), (name,)).fetchone()
        if existed:
            sets = ', '.join('%s=?' % f for f in fields)
            db.execute('UPDATE %s SET %s, updated_at=? WHERE name=?' % (_t(L_CUSTOMERS), sets),
                       tuple(_form(f) for f in fields) + (_now(), name))
            flash('客户信息已更新', 'success')
        else:
            db.execute('INSERT INTO %s (name, %s, created_at, updated_at) VALUES (?,%s,?,?)'
                       % (_t(L_CUSTOMERS), ', '.join(fields), ','.join(['?'] * len(fields))),
                       (name,) + tuple(_form(f) for f in fields) + (_now(), _now()))
            flash('客户已新增', 'success')
        db.commit()
        _log('customer', name, '保存客户档案')
        return redirect(url_for('version_plan.customers'))
    rows = _customers()
    for c in rows:
        c['orders'] = _orders("WHERE customer_name=? ORDER BY id DESC", (c['name'],))[:5]
    return render_template('vp_customers.html', active='customers', rows=rows, is_admin=_is_admin(),
                           is_platform_admin=_is_platform_admin())


@blueprint.route('/version_plan/customers/<path:name>/delete', methods=['POST'])
def customer_delete(name):
    """平台管理员纠错：删除错误建档的客户，仍被版本目标客户或需求引用时拦截。"""
    _ensure()
    if not _is_platform_admin():
        flash('只有平台管理员可以删除客户档案', 'error')
        return redirect(url_for('version_plan.customers'))
    db = get_db()
    row = db.execute('SELECT * FROM %s WHERE name=?' % _t(L_CUSTOMERS), (name,)).fetchone()
    if not row:
        flash('客户不存在或已删除', 'error')
        return redirect(url_for('version_plan.customers'))
    refs = []
    try:
        n = db.execute('SELECT COUNT(*) FROM version_plan_customer_products WHERE customer_id=?',
                       (int(row['id']),)).fetchone()[0]
        if n:
            refs.append('%d 条客户在用产品记录' % n)
    except Exception:
        refs.append('无法核对客户在用产品记录')
    try:
        hit = 0
        for vr in db.execute("SELECT target_customers FROM %s WHERE COALESCE(target_customers,'')<>''"
                             % _t(L_VERSIONS)).fetchall():
            parts = [x.strip() for x in re.split(r'[,，、;；]', vr[0] or '') if x.strip()]
            if name in parts:
                hit += 1
        if hit:
            refs.append('%d 个版本把它列为目标客户' % hit)
    except Exception:
        refs.append('无法核对版本目标客户')
    try:
        dcon = get_plugin_db('demand_order')
        n = dcon.execute('SELECT COUNT(*) FROM demand_order_orders WHERE customer_name=?',
                         (name,)).fetchone()[0]
        if n:
            refs.append('%d 条需求工单' % n)
    except Exception:
        refs.append('无法核对需求工单引用')
    if refs:
        flash('客户「%s」仍被引用（%s），不能删除。请先解除版本目标客户/需求关联。'
              % (name, '、'.join(refs)), 'error')
        return redirect(url_for('version_plan.customers'))
    db.execute('DELETE FROM %s WHERE id=?' % _t(L_CUSTOMERS), (int(row['id']),))
    db.commit()
    try:
        from plugin_system import log_operation
        log_operation('version_plan', 'admin_delete',
                      '平台管理员删除客户 %s' % name, operator=_my_name())
    except Exception:
        pass
    flash('客户「%s」已删除。' % name, 'success')
    return redirect(url_for('version_plan.customers'))


# ---------------------------------------------------------------- 历史归档
@blueprint.route('/version_plan/archive')
def archive():
    _ensure()
    released = []
    try:
        vdb = get_plugin_db('version_plan')
        for v in vdb.execute(
                "SELECT * FROM %s WHERE status IN ('已发布','已归档') "
                "ORDER BY COALESCE(release_date,'') DESC, id DESC LIMIT 200" % _t(L_VERSIONS)):
            item = dict(v)
            orders = _orders_of_version(item['version_no'], item.get('product_code') or '')
            item['demand_total'] = len(orders)
            item['demand_closed'] = sum(1 for d in orders if (d.get('status') or '') in DONE_STATUSES)
            try:
                defs = _release_defects(item['version_no'], item.get('product_code') or '')
                item['defect_total'] = len(defs)
                item['defect_open'] = sum(1 for d in defs if defect_open(d.get('status')))
            except Exception:
                item['defect_total'] = item['defect_open'] = 0
            try:
                fdb = get_plugin_db('file_center')
                item['bundle_total'] = fdb.execute(
                    'SELECT COUNT(*) FROM fc_bundles WHERE version_no=? AND COALESCE(product_code,"")=?',
                    (item['version_no'], item.get('product_code') or '')).fetchone()[0]
            except Exception:
                item['bundle_total'] = 0
            released.append(item)
    except Exception:
        released = []
    return render_template('vp_archive.html', active='archive', released=released)


# ---------------------------------------------------------------- 过程包
@blueprint.route('/version_plan/versions/<no>/process-package')
def version_process_package(no):
    """把一个已发布版本的过程产物打成一个 ZIP，供归档/客户交付直接下载。"""
    _ensure()
    v = _get_version(no, _ver_product() or None)
    if not v or (v.get('status') or '') not in ('已发布', '已归档'):
        abort(404)
    product = v.get('product_code') or ''
    orders = _orders_of_version(no, product)
    defects = _release_defects(no, product)
    batches = _test_batches(no, product)
    rel = _release_of(no, product) or {}
    pkg = _release_test_package(no, product)
    cases = []
    try:
        qdb = get_plugin_db('dept_testing')
        cases = [dict(r) for r in qdb.execute(
            'SELECT cs.code, cs.ref_code, cs.title, cs.priority, cs.case_type, cs.module, '
            'cs.steps, cs.expected, c.name AS campaign_name, c.target_version '
            'FROM qt_cases cs JOIN qt_campaigns c ON c.id=cs.campaign_id '
            'WHERE COALESCE(c.target_version,"")=? AND COALESCE(c.product_code,"")=? '
            'ORDER BY c.id, cs.id', (no, product)).fetchall()]
    except Exception:
        cases = []

    def _csv(rows, fields):
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=[x[0] for x in fields], extrasaction='ignore')
        w.writeheader()
        for row in rows:
            w.writerow({k: (row.get(k) if row.get(k) is not None else '') for k, _ in fields})
        return ('\ufeff' + buf.getvalue()).encode('utf-8')

    readme = []
    readme += ['# %s %s 发布过程包' % (product or '未指定', no), '',
               '- 版本状态：%s' % (v.get('status') or ''),
               '- 发布类型：%s' % (v.get('release_type') or '—'),
               '- 发布日期：%s' % (v.get('release_date') or '—'),
               '- 需求：%s 条（关闭 %s 条）' % (len(orders), sum(1 for d in orders if (d.get('status') or '') in DONE_STATUSES)),
               '- 测试批次：发布前 %s 轮，发布后回归 %s 轮' % (
                   sum(1 for b in batches if '-REG' not in (b.get('version_no') or '')),
                   sum(1 for b in batches if '-REG' in (b.get('version_no') or ''))),
               '- 缺陷：%s 条（未关闭 %s 条）' % (len(defects), sum(1 for d in defects if defect_open(d.get('status')))),
               '- 发布包：%s / %s / SHA256 %s' % (
                   (pkg or {}).get('bundle', {}).get('bundle_no') or '—',
                   (pkg or {}).get('file_name') or '—', (pkg or {}).get('sha256') or '—'),
               '', '## 包含文件', '',
               '- `发布说明.md`：评审通过时冻结的发布说明与回滚方案',
               '- `需求清单.csv`：本版需求及验收/关闭状态',
               '- `测试批次.csv`：发布前后全部测试批次与结论',
               '- `测试用例.csv`：任务态用例与来源用例编号',
               '- `缺陷清单.csv`：本版缺陷、处理人、解决说明',
               '']
    rel_md = (rel.get('content') or '（发布说明未生成）')
    rel_md += '\n\n## 回滚方案\n\n' + (rel.get('rollback_plan') or v.get('rollback_plan') or '（未填写）') + '\n'
    data = io.BytesIO()
    import zipfile
    with zipfile.ZipFile(data, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr('README.md', ('\n'.join(readme)).encode('utf-8'))
        z.writestr('发布说明.md', rel_md.encode('utf-8'))
        z.writestr('需求清单.csv', _csv(orders, [
            ('no', '需求编号'), ('title', '标题'), ('status', '状态'), ('accept_result', '验收结果'),
            ('version_no', '版本'), ('owner', '负责人'), ('complete_date', '完成日期')]))
        z.writestr('测试批次.csv', _csv(batches, [
            ('batch_no', '批次'), ('version_no', '测试版本'), ('name', '名称'), ('status', '状态'),
            ('conclusion', '结论'), ('completed_at', '完成时间')]))
        z.writestr('测试用例.csv', _csv(cases, [
            ('code', '任务用例编号'), ('ref_code', '来源用例编号'), ('title', '用例标题'),
            ('priority', '优先级'), ('case_type', '类型'), ('module', '模块'),
            ('campaign_name', '测试任务'), ('target_version', '版本')]))
        z.writestr('缺陷清单.csv', _csv(defects, [
            ('bug_no', '缺陷编号'), ('description', '描述'), ('status', '状态'), ('severity', '严重程度'),
            ('priority', '优先级'), ('assignee', '处理人'), ('requirement_id', '需求'),
            ('case_code', '用例'), ('resolution', '解决说明'), ('found_version', '发现版本')]))
    data.seek(0)
    filename = '%s_%s_过程包.zip' % (product or '版本', no)
    return send_file(data, mimetype='application/zip', as_attachment=True, download_name=filename)


# ---------------------------------------------------------------- 样式
@blueprint.route('/version_plan/vp.css')
def vp_css():
    path = os.path.join(os.path.dirname(__file__), 'static', 'vp.css')
    return Response(open(path, encoding='utf-8').read(), mimetype='text/css')


# ---------------------------------------------------------------- 全局搜索契约
def global_search(q, username):
    """版本/产品搜索；版本页本身对登录用户可见。"""
    q = (q or '').strip()
    if len(q) < 2:
        return []
    from urllib.parse import quote
    db = get_plugin_db(PID) or get_db()
    _ensure()
    out = []
    _vc, _va = listkit.like_any(q, ['version_no', 'product_code', 'modules', 'target_customers'])
    _pc, _pa = listkit.like_any(q, ['code', 'name', 'owner'])
    try:
        try:
            for v in db.execute(
                    'SELECT version_no,product_code,status,modules,target_customers FROM %s '
                    'WHERE %s ORDER BY id DESC LIMIT 8' % (_t(L_VERSIONS), _vc), tuple(_va)):
                out.append({
                    'type': '版本',
                    'title': '%s · %s' % (v['product_code'] or '未指定产品', v['version_no'] or ''),
                    'subtitle': '状态：%s%s' % (v['status'] or '—',
                                              (' · 模块 ' + v['modules'][:40]) if v['modules'] else ''),
                    'url': '/version_plan/versions/%s?product=%s' % (
                        quote(v['version_no'] or ''), quote(v['product_code'] or '')),
                })
        except Exception:
            pass
        try:
            for p in db.execute(
                    'SELECT code,name,owner,status FROM %s WHERE %s '
                    'ORDER BY code LIMIT 5' % (_t(L_PRODUCTS), _pc), tuple(_pa)):
                out.append({
                    'type': '产品',
                    'title': '%s · %s' % (p['code'] or '', p['name'] or ''),
                    'subtitle': '负责人：%s · %s' % (p['owner'] or '—', p['status'] or ''),
                    'url': '/version_plan/versions?product=%s' % quote(p['code'] or ''),
                })
        except Exception:
            pass
    finally:
        try:
            db.close()
        except Exception:
            pass
    return out


# ---------------------------------------------------------------- 工作台待办契约
def my_todos(db, username):
    """待我评审的版本发布评审。"""
    u = (username or '').strip()
    if not u:
        return []
    aliases = {u}
    is_admin = False
    try:
        r = db.execute('SELECT display_name,role FROM users WHERE username=?', (u,)).fetchone()
        if r:
            if r['display_name']:
                aliases.add(r['display_name'])
            is_admin = (r['role'] or '') == 'platform_admin'
    except Exception:
        pass
    pdb = get_plugin_db(PID) or db
    if not pdb:
        return []
    try:
        _ensure()
        marks = ','.join('?' * len(aliases))
        if is_admin:
            # 平台管理员负责兜底发布评审；不能因为没有把名字写进 release_reviewer 就漏提醒。
            rows = pdb.execute(
                'SELECT version_no,product_code,status,release_date,release_reviewer '
                'FROM %s WHERE release_review_status=? '
                'ORDER BY release_date, id' % _t(L_VERSIONS), ('待评审',)).fetchall()
        else:
            rows = pdb.execute(
                'SELECT version_no,product_code,status,release_date,release_reviewer '
                'FROM %s WHERE release_review_status=? AND release_reviewer IN (%s) '
                'ORDER BY release_date, id' % (_t(L_VERSIONS), marks),
                ('待评审',) + tuple(aliases)).fetchall()
    except Exception:
        return []
    finally:
        if pdb is not db:
            try:
                pdb.close()
            except Exception:
                pass
    out = []
    today = date.today()
    seen = set()
    for v in rows:
        due = v['release_date'] or ''
        days = None
        if due:
            try:
                days = (datetime.strptime(due, '%Y-%m-%d').date() - today).days
            except Exception:
                days = None
        level = 'none' if days is None else ('overdue' if days < 0 else ('soon' if days <= 3 else ('near' if days <= 7 else 'later')))
        out.append({
            'id': '%s|%s' % (v['product_code'] or '', v['version_no'] or ''),
            'title': '版本 %s 发布评审' % (v['version_no'] or ''),
            'project': '版本规划%s' % ((' · ' + v['product_code']) if v['product_code'] else ''),
            'code': v['version_no'] or '',
            'action': '评审发布',
            'status': v['status'] or '',
            'todo': '发布评审',
            'due': due,
            'days_left': days,
            'level': level,
            'url': '/version_plan/versions/%s?product=%s' % (v['version_no'] or '', v['product_code'] or ''),
        })
        seen.add(('%s|%s' % (v['product_code'] or '', v['version_no'] or '')).lower())

    # 发布节点已到：测试阶段已到计划发布日期，但还没提交发布评审。
    # 旧口径只提醒“待评审”，节点到期/逾期反而无人收到提示。
    try:
        due_rows = pdb2 = None
        pdb2 = get_plugin_db(PID)
        if pdb2:
            due_rows = pdb2.execute(
                'SELECT version_no,product_code,status,release_date,release_review_status '
                'FROM %s WHERE status=? AND ('
                '  COALESCE(release_review_status,"")=? OR ('
                '    COALESCE(release_date,"")<>"" AND release_date<=? '
                '    AND COALESCE(release_review_status,"") NOT IN (?,?)'
                '  )'
                ') ORDER BY release_date, id' % _t(L_VERSIONS),
                ('测试中', '已驳回', today.strftime('%Y-%m-%d'), '待评审', '已通过')).fetchall()
    except Exception:
        due_rows = []
    finally:
        try:
            if pdb2 and pdb2 is not db:
                pdb2.close()
        except Exception:
            pass
    for v in due_rows or []:
        key = ('%s|%s' % (v['product_code'] or '', v['version_no'] or '')).lower()
        if key in seen:
            continue
        try:
            test_owner = _release_test_owner(dict(v))
        except Exception:
            test_owner = ''
        owners = {x.strip() for x in test_owner.replace('、', ',').split(',') if x.strip()}
        try:
            owners.add((_product_owner_name(v['product_code'] or '') or '').strip())
        except Exception:
            pass
        if not (is_admin or (aliases & owners)):
            continue
        rejected = (v['release_review_status'] or '') == '已驳回'
        try:
            days = (today - datetime.strptime((v['release_date'] or '')[:10], '%Y-%m-%d').date()).days
        except Exception:
            days = 0
        if rejected:
            title = '版本 %s 发布评审已驳回' % (v['version_no'] or '')
            action = '修订并重新提交'
            level, days_left = 'overdue', 0
        else:
            title = '版本 %s 发布节点%s' % (v['version_no'] or '', ('已逾期 %d 天' % days) if days > 0 else '今天到期')
            action = '提交发布评审'
            level, days_left = ('overdue' if days > 0 else 'soon'), -days
        out.append({
            'id': '%s|%s|due' % (v['product_code'] or '', v['version_no'] or ''),
            'title': title,
            'project': '版本规划%s' % ((' · ' + v['product_code']) if v['product_code'] else ''),
            'code': v['version_no'] or '',
            'action': action,
            'status': v['status'] or '',
            'todo': '发布节点',
            'due': v['release_date'] or '',
            'days_left': days_left,
            'level': level,
            'url': '/version_plan/versions/%s?product=%s' % (v['version_no'] or '', v['product_code'] or ''),
        })
    out.sort(key=lambda x: ({'overdue': 0, 'soon': 1, 'near': 2, 'later': 3, 'none': 4}.get(x.get('level'), 9),
                            x.get('days_left') if x.get('days_left') is not None else 9999))
    return out


# ==================== 数据开放（OpenAPI v1，只读） ====================
# 《插件开发规范》§13：平台 AI 按逻辑表名读取，不需要理解本插件内部结构。
OPENAPI_TABLES = [
    ('version_plan_products', '产品', [
        'id', 'code', 'name', 'owner', 'status', 'description', 'created_at', 'updated_at']),
    ('version_plan_versions', '版本', [
        'id', 'version_no', 'vtype', 'product_code', 'base_version_no', 'freeze_date', 'test_date',
        'release_date', 'modules', 'interface_change', 'regression_scope', 'known_issues',
        'target_customers', 'upgrade_path', 'status', 'release_review_status', 'release_reviewer',
        'released_at', 'created_at', 'updated_at']),
    ('version_plan_customers', '客户与版本矩阵', [
        'id', 'name', 'product_code', 'current_version_no', 'integrating_version_no',
        'custom_branch_no', 'merge_target_no', 'merge_deadline', 'contact', 'note', 'updated_at']),
    ('version_plan_releases', '发布说明', [
        'id', 'version_no', 'product_code', 'content', 'status', 'finalized_by', 'rollback_plan',
        'created_at', 'updated_at']),
    ('version_plan_pool', '版本需求池', [
        'id', 'order_id', 'product_code', 'state', 'note', 'prior_status', 'decided_by',
        'created_at', 'updated_at']),
    ('version_plan_logs', '操作日志', [
        'id', 'obj_type', 'obj_no', 'action', 'detail', 'operator', 'created_at']),
    ('version_plan_release_checks', '发布检查项', [
        'id', 'version_no', 'product_code', 'item_no', 'label', 'result', 'evidence',
        'checked_by', 'checked_at']),
    ('version_plan_release_signoffs', '发布签核', [
        'id', 'version_no', 'product_code', 'role', 'reviewer', 'verdict', 'comment', 'signed_at']),
    ('version_plan_customer_products', '客户在用产品', [
        'id', 'customer_id', 'product_code', 'in_use_version', 'upgrading_version']),
]


@blueprint.route('/version_plan/__openapi/datasets')
def openapi_datasets():
    _ensure()
    con = get_plugin_db(PID)
    try:
        tables = []
        for logical, label, fields in OPENAPI_TABLES:
            name = _t(logical)
            try:
                cnt = con.execute('SELECT COUNT(*) FROM %s' % name).fetchone()[0]
            except Exception:
                cnt = 0
            tables.append({'name': logical, 'label': label, 'fields': fields, 'count': cnt})
        return jsonify({'openapi': 'v1', 'plugin': PID, 'tables': tables})
    finally:
        con.close()


@blueprint.route('/version_plan/__openapi/rows')
def openapi_rows():
    logical = (request.args.get('table') or '').strip()
    allowed = {x[0]: x[2] for x in OPENAPI_TABLES}
    if logical not in allowed:
        return jsonify({'error': 'unknown table', 'tables': list(allowed)}), 400
    try:
        limit = min(max(int(request.args.get('limit') or 200), 1), 1000)
        offset = max(int(request.args.get('offset') or 0), 0)
    except (TypeError, ValueError):
        limit, offset = 200, 0
    _ensure()
    name = _t(logical)
    con = get_plugin_db(PID)
    try:
        fields = [r[1] for r in con.execute('PRAGMA table_info(%s)' % name).fetchall()]
        total = con.execute('SELECT COUNT(*) FROM %s' % name).fetchone()[0]
        rows = con.execute('SELECT * FROM %s ORDER BY id LIMIT ? OFFSET ?' % name,
                           (limit, offset)).fetchall()
        keep = [f for f in allowed[logical] if f in fields]
        return jsonify({'table': logical, 'fields': fields,
                        'rows': [{k: r[k] for k in keep} for r in rows],
                        'total': total, 'limit': limit, 'offset': offset})
    finally:
        con.close()


# ------------------------------------------------------------------ 全平台待审批总览契约
def admin_approval_summary(db, username):
    """平台管理员看到的版本发布评审总量。"""
    n = 0
    pdb = None
    try:
        _ensure()
        pdb = get_plugin_db(PID) or db
        n = pdb.execute(
            "SELECT COUNT(*) c FROM %s WHERE release_review_status='待评审'" % _t(L_VERSIONS)
        ).fetchone()['c']
    except Exception:
        n = 0
    finally:
        if pdb is not None and pdb is not db:
            try:
                pdb.close()
            except Exception:
                pass
    return [{
        'key': 'version_release_review',
        'name': '版本发布评审',
        'count': int(n or 0),
        'url': '/version_plan/versions?status=待发布评审',
        'icon': '🚀',
        'note': '已提交发布评审、等待审批的版本',
    }]
