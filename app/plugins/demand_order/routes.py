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
try:
    from timeutil import now_str as _bos_now
    from timeutil import today_str as _bos_today
    from timeutil import fmt as bos_fmt
    from timeutil import TS as BOS_TS
except ImportError:
    from app.timeutil import now_str as _bos_now, today_str as _bos_today, fmt as bos_fmt, TS as BOS_TS
import io
import os
import json
import re
import shutil
import sqlite3
import uuid
from datetime import date, datetime, timedelta
from urllib.parse import parse_qs, unquote, urlencode, urlsplit, urlunparse

from plugins import listkit
import perms
from flask import (Response, abort, flash, g, has_request_context, jsonify, redirect,
                   render_template, request, send_file, send_from_directory, session, url_for)
from markupsafe import escape as html_escape


def _request_cache():
    """请求级小缓存：同一页面内用户、产品、待办判定只查一次。

    需求列表会为每条工单反复解析负责人显示名；没有请求级缓存时，120 条演示数据
    会放大成近千次 users 查询，是页面卡顿的主因。缓存只在单次请求内生效，不跨请求
    持有业务数据，因此不会出现管理员改名后长期不刷新的问题。
    """
    if not has_request_context():
        return None
    cache = getattr(g, '_demand_request_cache', None)
    if cache is None:
        cache = {}
        g._demand_request_cache = cache
    return cache

from plugin_system import create_plugin_table, get_db, get_plugin_db, log_operation
import lock_service
from demand_status import (ACTIVE_STATUSES, CLOSE_SOURCE_LABELS, CLOSE_SOURCE_MANUAL, STATUS_LABELS,
                           CLOSE_SOURCE_REVIEW, LEGACY_STATUS_MAP, NEXT_STEP, STAGE_BY_STATUS,
                           STAGE_CLOSED, STAGE_GROUPS, STATUS_CLOSED, STATUS_FLOW, STATUS_HOLD,
                           STATUS_NEW, STATUS_TEST_PLAN, WORKFLOW_VIEWS, WORKFLOW_VIEW_KEYS,
                           PLAN_BUCKETS, PLAN_BUCKET_HINTS, PLAN_BUCKET_TAG, PLAN_EXCLUDED,
                           CLOSE_SOURCE_WBS, CLOSE_SOURCE_RELEASE_AUTO, CLOSE_TYPE_DONE, CLOSE_TYPE_CANCEL,
                           CLOSE_TYPE_LABELS, close_type_of,
                           missing_plan_fields, plan_bucket_info)

import test_assets
import test_design
from plugins.base import make_blueprint

blueprint = make_blueprint('demand_order', __name__, url_prefix='/demand_orders')

PID = 'demand_order'
L_ORDERS = 'demand_order_orders'
L_SCHEMES = 'demand_order_schemes'
L_TIMELINE = 'demand_order_timeline'
L_TRANSFERS = 'demand_order_transfers'
L_STEPS = 'demand_order_steps'
L_FILES = 'demand_order_attachments'
L_UNLOCK_GRANTS = 'demand_order_unlock_grants'
UPLOAD_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'uploads')

SOURCES = ['系统建设需求', '应用侧需求', '市场客户需求', '内部改进', '其他']
PRIORITIES = ['紧急', '高', '中', '低']
DEMAND_TYPES = ['新功能', '功能变更', '缺陷修复', '性能优化', '定制化', '文档/工具', '其他']
REVIEW_MODES = [('普通需求', '调度会集中评审'), ('紧急需求', '项目组临时组会')]
REVIEW_MODE_MAP = dict(REVIEW_MODES)
LEVELS = [('L1', 'L1 模块内', '资源组自决议'),
          ('L2', 'L2 团队内', '项目组自决议'),
          ('L3', 'L3 项目组', '组织专项会议')]
LEVEL_MAP = {k: (label, decider) for k, label, decider in LEVELS}

# 测试方案：用例分类/环境/优先级。分类、环境允许自由填写，建议值与部门测试用例库共用。
TEST_CASE_PRIORITIES = ['高', '中', '低']
TEST_CASE_TYPES = ['功能', '接口', '异常', '边界', '性能', '安全', '回归', '兼容性']
TEST_ENVS = ['实验室', '模拟环境', '现网', '客户环境', '其他']

# 状态机：流程图上的节点名，一步都不多；共享契约见 app/demand_status.py
# v16.0.6.0 顺序修订：评审出正式单 → 优先级最终确认 → 方案锁定 → 任务分解（落 WBS）
#                → 研发 → 转测 → 转测结论 → 需求方验收确认 → 入库


# 每一步推进动作：v17 只保留需求工单自己的 4 个节点。
# 开发/构建/冒烟/转测已经移到 WBS 和部门测试，不再出现在需求工单里。
ADVANCE = {
    'start_delivery': ('开始交付', '交付中'),
    'ready_confirm': ('提交需求闭环确认', '待验收确认'),
    'confirm_pass': ('需求闭环确认通过', '验收通过'),
    'publish': ('确认版本已发布', '已发布'),
}
# 状态 → 可执行的下一步
NEXT_ACTION = {
    '方案已定': 'start_delivery',
    '交付中': 'ready_confirm',
    '待验收确认': 'confirm_pass',
    '验收通过': 'publish',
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
        contact_name TEXT DEFAULT '',
        remark TEXT DEFAULT '',
        demand_type TEXT DEFAULT '',
        priority TEXT DEFAULT '中',
        description TEXT DEFAULT '',
        acceptance TEXT DEFAULT '',
        proposer TEXT DEFAULT '',
        raised_at TEXT DEFAULT '',
        expected_date TEXT DEFAULT '',
        review_mode TEXT DEFAULT '',
        confirmer TEXT DEFAULT '',
        review_result TEXT DEFAULT 'pending',
        review_note TEXT DEFAULT '',
        reviewed_by TEXT DEFAULT '',
        reviewed_at TEXT DEFAULT '',
        owner TEXT DEFAULT '',
        scheme_owner TEXT DEFAULT '',
        scheme_participants TEXT DEFAULT '',
        scheme_output_date TEXT DEFAULT '',
        test_plan_owner TEXT DEFAULT '',
        test_plan_participants TEXT DEFAULT '',
        test_plan_output_date TEXT DEFAULT '',
        test_plan_locked_by TEXT DEFAULT '',
        test_plan_locked_at TEXT DEFAULT '',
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
        dev_start_note TEXT DEFAULT '',
        code_review_note TEXT DEFAULT '',
        code_review_at TEXT DEFAULT '',
        build_at TEXT DEFAULT '',
        smoke_note TEXT DEFAULT '',
        smoke_at TEXT DEFAULT '',
        ready_test_note TEXT DEFAULT '',
        ready_test_at TEXT DEFAULT '',
        priority_confirmed_by TEXT DEFAULT '',
        priority_confirmed_at TEXT DEFAULT '',
        priority_note TEXT DEFAULT '',
        accept_result TEXT DEFAULT '',
        accept_note TEXT DEFAULT '',
        accept_by TEXT DEFAULT '',
        accept_at TEXT DEFAULT '',
        release_notice_at TEXT DEFAULT '',
        release_notice_by TEXT DEFAULT '',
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
        review_batch TEXT DEFAULT '',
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
        test_plan_owner TEXT DEFAULT '',
        test_plan_participants TEXT DEFAULT '',
        test_plan_output_date TEXT DEFAULT '',
        test_plan_locked_by TEXT DEFAULT '',
        test_plan_locked_at TEXT DEFAULT '',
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
    (L_STEPS, '''CREATE TABLE IF NOT EXISTS demand_order_steps (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id INTEGER NOT NULL,
        action TEXT DEFAULT '',
        action_label TEXT DEFAULT '',
        from_status TEXT DEFAULT '',
        to_status TEXT DEFAULT '',
        payload_json TEXT DEFAULT '',
        submitter TEXT DEFAULT '',
        submitted_at TEXT DEFAULT '',
        approvers TEXT DEFAULT '',
        approval_mode TEXT DEFAULT 'any',
        instance_id TEXT DEFAULT '',
        approval_status TEXT DEFAULT 'pending',
        decided_by TEXT DEFAULT '',
        decided_at TEXT DEFAULT '',
        decision_note TEXT DEFAULT '',
        created_at TEXT,
        updated_at TEXT)'''),
    (L_TIMELINE, '''CREATE TABLE IF NOT EXISTS demand_order_timeline (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id INTEGER NOT NULL,
        action TEXT DEFAULT '',
        detail TEXT DEFAULT '',
        operator TEXT DEFAULT '',
        created_at TEXT)'''),
    (L_FILES, '''CREATE TABLE IF NOT EXISTS demand_order_attachments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id INTEGER NOT NULL,
        field TEXT DEFAULT '',
        filename TEXT DEFAULT '',
        original_name TEXT DEFAULT '',
        size INTEGER DEFAULT 0,
        uploaded_by TEXT DEFAULT '',
        uploaded_at TEXT)'''),
    (L_UNLOCK_GRANTS, '''CREATE TABLE IF NOT EXISTS demand_order_unlock_grants (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id INTEGER NOT NULL,
        scope TEXT DEFAULT '',
        request_id INTEGER DEFAULT 0,
        granted_by TEXT DEFAULT '',
        granted_at TEXT DEFAULT '',
        expires_at TEXT DEFAULT '',
        used_at TEXT DEFAULT '',
        revoked_at TEXT DEFAULT '',
        reason TEXT DEFAULT '')'''),
]

_T = {}


# ---------------------------------------------------------------- 基础工具
def _now():
    return _bos_now()


def _today():
    return date.today().strftime('%Y-%m-%d')


_SCHEMA_MIGRATED = False


def _ensure_tables():
    # 建表/补列是进程级一次性工作。版本规划页会按版本逐个取快照，旧逻辑
    # 每次快照都跑一遍 PRAGMA/ALTER，8,000 条需求、27 个版本时白白多花 1.6 秒。
    global _SCHEMA_MIGRATED
    if _SCHEMA_MIGRATED:
        return
    for logical, ddl in DDL:
        if logical in _T:
            continue
        _T[logical] = create_plugin_table(PID, logical, ddl)
    _migrate_columns()
    _SCHEMA_MIGRATED = True


# v16.0.6.0 新增列：老库（v16.0.3~16.0.5 建的库）不会自动长列，这里幂等补齐
_NEW_COLUMNS = {
    L_ORDERS: [('contact_name', "TEXT DEFAULT ''"),
               ('remark', "TEXT DEFAULT ''"),
               ('confirmer', "TEXT DEFAULT ''"),
               ('scheme_owner', "TEXT DEFAULT ''"),
               ('scheme_participants', "TEXT DEFAULT ''"),
               ('scheme_output_date', "TEXT DEFAULT ''"),
               ('test_plan_owner', "TEXT DEFAULT ''"),
               ('test_plan_participants', "TEXT DEFAULT ''"),
               ('test_plan_output_date', "TEXT DEFAULT ''"),
               ('test_plan_locked_by', "TEXT DEFAULT ''"),
               ('test_plan_locked_at', "TEXT DEFAULT ''"),
               ('priority_confirmed_by', "TEXT DEFAULT ''"),
               ('priority_confirmed_at', "TEXT DEFAULT ''"),
               ('priority_note', "TEXT DEFAULT ''"),
               ('accept_result', "TEXT DEFAULT ''"),
               ('accept_note', "TEXT DEFAULT ''"),
               ('accept_by', "TEXT DEFAULT ''"),
               ('accept_at', "TEXT DEFAULT ''"),
               ('release_notice_at', "TEXT DEFAULT ''"),
               ('release_notice_by', "TEXT DEFAULT ''"),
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
               ('close_source', "TEXT DEFAULT ''"),
               ('dev_start_note', "TEXT DEFAULT ''"),
               ('ready_test_note', "TEXT DEFAULT ''"),
               ('review_batch', "TEXT DEFAULT ''"),
               # v17.9.46.0 结项：完成/取消两类，强制关闭标记，恢复用的原状态
               ('close_type', "TEXT DEFAULT ''"),
               ('close_force', 'INTEGER DEFAULT 0'),
               ('close_prev_status', "TEXT DEFAULT ''")],
    L_SCHEMES: [('test_scope', "TEXT DEFAULT ''"),
                ('test_plan_note', "TEXT DEFAULT ''"),
                ('test_plan_owner', "TEXT DEFAULT ''"),
                ('test_plan_participants', "TEXT DEFAULT ''"),
                ('test_plan_output_date', "TEXT DEFAULT ''"),
                ('test_plan_locked_by', "TEXT DEFAULT ''"),
                ('test_plan_locked_at', "TEXT DEFAULT ''")],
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
        # 历史数据里的来源错别字统一纠正，避免存量单据与下拉选项对不上。
        con.execute("UPDATE %s SET source=? WHERE source=?" % table, ('应用侧需求', '应用投需求'))
        con.execute("UPDATE %s SET close_source=? WHERE status=? AND review_result='rejected' "
                    "AND COALESCE(close_source,'')=''" % table,
                    (CLOSE_SOURCE_REVIEW, STATUS_CLOSED))
        # v17：存量订单的状态归一化。旧 v16 的开发/构建/转测/入库状态统一收口，
        # 新流程只保留需求定义、方案、交付中、需求闭环确认、已发布。
        for old, new in LEGACY_STATUS_MAP.items():
            con.execute('UPDATE %s SET status=? WHERE status=?' % table, (new, old))
        # 需求库是独立库，建表 DDL 没有索引；工单列表/版本池按状态、产品、版本、
        # 工单号、提出人反复筛选，8,000 条后全表扫描会拖慢首屏。幂等补常用索引。
        for idx, col in (('idx_do_status', 'status'), ('idx_do_product', 'product_code'),
                         ('idx_do_version', 'version_no'), ('idx_do_no', 'no'),
                         ('idx_do_proposer', 'proposer'), ('idx_do_confirmer', 'confirmer'),
                         ('idx_do_created_by', 'created_by'), ('idx_do_owner', 'owner')):
            try:
                con.execute('CREATE INDEX IF NOT EXISTS %s ON %s(%s)' % (idx, table, col))
            except Exception:
                pass
        # v17.9.53.7：方案版本「当前行」标记归一化（老库 is_current 可能是 NULL/0）。
        st = _T.get(L_SCHEMES) or L_SCHEMES
        try:
            con.execute('UPDATE %s SET is_current=1 WHERE id IN ('
                        'SELECT s.id FROM %s s WHERE COALESCE(s.is_current,0)<>1 '
                        'AND s.id=(SELECT MAX(m.id) FROM %s m WHERE m.order_id=s.order_id) '
                        'AND NOT EXISTS (SELECT 1 FROM %s c WHERE c.order_id=s.order_id AND c.is_current=1))'
                        % (st, st, st, st))
            con.execute('UPDATE %s SET is_current=0 WHERE COALESCE(is_current,0)=1 AND id NOT IN ('
                        'SELECT MAX(id) FROM %s WHERE COALESCE(is_current,0)=1 GROUP BY order_id)'
                        % (st, st))
        except Exception:
            pass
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
    # v17.11.2.0：收敛到 app/perms.py，兼容 user_role / role 两种登录态
    return perms.is_admin()


def _is_platform_admin():
    """删除是平台管理员的纠错动作，普通管理员不参与。"""
    return perms.is_platform_admin()


def _users():
    # users 表在主库；本插件是独立库，用 get_db() 会永远查空（v16.0.6.0 修正）
    cache = _request_cache()
    if cache is not None and 'users' in cache:
        return cache['users']
    con = None
    rows = []
    try:
        con = _main_db()
        raw = con.execute("SELECT username, display_name, role FROM users "
                          "WHERE is_active=1 AND COALESCE(deleted,0)=0 ORDER BY username").fetchall()
        rows = [{'username': r['username'] or '', 'display_name': r['display_name'] or '',
                 'role': r['role'] or 'user'} for r in raw]
    except Exception:
        rows = []
    finally:
        try:
            if con is not None:
                con.close()
        except Exception:
            pass
    if cache is not None:
        cache['users'] = rows
        cache['user_names'] = {u['username']: (u['display_name'] or u['username'])
                               for u in rows if u['username']}
    return rows


def _display_name(username):
    username = (username or '').strip()
    if not username:
        return ''
    cache = _request_cache()
    if cache is not None:
        names = cache.get('user_names')
        if names is None:
            _users()
            names = cache.get('user_names') or {}
        return names.get(username, username)
    for u in _users():
        if u['username'] == username:
            return u['display_name'] or u['username']
    return username


def _product_options(active_only=True):
    """产品档案以版本规划插件为准，需求工单不再自由文本造产品。"""
    cache = _request_cache()
    cache_key = 'products_active' if active_only else 'products_all'
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    con = None
    rows = []
    try:
        from plugin_system import get_plugin_db
        con = get_plugin_db('version_plan')
        if con is None:
            return []
        sql = 'SELECT code, name, owner, status FROM version_plan_products'
        if active_only:
            sql += " WHERE COALESCE(status,'启用')='启用'"
        sql += ' ORDER BY code'
        rows = [dict(r) for r in con.execute(sql).fetchall()]
    except Exception:
        return []
    finally:
        try:
            if con is not None:
                con.close()
        except Exception:
            pass
    if cache is not None:
        cache[cache_key] = rows
    return rows



def _version_status_lookup():
    """版本号 -> 版本状态，供规划视角把已发布/归档降级为历史。"""
    con = None
    try:
        con = get_plugin_db('version_plan')
        if con is None:
            return {}
        rows = con.execute('SELECT version_no, product_code, status FROM version_plan_versions').fetchall()
        return {(r['version_no'] or '', r['product_code'] or ''): (r['status'] or '') for r in rows}
    except Exception:
        return {}
    finally:
        try:
            if con is not None:
                con.close()
        except Exception:
            pass

def _plan_meta(row, version_status_map=None, wbs_info=None):
    """把需求工单映射成与版本规划需求池一致的规划归属。"""
    version_status_map = version_status_map or {}
    key = ((row.get('version_no') or '').strip(),
           (row.get('version_product') or row.get('product_code') or '').strip())
    missing = missing_plan_fields(row)
    info = plan_bucket_info(row, None, version_status=version_status_map.get(key, ''), missing=missing)
    reason = info.get('reason') or ('不纳入规划' if info.get('excluded') else '')
    # 计划外需求：没排版本但已经在 WBS 交付。规划池还是规划池，只是原因不能再写“可排期”，
    # 否则计划的人会以为这条还等着排期。
    if wbs_info and (row.get('status') or '').strip() == '方案已定' and not (row.get('version_no') or '').strip():
        reason = 'WBS 交付中（未排版本）' if wbs_info.get('pending') else 'WBS 已完成（未排版本）'
    return {
        'plan_bucket': info.get('bucket') or PLAN_EXCLUDED,
        'plan_reason': reason,
        'plan_history': bool(info.get('history')),
        'plan_excluded': bool(info.get('excluded')),
        'plan_missing': missing,
        'plan_hard_missing': [f for f in missing if f in ('产品', '验收标准')],
        'plan_soft_missing': [f for f in missing if f not in ('产品', '验收标准')],
    }


def _demand_table_view(row, product_names=None, node_key=''):
    """需求工单列表的 11 列口径：把内部状态翻译成业务表能直接看懂的列。

    不改库存字段，只在展示层做映射，保证旧数据、导出 Excel 和列表口径一致。
    """
    product_names = product_names or {}
    code = (row['product_code'] or '').strip()
    product_name = product_names.get(code) or code or '未指定产品'

    review = (row['review_result'] or '').strip()
    status = (row['status'] or '').strip()
    status_label = STATUS_LABELS.get(status, status)

    if review == 'passed':
        adopted, adopt_kind = '是', 'yes'
    elif review == 'rejected':
        adopted, adopt_kind = '否', 'no'
    else:
        adopted, adopt_kind = '待评审', 'pending'

    if status in ('已发布', STATUS_CLOSED):
        closed, closed_kind = '是', 'yes'
    else:
        closed, closed_kind = '否', 'no'

    if review == 'rejected':
        response_main, response_sub, response_kind = '不采纳', '评审未通过', 'no'
    elif status == STATUS_CLOSED:
        # 已关闭不是“没人响应”。按关闭来源给出可读的闭环口径，避免交付完成后列表仍显示“未响应”。
        source_label = CLOSE_SOURCE_LABELS.get((row['close_source'] or '').strip(), '已关闭')
        response_main, response_sub, response_kind = '已闭环', source_label, 'yes'
    elif (row['version_no'] or '').strip():
        vp = (row['version_product'] or code or '').strip()
        response_main, response_sub, response_kind = '已响应', ('%s %s · %s' % (vp, row['version_no'], status_label)).strip(), 'yes'
    elif status in ('交付中', '待验收确认') and node_key == 'wbs_done':
        # 计划外需求本来就没有版本，不能按“版本缺失”报错。
        response_main, response_sub, response_kind = 'WBS 已完成', '未进版本 · 待结项', 'yes'
    elif status in ('交付中', '待验收确认') and node_key == 'developing':
        response_main, response_sub, response_kind = 'WBS 交付中', '未进版本 · 按 WBS 推进', 'wait'
    elif status in ('交付中', '待验收确认'):
        response_main, response_sub, response_kind = '版本缺失', '需补版本后继续', 'no'
    elif status == STATUS_TEST_PLAN:
        response_main, response_sub, response_kind = '待响应', '待锁定测试方案', 'wait'
    elif status == '方案已定' and node_key == 'wbs_done':
        # 计划外需求：WBS 干完了，不该再显示“待版本规划排期”催人排版本。
        response_main, response_sub, response_kind = 'WBS 已完成', '未进版本 · 待结项', 'yes'
    elif status == '方案已定' and node_key == 'developing':
        response_main, response_sub, response_kind = 'WBS 交付中', '未进版本 · 按 WBS 推进', 'wait'
    elif status == '方案已定':
        response_main, response_sub, response_kind = '待响应', '待版本规划排期', 'wait'
    elif status == '待方案':
        response_main, response_sub, response_kind = '待响应', '待写方案与验收标准', 'wait'
    elif status == '待评审':
        response_main, response_sub, response_kind = '待响应', '待评审', 'wait'
    else:
        response_main, response_sub, response_kind = '未响应', status_label, 'no'

    remark = (row['remark'] or '').strip() if 'remark' in row.keys() else ''
    if not remark and status == STATUS_CLOSED:
        remark = (row['close_reason'] or '').strip()
    contact = ''
    if 'contact_name' in row.keys():
        contact = _display_name((row['contact_name'] or '').strip())
    # 老数据没有独立联络人时，只有“提出人”与需求单位不是同一个值才拿来兜底，
    # 避免把“江南燃气”这种单位名重复显示成联络人。
    if not contact:
        proposer = _display_name((row['proposer'] or '').strip())
        if proposer and proposer != (row['customer_name'] or '').strip():
            contact = proposer

    return {
        'product_name': product_name,
        'contact_name': contact or '—',
        'adopted_label': adopted,
        'adopt_kind': adopt_kind,
        'response_main': response_main,
        'response_sub': response_sub,
        'response_kind': response_kind,
        'closed_label': closed,
        'closed_kind': closed_kind,
        'remark_text': remark or '—',
    }


def _product_valid(code):
    """产品档案配置后，登记必须选具体产品；只有档案本身为空时才允许兼容旧环境。"""
    code = (code or '').strip()
    rows = _product_options(active_only=False)
    # 产品档案尚未配置时保持兼容，不把登记入口堵死；只要配置过产品，就必须选具体产品。
    if not rows:
        return True
    if not code:
        return False
    return any((r.get('code') or '') == code and (r.get('status') or '启用') == '启用' for r in rows)


def _same_user(a, b):
    """账号/显示名混用时也能对上（历史数据里负责人可能存的是姓名）。"""
    if not a or not b:
        return False
    a, b = str(a).strip(), str(b).strip()
    if a == b:
        return True
    return _display_name(a) == b or _display_name(b) == a


def _known_username(name):
    """把账号或显示名归一成真实账号；查不到返回空串。"""
    name = (name or '').strip()
    if not name:
        return ''
    for u in _users():
        if _same_user(name, u['username']) or _same_user(name, u['display_name']):
            return u['username']
    return ''


def _can_edit(row):
    """编辑权：创建人、需求确认人、方案负责人、开发负责人、管理员；关闭后只有管理员能改。"""
    if not row:
        return False
    if row['status'] == STATUS_CLOSED:
        return _is_admin()
    if _is_admin():
        return True
    me = _me()
    keys = row.keys() if hasattr(row, 'keys') else ()
    return any(_same_user(me, row[k]) for k in ('created_by', 'confirmer', 'owner', 'scheme_owner', 'dev_owner') if k in keys)


def _can_view(row):
    """详情可见性：v17.8.28.0 起对全部已登录用户开放。

    需求工单是跨部门协作对象：开发、测试、计划、采购都要能看到需求原文才能干活。
    早先按「关系人白名单」限制查看，导致非责任人打开列表处处“无查看权限”，业务无法开展。
    查看开放不等于编辑开放：修改仍由 _can_edit / _can_scheme_edit / _can_test_design_edit 控制。
    """
    return bool(row) and bool(_me())


# ---------------------------------------------------------------- 解锁申请与临时修改窗口
def _unlock_grant(order_id, scope):
    """取当前有效的解锁授权；过期/已用/已撤销一律视为没有。"""
    try:
        row = get_db().execute(
            'SELECT * FROM %s WHERE order_id=? AND scope=? AND COALESCE(used_at,"")="" '
            'AND COALESCE(revoked_at,"")="" AND expires_at>? ORDER BY id DESC LIMIT 1'
            % _t(L_UNLOCK_GRANTS), (order_id, scope, _now())).fetchone()
        return dict(row) if row else None
    except Exception:
        return None


def _grant_hours():
    try:
        from flask import current_app
        return max(1, min(int(current_app.config.get('LOCK_UNLOCK_HOURS', 72)), 24 * 30))
    except Exception:
        return 72


def _grant_until():
    return (datetime.now() + timedelta(hours=_grant_hours())).strftime('%Y-%m-%d %H:%M:%S')


def _grant_rows(order_id, scope):
    return [dict(r) for r in get_db().execute(
        'SELECT * FROM %s WHERE order_id=? AND scope=? ORDER BY id DESC LIMIT 5'
        % _t(L_UNLOCK_GRANTS), (order_id, scope)).fetchall()]


def _insert_grant(order_id, scope, request_id, granted_by, reason, expires_at, db=None):
    db = db or get_db()
    db.execute('INSERT INTO %s (order_id, scope, request_id, granted_by, granted_at, expires_at, reason) '
               'VALUES (?,?,?,?,?,?,?)' % _t(L_UNLOCK_GRANTS),
               (order_id, scope, int(request_id or 0), granted_by, _now(), expires_at, reason or ''))
    db.commit()


def _close_unlock_window(order_id, scope):
    """重新固定后立即收回审批窗口：本地授权置为已用，平台申请单同步置为「已使用」。"""
    grant = _unlock_grant(order_id, scope)
    if grant:
        try:
            lock_service.mark_used(grant.get('request_id'))
        except Exception:
            pass
    _consume_grant(order_id, scope)


def _consume_grant(order_id, scope):
    try:
        db = get_db()
        db.execute('UPDATE %s SET used_at=? WHERE order_id=? AND scope=? '
                   'AND COALESCE(used_at,"")="" AND COALESCE(revoked_at,"")=""'
                   % _t(L_UNLOCK_GRANTS), (_now(), order_id, scope))
        db.commit()
    except Exception:
        pass


def _can_review(row):
    """当前需求确认人可以评审；系统管理员是显式超级权限，可代评审。

    v17.9.23.0：组织内一人多岗是常态，取消“提出人/登记人不能评审自己”的硬限制。
    同一人兼任登记、提出、确认、审批时按正常评审放行，但路由必须写清“本人评审”
    的时间线和操作日志，保留谁在什么时间做了决定的痕迹。
    """
    me = _me()
    if _is_admin():
        return True
    confirmer = (row['confirmer'] or row['owner'] or '').strip()
    if confirmer:
        return _same_user(me, confirmer)
    return _same_user(me, row['owner'])


def _can_transfer(row):
    """待评审工单的转交权：当前确认人或管理员；提出人自审时也可主动转出。"""
    if not row or row['status'] != STATUS_NEW:
        return False
    if _is_admin():
        return True
    current = (row['confirmer'] or row['owner'] or '').strip()
    return bool(current) and _same_user(_me(), current)


def _can_basic_edit(row):
    """需求定义编辑权。

    v17.8.28.0：方案一旦锁定，标题/产品/客户/需求描述/验收标准也随方案一起冻结；
    普通用户只能通过「申请解除方案锁定」拿到限时窗口后再改，管理员保留超级权限。
    """
    if not _can_edit(row):
        return False
    if _is_admin():
        return True
    if row['status'] in (STATUS_NEW, '待方案'):
        return True
    if not _can_scheme_role(row):
        return False
    return bool(_unlock_grant(row['id'], 'scheme'))


def _in_people(me, text):
    """判断当前用户是否在逗号/顿号分隔的参与人清单里。"""
    for name in re.split(r'[，,、;；]', text or ''):
        if name.strip() and _same_user(me, name.strip()):
            return True
    return False


def _can_scheme_role(row):
    """方案责任人的身份权限（不含工单状态判断）。"""
    me = _me()
    if _same_user(me, row['scheme_owner']) or _in_people(me, row['scheme_participants']):
        return True
    # 老数据没有方案责任人时，只有管理员可兜底；普通用户不能因为“没有负责人”
    # 被误判成方案角色，否则待评审阶段会出现“已锁定/不能修改”的错误提示。
    if not (row['scheme_owner'] or '').strip():
        return _is_admin()
    return False


def _can_scheme_edit(row):
    """方案与验收标准默认只归评审指定的负责人/参与人，且只在待方案阶段可写。

    v17.8.28.0：方案锁定后普通用户不能直接改，必须先申请解除锁定；
    管理员审批通过后产生一条限时授权（demand_order_unlock_grants），在窗口内可改，
    改完重新锁定即收回窗口。系统管理员保留超级权限。
    """
    # v17.9.20.0：管理员保留最终代维权限，所有状态可直接改，路由负责写时间线和操作日志。
    if _is_admin():
        return True
    if row['status'] == STATUS_CLOSED:
        return False
    # v17.9.37.1：待方案但没人被指定为方案负责人时，需求负责人就是方案责任人；
    # 提醒与权限必须同时成立，否则会出现“工作台提醒我，点进去却改不了”。
    if _is_scheme_fallback_owner(row):
        return True
    if not _can_scheme_role(row):
        return False
    if row['status'] == '待方案':
        return True
    return bool(_unlock_grant(row['id'], 'scheme'))


def _can_test_design_role(row):
    """测试方案确认人身份权限（不含状态判断）。"""
    me = _me()
    return bool(_same_user(me, row['test_plan_owner']) or _in_people(me, row['test_plan_participants']))


def _can_test_design_edit(row):
    """测试方案默认只在「待测试方案」阶段由确认人/参与人编写。

    v17.8.28.0：锁定后如需修改，先申请解除锁定，管理员审批通过后在限时窗口内可改，
    改完必须重新锁定；管理员保留超级权限。
    """
    # v17.9.20.0：管理员保留最终代维权限，固定/已完成状态也可直接改并留痕。
    if _is_admin():
        return True
    if row['status'] == STATUS_CLOSED:
        return False
    if not _can_test_design_role(row):
        return False
    if row['status'] == STATUS_TEST_PLAN:
        return True
    return bool(_unlock_grant(row['id'], 'test_plan'))


# ---------------------------------------------------------------- 解除固定：申请 / 撤回 / 审批执行器
UNLOCK_SCOPES = {
    'scheme': {'kind': 'demand_scheme_unlock', 'label': '方案固定', 'tab': 'scheme'},
    'test_plan': {'kind': 'demand_test_plan_unlock', 'label': '测试方案固定', 'tab': 'test_design'},
}


def _scheme_is_locked(row):
    if (row['status'] or '') not in (STATUS_NEW, '待方案'):
        return True
    cur = _current_scheme(row['id'])
    return bool(cur and (cur['locked_at'] or '').strip())


def _unlock_view(order_id, scope):
    """详情页展示解除固定状态：有效窗口、待审批申请、最近一次结果。"""
    info = UNLOCK_SCOPES[scope]
    grant = _unlock_grant(order_id, scope)
    pending = lock_service.pending_for_target(info['kind'], str(order_id))
    latest = lock_service.latest_for_target(info['kind'], str(order_id))
    return {'scope': scope, 'grant': grant, 'pending': pending, 'latest': latest,
            'kind': info['kind'], 'label': info['label'], 'tab': info['tab']}


@blueprint.route('/<int:order_id>/unlock-request', methods=['POST'])
def request_unlock(order_id):
    """普通用户提交解除固定申请；管理员审批通过前，锁定事实不变。"""
    _ensure_tables()
    row = _get(order_id)
    if not _can_view(row):
        abort(403)
    scope = _form('scope')
    if scope not in UNLOCK_SCOPES:
        flash('解除范围不合法', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))
    if row['status'] == STATUS_CLOSED:
        flash('工单已关闭，不能再开启修改窗口', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))
    info = UNLOCK_SCOPES[scope]
    if scope == 'scheme':
        if not _is_admin() and not _can_scheme_role(row):
            flash('只有方案负责人/参与人可以申请解除方案固定', 'error')
            return redirect(url_for('demand_order.detail', order_id=order_id, tab='scheme'))
        if not _scheme_is_locked(row):
            flash('方案尚未固定，可以直接修改', 'error')
            return redirect(url_for('demand_order.detail', order_id=order_id, tab='scheme'))
    else:
        if not _is_admin() and not _can_test_design_role(row):
            flash('只有测试方案确认人/参与人可以申请解除测试方案固定', 'error')
            return redirect(url_for('demand_order.detail', order_id=order_id, tab='test_design',
                            _anchor='case-form'))
        if not (row['test_plan_locked_at'] or '').strip():
            flash('测试方案尚未固定，可以直接修改', 'error')
            return redirect(url_for('demand_order.detail', order_id=order_id, tab='test_design',
                            _anchor='case-form'))
    if _unlock_grant(order_id, scope):
        flash('当前已在修改窗口内，可以直接修改；改完请重新固定', 'info')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab=info['tab']))
    reason = _form('reason')
    if len(reason) < 5:
        flash('请写清解除固定的原因（至少 5 个字），方便追溯影响范围', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab=info['tab']))
    if _is_admin():
        # v17.9.18.1：管理员从“随时可改”改为“显式开窗”。仍保留兜底能力，
        # 但必须写原因、留时间线，窗口到期或重新固定后自动收回。
        expires = _grant_until()
        _insert_grant(order_id, scope, 0, _my_name(), reason, expires)
        _tl(order_id, '管理员开启%s修改窗口' % info['label'],
            '原因：%s；窗口至 %s' % (reason, expires))
        log_operation('demand_order', 'unlock_admin_grant',
                      '工单 #%s 管理员开启%s修改窗口至 %s' % (order_id, info['label'], expires),
                      operator=_my_name())
        flash('已开启%s修改窗口至 %s；改完请重新固定，窗口立即收回' % (info['label'], expires), 'warning')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab=info['tab']))
    tab_url = url_for('demand_order.detail', order_id=order_id, tab=info['tab'])
    ok, msg, req_id = lock_service.submit_request(
        info['kind'], 'demand_order', order_id, str(order_id),
        '%s %s · %s' % (row['no'] or '#%s' % order_id, row['title'] or '', info['label']),
        reason, _my_name(), session.get('user_role') or '', {'url': tab_url})
    if not ok:
        flash(msg, 'error')
        return redirect(tab_url)
    _tl(order_id, '提交解除%s申请' % info['label'], '申请单 #%s；原因：%s' % (req_id, reason))
    log_operation('demand_order', 'unlock_request',
                  '工单 #%s 提交解除%s申请 #%s' % (order_id, info['label'], req_id), operator=_my_name())
    flash('解除申请已提交，等待系统管理员审批；通过后可在限时窗口内修改', 'success')
    return redirect(tab_url)


@blueprint.route('/<int:order_id>/unlock-cancel', methods=['POST'])
def cancel_unlock(order_id):
    req_id = request.form.get('request_id', type=int)
    row = _get(order_id)
    if not row or not req_id:
        abort(404)
    scope = _form('scope')
    tab = UNLOCK_SCOPES.get(scope, {}).get('tab', 'scheme')
    ok, msg = lock_service.cancel_request(req_id, _my_name())
    flash(msg, 'success' if ok else 'error')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab=tab))


@lock_service.register_executor('demand_scheme_unlock')
def _exec_demand_scheme_unlock(req, reviewer):
    # 审批入口在平台主库，这里必须显式取需求工单插件库，不能依赖请求上下文路由。
    con = get_plugin_db('demand_order')
    try:
        order_id = int(req.get('target_id') or 0)
        row = con.execute('SELECT * FROM %s WHERE id=?' % L_ORDERS, (order_id,)).fetchone()
        if not row:
            return False, '需求工单不存在或已删除', None
        if row['status'] == STATUS_CLOSED:
            return False, '工单已关闭，不能再解除方案固定', None
        expires = lock_service.grant_until()
        _insert_grant(order_id, 'scheme', req['id'], reviewer, req.get('reason') or '', expires, db=con)
        _tl(order_id, '解除方案固定审批通过',
            '%s 批准，修改窗口至 %s；原因：%s' % (reviewer, expires, req.get('reason') or ''), db=con)
    finally:
        con.close()
    log_operation('demand_order', 'unlock_approved',
                  '工单 #%s 解除方案固定审批通过，窗口至 %s' % (order_id, expires), operator=reviewer)
    return True, '已批准，方案可在 %s 前修改；改完请重新固定' % expires, {'valid_until': expires}


@lock_service.register_executor('demand_test_plan_unlock')
def _exec_demand_test_plan_unlock(req, reviewer):
    con = get_plugin_db('demand_order')
    try:
        order_id = int(req.get('target_id') or 0)
        row = con.execute('SELECT * FROM %s WHERE id=?' % L_ORDERS, (order_id,)).fetchone()
        if not row:
            return False, '需求工单不存在或已删除', None
        if row['status'] == STATUS_CLOSED:
            return False, '工单已关闭，不能再解除测试方案固定', None
        expires = lock_service.grant_until()
        _insert_grant(order_id, 'test_plan', req['id'], reviewer, req.get('reason') or '', expires, db=con)
        _tl(order_id, '解除测试方案固定审批通过',
            '%s 批准，修改窗口至 %s；原因：%s' % (reviewer, expires, req.get('reason') or ''), db=con)
    finally:
        con.close()
    log_operation('demand_order', 'unlock_approved',
                  '工单 #%s 解除测试方案固定审批通过，窗口至 %s' % (order_id, expires), operator=reviewer)
    return True, '已批准，测试方案可在 %s 前修改；改完请重新固定' % expires, {'valid_until': expires}


def _scheme_owner_missing(row):
    """v17.9.37.1：待方案阶段但「方案负责人」没填。

    登记时只选了「负责人」是常见情况，以前这种单子谁都不提醒、谁也不能写方案，
    只能等管理员兜。这里把负责人视为方案责任的兜底人。
    """
    try:
        if (row['scheme_owner'] or '').strip():
            return False
    except (KeyError, IndexError):
        return False
    return (row['status'] or '') == '待方案'


def _is_scheme_fallback_owner(row):
    """当前用户是否是待方案阶段「方案负责人空缺」时的负责人兜底人。"""
    if not _scheme_owner_missing(row):
        return False
    return bool(_same_user(_me(), row['owner']))


def _business_assignee(row):
    """当前用户是否是这条需求在业务上的明确责任人（不含管理员兜底）。"""
    me = _me()
    status = row['status'] or ''
    if status == STATUS_NEW:
        return _same_user(me, (row['confirmer'] or row['owner'] or '').strip())
    if status in ('待方案', STATUS_TEST_PLAN, '方案已定', '交付中'):
        if status == STATUS_TEST_PLAN:
            return bool(_same_user(me, row['test_plan_owner'])
                        or _in_people(me, row['test_plan_participants']))
        if status == '待方案':
            if _scheme_owner_missing(row):
                # 方案负责人空缺：由需求负责人兜底
                return bool(_same_user(me, row['owner']))
            return bool(_same_user(me, row['scheme_owner'])
                        or _in_people(me, row['scheme_participants']))
        # 方案已定 / 交付中：方案角色已交棒，改为负责人 + 研发负责人跟进交付
        return any(_same_user(me, row[k]) for k in ('owner', 'dev_owner') if k in row.keys())
    if status in ('待验收确认', '验收通过'):
        return any(_same_user(me, row[k]) for k in ('proposer', 'confirmer', 'owner') if k in row.keys())
    return False


def _product_owner_aliases(product_code):
    """产品负责人（版本规划产品档案）的账号/显示名集合；跨库只读。"""
    code = (product_code or '').strip()
    if not code:
        return set()
    con = None
    try:
        con = get_plugin_db('version_plan')
        row = con.execute("SELECT owner FROM version_plan_products WHERE code=?",
                          (code,)).fetchone()
        if not row:
            return set()
        raw = (row['owner'] or '').replace('，', ',').replace('、', ',').replace('；', ',')
        return {x.strip() for x in raw.split(',') if x.strip()}
    except Exception:
        return set()
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass


def _can_accept_order(row):
    """产品验收（决定是否接受风险）：产品负责人 / 需求确认人 / 管理员。

    需求提出人不能替产品负责人接受风险；关闭由版本发布评审自动完成。
    """
    if not row or row['status'] != '待验收确认':
        return False
    me = _me()
    if _is_admin():
        return True
    if _same_user(me, row['confirmer']) or _same_user(me, row['owner']):
        return True
    return any(_same_user(me, x) for x in _product_owner_aliases(row['product_code']))



def _todo_action_for(row):
    """列表「待我处理」与工作台待办共用的唯一动作口径。

    管理员默认不把全量业务单塞进自己的待办；只有被明确指定为责任人时才出现。
    管理员仍可在详情页用超级权限代操作，但会留审计记录。

    单次请求内按工单 id 缓存：列表页先用同一批工单算「待我处理」计数，再算当前页
    每行动作；不缓存会把同一行的权限判断重复做两遍。
    """
    cache = _request_cache()
    cache_key = None
    if cache is not None:
        cache_key = ('todo_action', row['id'])
        if cache_key in cache:
            return cache[cache_key]
    status = row['status'] or ''
    admin = _is_admin()
    assigned = _business_assignee(row)
    action = ''
    if status == STATUS_NEW:
        if _can_review(row) and (not admin or assigned):
            action = '评审'
        elif _can_transfer(row) and (not admin or assigned):
            action = '转交需求确认人'
    elif status in ('待方案',):
        action = '写方案与验收标准' if _can_scheme_edit(row) and (not admin or assigned) else ''
    elif status in ('方案已定', '交付中'):
        # v17.9.37.1：方案锁定后不是“与我无关”了，负责人/研发负责人要能跟进交付
        action = '跟进交付进度' if assigned and (not admin or assigned) else ''
    elif status == STATUS_TEST_PLAN:
        action = '编写并锁定测试方案' if _can_test_design_edit(row) and (not admin or assigned) else ''
    elif status == '待验收确认':
        action = '产品验收（决定是否接受风险）' if _can_accept_order(row) and (not admin or assigned) else ''
    if cache is not None:
        cache[cache_key] = action
    return action



def _todo_sql_condition():
    """把「待我处理」口径下推成 SQL 条件，避免每次列表都把全部未关闭需求读一遍。

    与 _todo_action_for 对齐：待评审看确认人/负责人；待方案看方案负责人（空缺时看负责人）
    /参与人；待测试方案看测试方案确认人/参与人；待验收确认看提出人/确认人/负责人；
    方案已定/交付中看负责人/研发负责人。人员参与清单用逗号边界匹配，避免子串误伤。
    """
    aliases = [x for x in {_me(), _my_name(), _display_name(_me())} if x]
    if not aliases:
        return '1=0', []
    marks = ','.join('?' * len(aliases))
    args = []

    def person_in(*cols):
        parts = ['%s IN (%s)' % (col, marks) for col in cols]
        args.extend(list(aliases) * len(cols))
        return '(' + ' OR '.join(parts) + ')'

    def person_expr(expr):
        args.extend(list(aliases))
        return '(%s IN (%s))' % (expr, marks)

    def participants_in(col):
        expr = ("','||replace(replace(replace(COALESCE(%s,''),'，',','),'、',','),'；',',')||','" % col)
        parts = []
        for name in aliases:
            parts.append("instr(%s, ?) > 0" % expr)
            args.append(',' + name + ',')
        return '(' + ' OR '.join(parts) + ')'

    # 待评审的“业务责任人”与原逻辑一致：确认人有值就只认确认人，只有确认人为空
    # 才回退到负责人；不能简单 OR（负责人/确认人同时有值时会把负责人误算进来）。
    review_assignee = "CASE WHEN trim(COALESCE(confirmer,''))='' THEN owner ELSE confirmer END"
    # v17.9.37.1：待方案但没指定方案负责人时，由需求负责人兜底（与 _can_scheme_edit 一致）。
    scheme_assignee = "CASE WHEN trim(COALESCE(scheme_owner,''))='' THEN owner ELSE scheme_owner END"
    # v17.9.23.0：一人多岗，确认人是本人（哪怕同时也是提出人/登记人）也进待办。
    # v17.9.37.1：方案已定/交付中 追加“负责人 + 研发负责人跟进交付”。
    conds = [
        "(status='待评审' AND %s)" % person_expr(review_assignee),
        "(status='待方案' AND (%s OR %s))" % (
            person_expr(scheme_assignee), participants_in('scheme_participants')),
        "(status='待测试方案' AND (%s OR %s))" % (
            person_in('test_plan_owner'), participants_in('test_plan_participants')),
        "(status='待验收确认' AND %s)" % person_in('confirmer', 'owner'),
        "(status IN ('方案已定','交付中') AND %s)" % person_in('owner', 'dev_owner'),
    ]
    return '(' + ' OR '.join(conds) + ')', args


def _tl(order_id, action, detail='', operator=None, db=None):
    db = db or get_db()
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


def _next_no(product_code=''):
    """工单号：产品已定时用「产品-REQ-NNN」，否则退回 DO-YYYYMMDD-NNN。

    v17.8.22：原来一律发 DO-日期-序号，而历史/演示数据是 NB2-REQ-105 这种
    按产品编号，同一个系统里两套编号并存，沟通时对不上号。现在优先跟历史一致。
    """
    pc = (product_code or '').strip().upper()
    if pc:
        prefix = '%s-REQ-' % pc
        rows = get_db().execute("SELECT no FROM %s WHERE no LIKE ?" % _t(L_ORDERS),
                                (prefix + '%',)).fetchall()
        mx = 0
        for r in rows:
            tail = (r['no'] or '')[len(prefix):]
            if tail.isdigit():
                mx = max(mx, int(tail))
        return '%s%03d' % (prefix, mx + 1)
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


def _plugin_conn():
    """审批回调没有请求上下文，get_db() 会落到主库；这里直接打开插件库。"""
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                        'data', PID + '.db')
    con = sqlite3.connect(path, timeout=30.0)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA busy_timeout = 30000')
    return con


def _get(order_id, db=None):
    row = (db or get_db()).execute('SELECT * FROM %s WHERE id=?' % _t(L_ORDERS), (order_id,)).fetchone()
    if not row:
        abort(404)
    return row


def _current_scheme(order_id):
    """当前方案版本：优先 is_current=1；升级数据里 is_current 为 NULL/0 时兜底取最新一行。

    v17.9.53.6：原来只认 is_current=1，老数据没有这个标记就整单读不到方案版本，
    方案正文、测试方案正文、确认人全部显示为空，用户会以为内容被清掉了。
    """
    db = get_db()
    row = db.execute('SELECT * FROM %s WHERE order_id=? AND is_current=1 ORDER BY id DESC LIMIT 1'
                     % _t(L_SCHEMES), (order_id,)).fetchone()
    if row is not None:
        return row
    return db.execute('SELECT * FROM %s WHERE order_id=? ORDER BY id DESC LIMIT 1'
                      % _t(L_SCHEMES), (order_id,)).fetchone()


def _update_current_scheme(order_id, assigns, params=()):
    """更新「当前方案版本」那一行；老数据缺 is_current 标记时兜底命中最新行并补标记。

    v17.9.53.6：原来一律 UPDATE ... WHERE is_current=1，命中 0 行时调用方照样提示「已保存」，
    用户以为存上了、库里其实是空的（正文、确认人、锁定时间都会这样丢）。返回受影响行数。
    """
    db = get_db()
    n = db.execute('UPDATE %s SET %s WHERE order_id=? AND is_current=1' % (_t(L_SCHEMES), assigns),
                   tuple(params) + (order_id,)).rowcount
    if n:
        return n
    row = db.execute('SELECT id FROM %s WHERE order_id=? ORDER BY id DESC LIMIT 1' % _t(L_SCHEMES),
                     (order_id,)).fetchone()
    if not row:
        return 0
    db.execute('UPDATE %s SET is_current=0 WHERE order_id=? AND id<>?' % _t(L_SCHEMES),
               (order_id, int(row['id'])))
    return db.execute('UPDATE %s SET %s, is_current=1 WHERE id=?' % (_t(L_SCHEMES), assigns),
                      tuple(params) + (int(row['id']),)).rowcount


def _normalize_scheme_current(db=None, order_id=None):
    """归一化「当前方案版本」标记：每个工单恰好一行 is_current=1（取最新行）。

    v17.9.53.7：老库升级后 is_current 可能是 NULL 或 0，凡按 is_current=1 定位的写操作
    都会命中 0 行、读侧取不到当前版本，界面表现就是"保存成功但内容没变/被清空"。
    启动迁移会全库跑一次，保存/落锁/转派后再对单工单跑一次兜底。
    """
    db = db or get_db()
    table = _t(L_SCHEMES)
    try:
        if order_id is None:
            db.execute('UPDATE %s SET is_current=1 WHERE id IN ('
                       'SELECT s.id FROM %s s WHERE COALESCE(s.is_current,0)<>1 '
                       'AND s.id=(SELECT MAX(m.id) FROM %s m WHERE m.order_id=s.order_id) '
                       'AND NOT EXISTS (SELECT 1 FROM %s c WHERE c.order_id=s.order_id AND c.is_current=1))'
                       % (table, table, table, table))
            db.execute('UPDATE %s SET is_current=0 WHERE COALESCE(is_current,0)=1 AND id NOT IN ('
                       'SELECT MAX(id) FROM %s WHERE COALESCE(is_current,0)=1 GROUP BY order_id)'
                       % (table, table))
            return
        db.execute('UPDATE %s SET is_current=1 WHERE id=(SELECT MAX(id) FROM %s WHERE order_id=?) '
                   'AND NOT EXISTS (SELECT 1 FROM %s WHERE order_id=? AND is_current=1)'
                   % (table, table, table), (order_id, order_id))
        db.execute('UPDATE %s SET is_current=0 WHERE order_id=? AND COALESCE(is_current,0)=1 '
                   'AND id<>(SELECT MAX(id) FROM %s WHERE order_id=? AND COALESCE(is_current,0)=1)'
                   % (table, table), (order_id, order_id))
    except Exception:
        pass


SCHEME_FILE_FIELDS = {'dev_plan': '实现方案', 'self_test_points': '开发自测点', 'qa_test_points': '测试要点'}
TEST_PLAN_FIELD = 'test_plan'
TEST_PLAN_LABEL = '测试方案'


def _safe_original_name(name):
    """附件原始名只保留文件名本体，去掉路径、换行和引号，避免下载头被污染。"""
    name = os.path.basename(str(name or '').replace('\\', '/')).strip()
    name = re.sub(r'[\r\n"]', '', name)
    if name in ('.', '..'):
        name = ''
    return name[:200] or '附件'


# v17.10.1.0：方案页/测试方案页的保存与附件增删改成局部提交，
# 校验失败只在页面上提示，不再整页重载（重载会把没保存的正文冲掉）。
def _wants_ajax():
    return request.headers.get('X-BOS-AJAX') == '1' or request.args.get('_ajax') == '1'


SCHEME_FILE_HINTS = {
    'dev_plan': '可上传：方案文档、流程图、接口说明；只填上方文本也可以。',
    'self_test_points': '可上传：自测清单、自测截图、运行日志；只填上方文本也可以。',
    'qa_test_points': '可上传：测试用例、验收脚本、测试数据说明；详细用例请在「测试方案」页录入，部门测试会直接引用。',
}


def _attach_deny(order_id, msg, tab='scheme'):
    if _wants_ajax():
        return jsonify(ok=False, msg=msg, level='error')
    flash(msg, 'error')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab=tab))


def _tp_attach_html(order_id, editable=True):
    return render_template('_tp_attach_block.html', files=_test_plan_files(order_id),
                           order_id=order_id, editable=editable)


def _scheme_attach_html(order_id, field):
    if field == TEST_PLAN_FIELD:
        return _tp_attach_html(order_id)
    files = _scheme_files(order_id)
    return render_template('_scheme_attach_block.html', field=field,
                           label=SCHEME_FILE_FIELDS.get(field, field),
                           files=files.get(field, []), order_id=order_id,
                           editable=True, hint=SCHEME_FILE_HINTS.get(field, ''))


def _tp_files_html(order_id):
    return render_template('_tp_files_block.html', files=_test_plan_files(order_id),
                           row={'id': order_id})


def _scheme_files(order_id):
    rows = get_db().execute('SELECT * FROM %s WHERE order_id=? ORDER BY id DESC' % _t(L_FILES),
                            (order_id,)).fetchall()
    out = {k: [] for k in SCHEME_FILE_FIELDS}
    for r in rows:
        out.setdefault(r['field'], []).append(r)
    return out


def _test_plan_files(order_id):
    """测试方案阶段单独上传的附件；与方案附件共用表，但只认 test_plan 字段。"""
    return get_db().execute('SELECT * FROM %s WHERE order_id=? AND field=? ORDER BY id DESC' % _t(L_FILES),
                            (order_id, TEST_PLAN_FIELD)).fetchall()


def _current_test_plan_note(row, scheme=None):
    """测试方案正文：优先读当前方案版本，老数据回退工单快照字段。"""
    scheme = scheme if scheme is not None else _current_scheme(row['id'])
    value = (scheme['test_plan_note'] if scheme else '') or ''
    if not value and 'test_plan_note' in row.keys():
        value = row['test_plan_note'] or ''
    return value.strip()


def _fkeep(name, old_value, default=''):
    """表单里有这个字段就用新值，没有这个字段就沿用库里的旧值。

    v17.9.53.7：方案是整个表单一次性覆盖写库的，页面少挂一个字段（模板改动、
    字段挪到别的页、接口式提交）就会把那一列静默清空。凡是"整表单覆盖"的保存
    都走这里，没提交的列保持原值，不再出现"点保存把别处内容清掉"。
    """
    if name in request.form:
        return _form(name, default)
    return ((old_value or '') or default)


def _timeline(order_id):
    return get_db().execute('SELECT * FROM %s WHERE order_id=? ORDER BY id DESC' % _t(L_TIMELINE),
                            (order_id,)).fetchall()


def _form(name, default=''):
    value = request.form.get(name)
    if value is None:
        value = default
    return (value or '').strip()


def _int(name, default=0):
    try:
        return int(request.form.get(name) or default)
    except Exception:
        return default


# ---------------------------------------------------------------- WBS 联动（v16.0.6.0）
# WBS 是平台内置插件，表在主库；本插件是独立库，所以这里必须单开主库连接。
def _main_db():
    """主库连接（WBS 表在主库）。v17.9.49.0：改成复用请求级连接。

    需求详情一页会查用户姓名、产品下拉、版本状态、WBS 佐证、测试信息，
    旧实现每个辅助函数都新开一次主库连接（一页 14~28 次开库），
    在 Windows 上每次 open 都要过一遍文件系统与杀软，累加起来就是秒级卡顿。
    返回的代理对象 close() 是空操作，连接由请求结束时统一释放。
    """
    import sqlite3
    from flask import current_app, has_app_context
    try:
        import plugin_system
        if has_app_context():
            return plugin_system._RequestScopedConnection(plugin_system._main_db())
    except Exception:
        pass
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
    """把分解结果写成「一个数值阶段 + 多条子任务」的 WBS。

    v17.1.4：不再用 DO-xxx-T01 当 WBS 编号，改为项目内顺序数值（如 8 / 8.1），
    并把需求单号写进 demand_no，WBS 页面可反向打开需求工单。
    """
    # 负责人允许填账号或姓名，统一转成账号（WBS 按 username 认人）
    owner_map = {}
    for u in _users():
        if u['display_name']:
            owner_map[u['display_name']] = u['username']
    base = (row['no'] or ('D%d' % row['id']))
    con = _main_db()
    try:
        proj = con.execute('SELECT id, name, approval_status, version_no, version_product '
                           'FROM wbs_projects WHERE id=?', (pid,)).fetchone()
        if not proj:
            raise RuntimeError('WBS 项目 #%s 不存在' % pid)
        if (proj['approval_status'] or '已通过') != '已通过':
            raise RuntimeError('WBS 项目「%s」还没通过审核，先让管理员批项目' % proj['name'])
        # v17.8.7：计划不再设默认版本；需求分解出的任务一律“跟随来源需求”，
        # 由需求工单上的版本决定它们出现在哪个版本交付里。
        task_version_no, task_version_product, task_version_mode = '', '', 'demand'
        codes = [t['wbs_code'] for t in con.execute(
            'SELECT wbs_code FROM wbs_tasks WHERE project_id=?', (pid,)).fetchall()]
        existing = set(codes)
        used_bases = set()
        for code in codes:
            m = re.match(r'^(\d+)(?:\.|$)', (code or '').strip())
            if m:
                used_bases.add(int(m.group(1)))
        parent_no = 1
        while parent_no in used_bases:
            parent_no += 1
        parent_code = str(parent_no)
        if parent_code in existing:
            raise RuntimeError('WBS 阶段编号 %s 已存在，请先整理项目编号' % parent_code)

        # 先校验全部子任务，再落库，避免半截写入
        prepared = []
        for i, t in enumerate(tasks, 1):
            code = '%d.%d' % (parent_no, i)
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
            prepared.append((code, t['name'], '来源需求工单 %s' % base,
                             owner or '', t['plan_start'], t['plan_end'], t['deliverable']))

        starts = [t['plan_start'] for t in tasks if t['plan_start']]
        ends = [t['plan_end'] for t in tasks if t['plan_end']]
        parent_name = ('需求交付 · %s' % (row['title'] or base))[:120]
        cur = con.execute('''INSERT INTO wbs_tasks
            (project_id, wbs_code, parent_id, name, work_content, owner, plan_start, plan_end,
             deliverable, priority, status, progress, approval_status, demand_no, task_type,
             version_no, version_product, version_mode)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (proj['id'], parent_code, 0, parent_name,
             '来源需求工单 %s；共 %d 条交付任务' % (base, len(prepared)),
             '', min(starts) if starts else '', max(ends) if ends else '',
             '', 'P2中', '未开始', 0, '已通过', base, '需求交付',
             task_version_no, task_version_product, task_version_mode))
        parent_id = cur.lastrowid
        con.executemany('''INSERT INTO wbs_tasks
            (project_id, wbs_code, parent_id, name, work_content, owner, plan_start, plan_end,
             deliverable, priority, status, progress, approval_status, demand_no, task_type,
             version_no, version_product, version_mode)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            [(proj['id'], code, parent_id, name, work, owner, start, end,
              deliverable, 'P2中', '未开始', 0, '待审批', base, '需求交付',
              task_version_no, task_version_product, task_version_mode)
             for (code, name, work, owner, start, end, deliverable) in prepared])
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



# ---------------------------------------------------------------- 逐步审批与流程档案（v16.4.0.0）
STEP_DEF_ANY = 'demand_order_step_any'
STEP_DEF_ALL = 'demand_order_step_all'
STEP_STATUS_LABELS = {
    'pending': '审批中', 'approved': '已通过', 'rejected': '已驳回',
    'returned': '已退回', 'error': '执行失败', 'legacy': '已办结',
}
STEP_PAYLOAD_LABELS = {
    'review_note': '评审结论', 'review_mode': '评审方式', 'owner': '方案负责人', 'confirmer': '需求确认人',
    'scheme_owner': '方案负责人', 'scheme_participants': '参与人', 'scheme_output_date': '方案输出时间', 'level': '方案等级',
    'priority': '优先级', 'expected_date': '预计需求时间', 'complete_date': '承诺完成',
    'priority_note': '确认说明', 'dev_plan': '开发方案', 'change_scope': '变更范围',
    'self_test_points': '自测点', 'qa_test_points': '质量测试点', 'test_scope': '测试范围',
    'wbs_project_id': 'WBS 项目', 'wbs_tasks': 'WBS 任务明细', 'dev_start_note': '开发启动说明',
    'self_test_note': '自测结论', 'code_review_note': '上库审查记录', 'build_no': '构建号',
    'smoke_note': '冒烟结论', 'ready_test_note': '转测说明', 'accept_note': '验收结论',
    'result': '验收结果', 'stock_location': '库位', 'stock_receiver': '接收人',
    'package_path': '包路径', 'out_receiver': '领用人', 'out_destination': '出库去向',
    'out_note': '出库说明',
}
STEP_ACTION_LABELS = {
    'review': '评审分流', 'confirm_priority': '优先级确认', 'scheme_lock': '方案锁定',
    'accept': '需求完成确认', 'stock_in': '入库', 'stock_out': '出库',
    'decompose': '任务分解', 'start_dev': '开始开发', 'self_test': '开发完成，进入自测',
    'code_review': '提交代码上库审查', 'build': '审查通过，开始构建',
    'smoke': '冒烟通过', 'ready_test': '发起转测',
}


def _step_definitions(con):
    """确保两步通用流程存在：或签、会签各一条，审批人由本次提交动态带入。"""
    import workflow_engine as wf
    defs = [
        (STEP_DEF_ANY, '需求工单步骤审批（或签）', 'any',
         '审批人由每一步提交时选择，任一人通过即可推进'),
        (STEP_DEF_ALL, '需求工单步骤审批（会签）', 'countersign',
         '审批人由每一步提交时选择，全部通过才推进'),
    ]
    for key, name, mode, desc in defs:
        if con.execute('SELECT 1 FROM wf_definitions WHERE def_key=?', (key,)).fetchone():
            continue
        nodes = [
            {'id': 'start', 'type': 'start', 'name': '开始', 'next': 'approve'},
            {'id': 'approve', 'type': 'approval', 'name': '步骤审批',
             'assignee': {'type': 'record_field', 'field': 'approvers'},
             'mode': mode,
             'next': {'approve': 'do_approve', 'reject': 'do_reject', 'return': 'do_return'}},
            {'id': 'do_approve', 'type': 'action', 'name': '审批通过，推进工单',
             'plugin': PID, 'action': 'demand_order.step.approve', 'next': 'end_approve'},
            {'id': 'do_reject', 'type': 'action', 'name': '审批驳回，保留当前状态',
             'plugin': PID, 'action': 'demand_order.step.reject', 'next': 'end_reject'},
            {'id': 'do_return', 'type': 'action', 'name': '审批退回，保留当前状态',
             'plugin': PID, 'action': 'demand_order.step.return', 'next': 'end_return'},
            {'id': 'end_approve', 'type': 'end', 'name': '已通过'},
            {'id': 'end_reject', 'type': 'end', 'name': '已驳回'},
            {'id': 'end_return', 'type': 'end', 'name': '已退回'},
        ]
        wf.save_definition(con, key, name, {'key': key, 'name': name, 'nodes': nodes},
                           actor='系统', category='业务审批', description=desc)


def _step_records(order_id):
    rows = get_db().execute('SELECT * FROM %s WHERE order_id=? ORDER BY id ASC' % _t(L_STEPS),
                            (order_id,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d['payload'] = json.loads(r['payload_json'] or '{}')
        except Exception:
            d['payload'] = {}
        d['approver_names'] = [(_display_name(x.strip()) if x.strip() else '')
                               for x in (r['approvers'] or '').split(',') if x.strip()]
        d['status_label'] = STEP_STATUS_LABELS.get(r['approval_status'], r['approval_status'])
        d['mode_label'] = ('会签（全部通过）' if r['approval_mode'] == 'all' else '或签（任一人通过）') if r['approval_mode'] in ('any', 'all') else '经办留档'
        d['approval_log'] = []
        if r['instance_id']:
            try:
                con = _main_db()
                for t in con.execute("SELECT assignee_name, decision, comment, completed_at FROM wf_tasks "
                                     "WHERE instance_id=? AND status IN ('approved','rejected','returned') "
                                     "ORDER BY completed_at, id", (r['instance_id'],)).fetchall():
                    d['approval_log'].append({
                        'assignee': t['assignee_name'] or '—',
                        'decision': {'approve': '通过', 'approved': '通过', 'reject': '驳回', 'rejected': '驳回', 'return': '退回', 'returned': '退回', 'pending': '待处理'}.get(t['decision'], t['decision'] or '—'),
                        'comment': t['comment'] or '',
                        'at': t['completed_at'] or '',
                    })
                con.close()
            except Exception:
                pass
        out.append(d)
    return out


def _pending_step(order_id):
    r = get_db().execute("SELECT * FROM %s WHERE order_id=? AND approval_status IN ('pending','error') "
                         'ORDER BY id DESC LIMIT 1' % _t(L_STEPS), (order_id,)).fetchone()
    if not r:
        return None
    d = dict(r)
    d['approver_names'] = [(_display_name(x.strip()) if x.strip() else '')
                           for x in (r['approvers'] or '').split(',') if x.strip()]
    d['status_label'] = STEP_STATUS_LABELS.get(r['approval_status'], r['approval_status'])
    d['mode_label'] = ('会签（全部通过）' if r['approval_mode'] == 'all' else '或签（任一人通过）') if r['approval_mode'] in ('any', 'all') else '经办留档'
    return d


def _suggest_approver(row):
    """默认审批人：优先牵头人，其次开发负责人，再取第一个非提交人。"""
    me = _me()
    for key in ('owner', 'dev_owner'):
        raw = (row[key] or '').strip()
        if not raw:
            continue
        for u in _users():
            if _same_user(u['username'], raw) or _same_user(u['display_name'], raw):
                if not _same_user(u['username'], me):
                    return u['username']
    for u in _users():
        if not _same_user(u['username'], me):
            return u['username']
    return ''


def _normalize_approvers(values):
    valid = {u['username'] for u in _users()}
    out = []
    for v in values or []:
        v = str(v or '').strip()
        if v in valid and v not in out:
            out.append(v)
    return out


def _step_payload(action):
    if action == 'decompose':
        return {'wbs_project_id': _int('wbs_project_id'), 'wbs_tasks': _form('wbs_tasks')}
    if action == 'start_dev':
        return {'dev_start_note': _form('dev_start_note')}
    if action == 'self_test':
        return {'self_test_note': _form('self_test_note')}
    if action == 'code_review':
        return {'code_review_note': _form('code_review_note')}
    if action == 'build':
        return {'build_no': _form('build_no')}
    if action == 'smoke':
        return {'smoke_note': _form('smoke_note')}
    if action == 'ready_test':
        return {'ready_test_note': _form('ready_test_note')}
    return {}


def _validate_step_payload(action, row, payload):
    if action == 'decompose':
        if not payload.get('wbs_project_id'):
            return '任务分解必须选择 WBS 项目'
        if not _parse_wbs_tasks(payload.get('wbs_tasks')):
            return '至少填一条 WBS 任务（名称|负责人|计划开始|计划结束|交付物）'
    required_note = {'self_test': 'self_test_note', 'code_review': 'code_review_note', 'smoke': 'smoke_note'}.get(action)
    if required_note and not (payload.get(required_note) or '').strip():
        return '本步骤结论必须填写'
    if action == 'build' and not (payload.get('build_no') or '').strip():
        return '构建号必须填写'
    if action == 'ready_test':
        if not (row['version_no'] or '').strip() or not (row['version_product'] or '').strip():
            return '这张工单还没有正式排期，请先到版本规划纳入版本，再发起转测'
    return ''


def _start_step_approval(row, action, payload, approvers, approval_mode):
    """提交一步审批：状态不变，先建流程；审批通过后由 workflow_action 自动推进。"""
    pending = _pending_step(row['id'])
    if pending:
        return False, '这张工单还有「%s」在审批中或执行失败，请先处理完再提交下一步' % (
            STEP_ACTION_LABELS.get(pending['action'], pending['action']))
    db = get_db()
    now = _now()
    action_label = ADVANCE.get(action, ('', ''))[0]
    target = ADVANCE.get(action, ('', ''))[1]
    cur = db.execute(
        'INSERT INTO %s (order_id, action, action_label, from_status, to_status, payload_json, '
        'submitter, submitted_at, approvers, approval_mode, approval_status, created_at, updated_at) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)' % _t(L_STEPS),
        (row['id'], action, action_label, row['status'], target,
         json.dumps(payload, ensure_ascii=False), _my_name(), now,
         ','.join(approvers), approval_mode, 'pending', now, now))
    db.commit()
    step_id = cur.lastrowid
    con = None
    try:
        import workflow_engine as wf
        con = _main_db()
        wf.init_tables(con)
        _step_definitions(con)
        def_key = STEP_DEF_ALL if approval_mode == 'all' else STEP_DEF_ANY
        inst = wf.start_instance(
            con, def_key, plugin_id=PID, record_type='demand_order_step', record_id=str(step_id),
            business_key=str(row['no'] or ('D%d' % row['id'])),
            title='%s · %s' % (row['no'] or ('D%d' % row['id']), action_label),
            context={'step_id': step_id, 'order_id': row['id'], 'action': action,
                     'from_status': row['status'], 'to_status': target,
                     'approvers': ','.join(approvers), 'no': row['no'], 'title': row['title']},
            initiator_id=session.get('user_id'), initiator_name=_my_name(),
            event_key='demand_order.step')
        db.execute('UPDATE %s SET instance_id=?, updated_at=? WHERE id=?' % _t(L_STEPS),
                   (inst['id'], now, step_id))
        db.commit()
    except Exception as e:
        db.execute('UPDATE %s SET approval_status=?, decision_note=?, updated_at=? WHERE id=?' % _t(L_STEPS),
                   ('error', '发起审批失败：%s' % e, now, step_id))
        db.commit()
        return False, '发起审批失败：%s' % e
    finally:
        try:
            if con is not None:
                con.close()
        except Exception:
            pass
    _tl(row['id'], '提交审批', '%s；审批人：%s；方式：%s' % (
        action_label, '、'.join(_display_name(x) for x in approvers),
        '会签（全部通过）' if approval_mode == 'all' else '或签（任一人通过）'))
    log_operation('demand_order', 'step_submit',
                  '工单 %s 提交「%s」审批' % (row['no'] or row['id'], action_label), operator=_my_name())
    return True, '已提交「%s」审批，等待 %s 处理；审批通过后系统自动推进到「%s」' % (
        action_label, '、'.join(_display_name(x) for x in approvers), target)


def _step_mark(step_id, status, actor='', note='', db=None):
    db = db or get_db()
    db.execute('UPDATE %s SET approval_status=?, decided_by=?, decided_at=?, decision_note=?, updated_at=? WHERE id=?'
               % _t(L_STEPS), (status, actor or '', _now(), (note or '')[:2000], _now(), step_id))
    db.commit()


def _apply_advance_from_step(step, actor='', db=None):
    """审批通过后执行真正的业务推进。只在这里写订单状态，避免审批中的单提前变状态。"""
    payload = step.get('payload') or {}
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except Exception:
            payload = {}
    row = _get(int(step['order_id']), db=db)
    action = step['action']
    if row['status'] != step['from_status']:
        if row['status'] == step['to_status']:
            return {'ok': True, 'message': '状态已推进，跳过重复执行'}
        raise RuntimeError('工单当前状态「%s」与提交时「%s」不一致，不能执行' % (row['status'], step['from_status']))
    target = ADVANCE[action][1]
    db = db or get_db()
    sets = {'status': target, 'updated_at': _now()}
    extra = ''
    if action == 'decompose':
        pid = int(payload.get('wbs_project_id') or 0)
        tasks = _parse_wbs_tasks(payload.get('wbs_tasks') or '')
        if not pid or not tasks:
            raise RuntimeError('任务分解缺少 WBS 项目或任务明细')
        created, pname = _create_wbs_tasks(row, pid, tasks)
        sets.update({'wbs_project_id': pid, 'wbs_project_name': pname, 'wbs_task_count': created})
        extra = 'WBS 项目「%s」（#%s）生成 %d 条任务（待 WBS 确认）' % (pname, pid, created)
    elif action == 'start_dev':
        sets['dev_start_note'] = payload.get('dev_start_note') or ''
        extra = payload.get('dev_start_note') or ''
    elif action == 'self_test':
        sets['self_test_note'] = payload.get('self_test_note') or ''
        sets['self_test_at'] = _now()
        extra = payload.get('self_test_note') or ''
    elif action == 'code_review':
        sets['code_review_note'] = payload.get('code_review_note') or ''
        sets['code_review_at'] = _now()
        extra = payload.get('code_review_note') or ''
    elif action == 'build':
        sets['build_no'] = payload.get('build_no') or ''
        sets['build_at'] = _now()
        extra = '构建号 %s' % (payload.get('build_no') or '')
    elif action == 'smoke':
        sets['smoke_note'] = payload.get('smoke_note') or ''
        sets['smoke_at'] = _now()
        extra = payload.get('smoke_note') or ''
    elif action == 'ready_test':
        sets['ready_test_note'] = payload.get('ready_test_note') or ''
        sets['ready_test_at'] = _now()
        extra = '版本 %s / %s' % (row['version_no'] or '', row['version_product'] or '')
    db.execute('UPDATE %s SET %s WHERE id=?' % (_t(L_ORDERS), ', '.join('%s=?' % k for k in sets)),
               tuple(sets.values()) + (row['id'],))
    db.commit()
    detail = ADVANCE[action][0]
    if extra:
        detail += '；' + extra
    _tl(row['id'], target, detail + ('；审批通过：%s' % (actor or '审批人')), db=db)
    log_operation('demand_order', 'step_approved', '工单 %s → %s（审批通过）' % (
        row['no'] or row['id'], target), operator=actor or _my_name())
    if action == 'decompose':
        _wf('demand_order.task.decomposed', business_key=row['no'] or 'D%d' % row['id'], title=row['title'],
            record_id=row['id'], context={'no': row['no'], 'wbs_project_id': sets.get('wbs_project_id'),
                                          'task_count': sets.get('wbs_task_count')})
    if action == 'ready_test':
        _wf('demand_order.dev.ready_test', business_key=row['no'] or 'D%d' % row['id'], title=row['title'],
            record_id=row['id'], context={'no': row['no'], 'version_no': row['version_no'],
                                          'version_product': row['version_product'],
                                          'build_no': row['build_no'], 'dev_owner': row['dev_owner'],
                                          'priority': row['priority']})
    return {'ok': True, 'message': '已推进到「%s」' % target}


def _step_result(ctx, decision='approve'):
    """流程引擎回调：审批通过推进；驳回/退回只记录，不改订单状态。"""
    context = ctx.get('context') or {}
    step_id = int(context.get('step_id') or 0)
    if not step_id:
        raise RuntimeError('审批上下文缺少 step_id')
    pdb = _plugin_conn()
    try:
        step = pdb.execute('SELECT * FROM %s WHERE id=?' % _t(L_STEPS), (step_id,)).fetchone()
        if not step:
            raise RuntimeError('步骤记录不存在：%s' % step_id)
        step = dict(step)
        try:
            step['payload'] = json.loads(step['payload_json'] or '{}')
        except Exception:
            step['payload'] = {}
        actor = ctx.get('actor_name') or ''
        note = ''
        task = ctx.get('task')
        if task is not None and getattr(task, 'data', None):
            note = (task.data.get('comment') or '') if hasattr(task.data, 'get') else ''
        if not note:
            try:
                con = _main_db()
                tr = con.execute('SELECT comment FROM wf_tasks WHERE instance_id=? '
                                 "AND status IN ('approved','rejected','returned') AND comment<>'' ORDER BY completed_at DESC, id DESC LIMIT 1",
                                 ((ctx.get('instance') or {}).get('id') or '',)).fetchone()
                note = (tr['comment'] or '') if tr else ''
                con.close()
            except Exception:
                pass
        decision = decision or ctx.get('decision') or 'approve'
        if decision == 'approve':
            try:
                result = _apply_advance_from_step(step, actor, db=pdb)
            except Exception as e:
                _step_mark(step_id, 'error', actor, '执行失败：%s' % e, db=pdb)
                raise
            _step_mark(step_id, 'approved', actor, note, db=pdb)
            return result
        status = 'returned' if decision == 'return' else 'rejected'
        _step_mark(step_id, status, actor, note, db=pdb)
        _tl(step['order_id'], '审批驳回' if status == 'rejected' else '审批退回',
            '%s；审批人：%s%s' % (STEP_ACTION_LABELS.get(step['action'], step['action']), actor or '—',
                                 ('；意见：' + note) if note else ''), db=pdb)
        return {'ok': True, 'message': '审批%s，未推进状态' % ('驳回' if status == 'rejected' else '退回')}
    finally:
        try:
            pdb.close()
        except Exception:
            pass


def workflow_action(ctx):
    """审批引擎按插件约定回调；本插件只处理需求工单步骤审批的三个动作。"""
    action = (ctx.get('node') or {}).get('action') or ''
    if action == 'demand_order.step.approve':
        return _step_result(ctx, 'approve')
    if action == 'demand_order.step.reject':
        return _step_result(ctx, 'reject')
    if action == 'demand_order.step.return':
        return _step_result(ctx, 'return')
    return {'ok': False, 'message': '未知审批动作：%s' % action}


def _legacy_step_insert(order_id, action, from_status, to_status, payload, submitter, at, note=''):
    if not at and not payload:
        return
    db = get_db()
    db.execute(
        'INSERT INTO %s (order_id, action, action_label, from_status, to_status, payload_json, submitter, '
        'submitted_at, approvers, approval_mode, instance_id, approval_status, decided_by, decided_at, '
        'decision_note, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)' % _t(L_STEPS),
        (order_id, action, STEP_ACTION_LABELS.get(action, action), from_status, to_status,
         json.dumps(payload, ensure_ascii=False), submitter or '旧版记录', at or _now(),
         submitter or '旧版记录', 'none', '', 'legacy', submitter or '旧版记录', at or _now(),
         note or '按已有字段补档，仅保留经办信息，不含逐步审批意见', at or _now(), _now()))
    db.commit()


def _ensure_legacy_steps(row):
    """补齐历史/经办档案：已有步骤不重复，缺什么补什么。"""
    seen = {s['action'] for s in _step_records(row['id'])}
    if row['status'] == '待评审' and not seen:
        return
    if row['reviewed_at'] and 'review' not in seen:
        _legacy_step_insert(row['id'], 'review', '待评审',
                            '待优先级确认' if row['review_result'] == 'passed' else '已关闭',
                            {'review_note': row['review_note'], 'review_mode': row['review_mode'],
                             'owner': row['owner'], 'level': row['level']},
                            row['reviewed_by'], row['reviewed_at'])
    if row['priority_confirmed_at'] and 'confirm_priority' not in seen:
        _legacy_step_insert(row['id'], 'confirm_priority', '待优先级确认', '待方案锁定',
                            {'priority': row['priority'], 'expected_date': row['expected_date'],
                             'complete_date': row['complete_date'], 'level': row['level'],
                             'priority_note': row['priority_note']},
                            row['priority_confirmed_by'], row['priority_confirmed_at'])
    scheme = _current_scheme(row['id'])
    if scheme and scheme['locked_at'] and 'scheme_lock' not in seen:
        _legacy_step_insert(row['id'], 'scheme_lock', '待方案锁定', '方案已锁定',
                            {'level': scheme['level'], 'dev_plan': scheme['dev_plan'],
                             'change_scope': scheme['change_scope'], 'self_test_points': scheme['self_test_points'],
                             'qa_test_points': scheme['qa_test_points'], 'test_scope': scheme['test_scope']},
                            scheme['locked_by'], scheme['locked_at'])
    if row['wbs_project_id'] and 'decompose' not in seen:
        _legacy_step_insert(row['id'], 'decompose', '方案已锁定', '任务分解中',
                            {'wbs_project_id': row['wbs_project_id'], 'wbs_tasks': '历史版 WBS 任务 %s 条' % (row['wbs_task_count'] or 0)},
                            '旧版记录', row['updated_at'])
    if row['dev_start_note'] and 'start_dev' not in seen:
        _legacy_step_insert(row['id'], 'start_dev', '任务分解中', '开发中',
                            {'dev_start_note': row['dev_start_note']}, '旧版记录', row['updated_at'])
    for action, at, note_key, from_s, to_s in (
        ('self_test', row['self_test_at'], 'self_test_note', '开发中', '自测完成'),
        ('code_review', row['code_review_at'], 'code_review_note', '自测完成', '上库审查'),
        ('build', row['build_at'], 'build_no', '上库审查', '已构建'),
        ('smoke', row['smoke_at'], 'smoke_note', '已构建', '冒烟通过'),
        ('ready_test', row['ready_test_at'], 'ready_test_note', '冒烟通过', '待转测'),
    ):
        if at and action not in seen:
            _legacy_step_insert(row['id'], action, from_s, to_s,
                                {note_key: row[note_key] if note_key in row.keys() else ''},
                                '旧版记录', at)
    if row['accept_at'] and 'accept' not in seen:
        _legacy_step_insert(row['id'], 'accept', '待验收确认',
                            '验收通过' if row['accept_result'] == '达成' else '开发中',
                            {'accept_note': row['accept_note'], 'result': row['accept_result']},
                            row['accept_by'], row['accept_at'])
    if row['stock_at'] and 'stock_in' not in seen:
        _legacy_step_insert(row['id'], 'stock_in', '验收通过', '已入库',
                            {'stock_location': row['stock_location'], 'stock_receiver': row['stock_receiver'],
                             'package_path': row['package_path']},
                            '旧版记录', row['stock_at'])
    if row['out_at'] and 'stock_out' not in seen:
        _legacy_step_insert(row['id'], 'stock_out', '已入库', '已出库',
                            {'out_receiver': row['out_receiver'], 'out_destination': row['out_destination'],
                             'out_note': row['out_note']}, '旧版记录', row['out_at'])



def _req_memo(key, fn):
    """v17.11.6.0：需求详情这类一页里反复算同一份闭环数据的页面，按请求缓存只读结果。"""
    try:
        from flask import g, has_request_context
        if has_request_context():
            store = getattr(g, '_do_memo', None)
            if store is None:
                store = {}
                g._do_memo = store
            if key in store:
                return store[key]
            val = fn()
            store[key] = val
            return val
    except Exception:
        pass
    return fn()


_TEST_MANAGER_EXPR_CACHE = {}


def _test_manager_expr(con):
    """返回 test_manager 的兼容 SELECT 片段；旧库没有 qt_transfers/round_id 时返回空串。

    v17.11.6.0：这段只跟库结构有关，原来一页要跑 4 次 sqlite_master + PRAGMA table_info，
    现场慢盘上每次 1~2ms。按 (库文件, 表) 缓存一次，结构不会在进程内变。
    """
    try:
        key = (getattr(con, 'user_version', None), _con_key(con))
        hit = _TEST_MANAGER_EXPR_CACHE.get(key[1])
        if hit:
            return hit
        val = _test_manager_expr_raw(con)
        _TEST_MANAGER_EXPR_CACHE[key[1]] = val
        return val
    except Exception:
        return _test_manager_expr_raw(con)


_CON_KEY_CACHE = {}


def _con_key(con):
    """连接对应的库文件路径；同一连接只探测一次（PRAGMA database_list 慢盘上也 1~2ms）。"""
    cid = id(con)
    if cid in _CON_KEY_CACHE:
        return _CON_KEY_CACHE[cid]
    key = 'mem'
    try:
        for row in con.execute('PRAGMA database_list').fetchall():
            if row[1] == 'main':
                key = row[2] or 'mem'
                break
    except Exception:
        pass
    _CON_KEY_CACHE[cid] = key
    return key


def _test_manager_expr_raw(con):
    try:
        tables = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if 'qt_transfers' not in tables:
            return "'' AS test_manager"
        cols = {r[1] for r in con.execute('PRAGMA table_info(dt_batches)').fetchall()}
        if 'round_id' not in cols:
            return "'' AS test_manager"
        return "(SELECT test_manager FROM qt_transfers WHERE round_id=b.round_id LIMIT 1) AS test_manager"
    except Exception:
        return "'' AS test_manager"


def _workflow_maps(demand_nos=None, order_ids=None):
    """一次取齐 WBS 和部门测试的进展，供列表状态视图和“当前卡点”使用。

    两个插件的数据都只读，不改对方库；查不到时返回空表，列表仍然可用。
    """
    wbs_map = {}
    con = None
    try:
        con = _main_db()
        wsql = ("SELECT TRIM(COALESCE(demand_no,'')) AS demand_no, status, owner "
                "FROM wbs_tasks WHERE COALESCE(demand_no,'')<>''")
        wargs = []
        if demand_nos is not None:
            demand_nos = [x for x in demand_nos if x]
            if not demand_nos:
                wsql = ''
            else:
                wsql += ' AND demand_no IN (%s)' % ','.join('?' * len(demand_nos))
                wargs = list(demand_nos)
        rows = con.execute(wsql, tuple(wargs)).fetchall() if wsql else []
        for r in rows:
            no = (r['demand_no'] or '').strip()
            if not no:
                continue
            d = wbs_map.setdefault(no, {'total': 0, 'done': 0, 'pending': 0,
                                        'pending_owners': [], 'all_owners': []})
            d['total'] += 1
            name = _display_name(r['owner']) or (r['owner'] or '')
            if name and name not in d['all_owners']:
                d['all_owners'].append(name)
            if (r['status'] or '').strip() in ('已完成', '已取消'):
                d['done'] += 1
            else:
                d['pending'] += 1
                if name and name not in d['pending_owners']:
                    d['pending_owners'].append(name)
    except Exception:
        wbs_map = {}
    finally:
        try:
            if con is not None:
                con.close()
        except Exception:
            pass

    test_map = {}
    con = None
    try:
        con = get_plugin_db('dept_testing')
        if con is not None:
            tm_expr = _test_manager_expr(con)
            tsql = ("SELECT i.order_id, i.result, i.note, i.tested_by, i.tested_at, "
                    "b.id AS batch_id, b.batch_no, b.status AS batch_status, "
                    "b.conclusion AS batch_conclusion, b.created_by, b.completed_by, "
                    "%s, i.id AS item_id "
                    "FROM dt_items i JOIN dt_batches b ON b.id=i.batch_id "
                    "WHERE COALESCE(i.order_id,0)>0" % tm_expr)
            targs = []
            if order_ids is not None:
                order_ids = [int(x) for x in order_ids if int(x)]
                if not order_ids:
                    tsql = ''
                else:
                    tsql += ' AND i.order_id IN (%s)' % ','.join('?' * len(order_ids))
                    targs = list(order_ids)
            tsql += ' ORDER BY i.id DESC' if tsql else ''
            rows = con.execute(tsql, tuple(targs)).fetchall() if tsql else []
            for r in rows:
                oid = int(r['order_id'] or 0)
                if oid and oid not in test_map:
                    test_map[oid] = dict(r)
    except Exception:
        test_map = {}
    finally:
        try:
            if con is not None:
                con.close()
        except Exception:
            pass

    product_owner = {}
    try:
        for p in _product_options(active_only=False):
            if p.get('code'):
                product_owner[p['code']] = p.get('owner') or ''
    except Exception:
        pass
    return wbs_map, test_map, product_owner


def _workflow_node(row, maps):
    """把一条需求投影成「当前节点 + 当前卡在谁」。

    纯计算，不写库。状态节点优先级：
    关闭/挂起 > 评审 > 方案 > 排版本 > 交付（开发/测试）> 待闭环 > 已闭环。
    """
    wbs_map, test_map, product_owner = maps
    status = (row['status'] or '').strip()
    close_source = (row['close_source'] or '').strip()
    review_result = (row['review_result'] or '').strip()
    no = (row['no'] or '').strip()
    oid = row['id']

    def person(value):
        value = (value or '').strip()
        return _display_name(value) or value if value else ''

    def first(*values):
        for v in values:
            p = person(v)
            if p:
                return p
        return ''

    if status == STATUS_CLOSED:
        _ctype = ''
        try:
            _ctype = (row['close_type'] or '').strip() if 'close_type' in row.keys() else ''
        except Exception:
            _ctype = ''
        if close_source == CLOSE_SOURCE_WBS or _ctype == CLOSE_TYPE_DONE and not (row['version_no'] or '').strip():
            # 计划外需求：WBS 干完就结项，卡点应该是“已结项”，而不是“已闭环等验收”。
            return {'key': 'closed', 'label': '已结项',
                    'owner': first(row['accept_by'], row['owner']),
                    'role': '结项人', 'action': '纳入 WBS 完成、未进版本，已在需求工单结项（依据见履历）'}
        if close_source == CLOSE_SOURCE_REVIEW or review_result in ('rejected', '不做', '不通过'):
            return {'key': 'review_reject', 'label': '评审不做',
                    'owner': first(row['reviewed_by'], row['confirmer'], row['owner']),
                    'role': '评审人', 'action': '已按评审结论关闭'}
        return {'key': 'closed', 'label': '已闭环',
                'owner': first(row['accept_by'], row['reviewed_by'], row['owner']),
                'role': '闭环确认人', 'action': '已闭环，无需处理'}

    if status == STATUS_HOLD:
        return {'key': 'hold', 'label': '已挂起', 'owner': '',
                'role': '版本规划', 'action': '到版本规划需求池恢复'}

    if status == STATUS_NEW:
        reviewer = first(row['confirmer'], row['owner'])
        return {'key': 'reviewing', 'label': '正在评审',
                'owner': reviewer or '未指定', 'role': '需求确认人' if reviewer else '需求确认人未指定',
                'action': '给出做/不做评审结论'}

    if status == '待方案':
        scheme_person = first(row['scheme_owner'], row['owner'])
        return {'key': 'scheme', 'label': '待制定方案',
                'owner': scheme_person or '未指定',
                'role': '方案负责人' if scheme_person else '方案负责人未指定',
                'action': '写方案与验收标准'}

    if status == STATUS_TEST_PLAN:
        person = first(row['test_plan_owner'], row['scheme_owner'])
        return {'key': 'test_design', 'label': '待测试方案',
                'owner': person or '未指定',
                'role': '测试方案确认人' if row['test_plan_owner'] else '测试方案确认人未指定',
                'action': '编写测试用例与测试方法并锁定'}

    if status == '方案已定':
        # v17.9.46.0：计划外需求不排版本，直接进 WBS 干；干完了就该结项，
        # 不能再拿“去排版本”催人，否则这条需求会永远挂在待排版本里没人收尾。
        w = wbs_map.get(no) if no else None
        if w and w.get('total'):
            if w.get('pending'):
                dev = first(*(w['pending_owners'] if w.get('pending_owners') else []))
                return {'key': 'developing', 'label': 'WBS 交付中（未排版本）',
                        'owner': dev or '未指定',
                        'role': 'WBS 任务负责人' if dev else 'WBS 任务负责人未指定',
                        'action': '在 WBS 完成剩余 %d 个任务' % w['pending']}
            return {'key': 'wbs_done', 'label': 'WBS 已完成，待结项',
                    'owner': first(row['owner'], row['confirmer']) or '未指定',
                    'role': '需求负责人 / 需求确认人',
                    'action': '核对 WBS 交付物并结项'}
        # v17.8.22：还没排版本时 version_product 为空，原来会退化成方案负责人；
        # 改为按需求产品码取产品负责人，取不到才回落到需求负责人。
        plan_product = (row['version_product'] or row['product_code'] or '').strip()
        plan_owner = product_owner.get(plan_product) or ''
        return {'key': 'version', 'label': '待排版本',
                'owner': plan_owner or first(row['owner']),
                'role': '版本规划负责人' if plan_owner else '版本规划（按需求产品取产品负责人）',
                'action': '纳入版本并完成排期'}

    if status == '交付中':
        w = wbs_map.get(no) if no else None
        t = test_map.get(oid)
        test_owner = ''
        if t:
            test_owner = first(t.get('tested_by'), t.get('test_manager'))
        test_started = bool(t) and (
            (t.get('result') or '待测试').strip() == '待测试'
            or (t.get('batch_status') or '').strip() in ('待测试', '测试中', '进行中')
            or bool(t.get('tested_at')))
        # WBS 已全部完成 → 已进入转测/测试；WBS 仍有未完成 → 仍在开发。
        wbs_done = bool(w and w['total'] and w['pending'] == 0)
        # 未排版本的计划外需求不会有部门测试批次，WBS 干完就是待结项。
        if wbs_done and not (row['version_no'] or '').strip() and not (t and (t.get('result') or '') == '通过'):
            return {'key': 'wbs_done', 'label': 'WBS 已完成，待结项',
                    'owner': first(row['owner'], row['confirmer']) or '未指定',
                    'role': '需求负责人 / 需求确认人',
                    'action': '核对 WBS 交付物并结项'}
        # 部门测试已通过但需求状态还没写回时，先归到「待闭环」，避免误显示为正在开发。
        if (t and (t.get('result') or '').strip() == '通过'
                and (t.get('batch_status') or '').strip() in ('测试完成', '已完成')
                and (not w or w['pending'] == 0)):
            return {'key': 'confirm', 'label': '待闭环',
                    'owner': first(row['proposer'], row['confirmer'], row['owner']) or '未指定',
                    'role': '需求提出人 / 闭环确认人', 'action': '核对验收标准并确认闭环'}
        if test_started or wbs_done:
            return {'key': 'testing', 'label': '正在测试',
                    'owner': test_owner or '未指定', 'role': '测试负责人' if test_owner else '测试负责人未指定',
                    'action': '执行测试并回填结论'}
        dev_owner = first(*(w['pending_owners'] if w and w['pending_owners'] else []))
        dev_name = first(dev_owner, row['dev_owner'], row['owner'])
        return {'key': 'developing', 'label': '正在开发',
                'owner': dev_name or '未指定',
                'role': '开发负责人' if dev_name else '开发负责人未指定',
                'action': '完成 WBS 开发任务'}

    if status in ('待验收确认', '验收通过'):
        return {'key': 'confirm', 'label': '待闭环',
                'owner': first(row['proposer'], row['confirmer'], row['owner']),
                'role': '需求提出人 / 闭环确认人', 'action': '核对验收标准并确认闭环'}

    if status == '已发布':
        return {'key': 'closed', 'label': '已闭环',
                'owner': first(row['accept_by'], row['reviewed_by'], row['owner']),
                'role': '闭环确认人', 'action': '已闭环，无需处理'}

    return {'key': 'all', 'label': STATUS_LABELS.get(status, status) or '未分类',
            'owner': '', 'role': '', 'action': '查看详情'}


def _split_version_filter(value):
    """版本筛选统一用“产品|版本号”，兼容旧链接只传版本号的写法。"""
    value = (value or '').strip()
    if '|' in value:
        product, version = value.split('|', 1)
        return product.strip(), version.strip()
    return '', value


@blueprint.route('/', strict_slashes=False)
def index():
    db = get_db()
    _ensure_tables()

    q = (request.args.get('q') or '').strip()
    product = (request.args.get('product') or '').strip()
    priority = (request.args.get('priority') or '').strip()
    version = (request.args.get('version') or '').strip()
    version_product, version_no = _split_version_filter(version)
    owner = (request.args.get('owner') or '').strip()
    close_source = (request.args.get('close_source') or '').strip()
    if close_source not in CLOSE_SOURCE_LABELS:
        close_source = ''
    # 会议评审模式：复用同一张列表，只把范围收到「待评审」并放开行内定结论。
    review_mode = (request.args.get('review') or '').strip() in ('1', 'true', 'yes')
    wf = (request.args.get('wf') or '').strip()
    if wf not in WORKFLOW_VIEW_KEYS:
        wf = ''
    # 双轴视图：stage=业务阶段（默认）；plan=规划归属（与版本规划需求池同一映射）
    view = (request.args.get('view') or 'stage').strip()
    if view not in ('stage', 'plan'):
        view = 'stage'
    plan_filter = (request.args.get('pb') or '').strip()
    if plan_filter and plan_filter not in PLAN_BUCKETS + ['不纳入规划']:
        plan_filter = ''
    page = max(1, request.args.get('page', type=int) or 1)
    size = 50 if review_mode else 15

    # v17.8.5.0：需求工单的默认入口改为宏观总览；进入列表时默认展示「全部」，
    # 不再先落在常见的「待我处理 0」空队列。只有显式传 queue 才按指定队列过滤。
    queue = (request.args.get('queue') or '').strip()
    # 兼容旧链接：stage=all/closed 不再渲染阶段卡，但可以直接落到对应工作队列。
    if not queue:
        queue = {'all': 'all', 'closed': 'closed'}.get((request.args.get('stage') or '').strip(), 'all')
    if queue not in ('todo', 'submitted', 'active', 'closed', 'all'):
        queue = 'all'
    if review_mode:
        queue = 'all'
    # 规划视角看的是全部规划归属，不受“待我处理/进行中”限制。
    if view == 'plan':
        queue = 'all'

    base_where, base_args = [], []
    if q:
        _q_sql, _q_args = listkit.like_any(q, ['title', 'no', 'customer_name', 'description'])
        base_where.append(_q_sql)
        base_args.extend(_q_args)
    if product:
        base_where.append('product_code=?')
        base_args.append(product)
    if priority:
        base_where.append('priority=?')
        base_args.append(priority)
    if version_no:
        base_where.append('version_no=?')
        base_args.append(version_no)
        if version_product:
            base_where.append('product_code=?')
            base_args.append(version_product)
        elif product:
            base_where.append('product_code=?')
            base_args.append(product)
    if owner:
        base_where.append('owner=?')
        base_args.append(owner)
    if close_source:
        base_where.append('close_source=?')
        base_args.append(close_source)
    if review_mode:
        base_where.append('status=?')
        base_args.append(STATUS_NEW)

    me_aliases = [x for x in {_me(), _my_name(), _display_name(_me())} if x]
    alias_marks = ','.join('?' * len(me_aliases)) if me_aliases else ''
    # 评审模式只列「我能评的」：管理员看全部待评审，确认人只看自己名下的，
    # 避免会上翻到一半发现某条点不动。
    if review_mode and not _is_admin() and me_aliases:
        _rmarks = ','.join('?' * len(me_aliases))
        base_where.append("(confirmer IN (%s) OR (COALESCE(confirmer,'')='' AND owner IN (%s)))"
                          % (_rmarks, _rmarks))
        base_args.extend(list(me_aliases) * 2)

    def queue_clause(key):
        """五个队列互斥口径；待我处理按当前用户能做的动作判断。"""
        if key == 'todo':
            # 与 _todo_action_for 同一口径，但下推成 SQL，避免全表读入后再逐行判断。
            return _todo_sql_condition()
        if key == 'submitted':
            if not me_aliases:
                return '1=0', []
            return ('(created_by IN (%s) OR proposer IN (%s))' % (alias_marks, alias_marks),
                    list(me_aliases) * 2)
        if key == 'active':
            return ('status IN (%s)' % ','.join("'%s'" % x for x in ACTIVE_STATUSES), [])
        if key == 'closed':
            return ("status IN ('已发布', '%s')" % STATUS_CLOSED, [])
        return '', []

    def count_for(key):
        where, args = list(base_where), list(base_args)
        qc, qa = queue_clause(key)
        if qc:
            where.append(qc)
            args.extend(qa)
        sql = 'SELECT COUNT(*) c FROM %s' % _t(L_ORDERS)
        if where:
            sql += ' WHERE ' + ' AND '.join(where)
        return db.execute(sql, tuple(args)).fetchone()['c']

    counts = {k: count_for(k) for k in ('todo', 'submitted', 'active', 'closed', 'all')}
    total = counts['all']
    # 自动关闭快捷入口：计数沿用当前产品/优先级/版本/负责人/关键词筛选，但不叠加关闭来源
    auto_where, auto_args = list(base_where), list(base_args)
    if close_source:
        auto_where = auto_where[:-1]
        auto_args = auto_args[:-1]
    auto_where.append('close_source=?')
    auto_args.append('release_auto')
    auto_sql = 'SELECT COUNT(*) c FROM %s WHERE %s' % (_t(L_ORDERS), ' AND '.join(auto_where))
    auto_count = db.execute(auto_sql, tuple(auto_args)).fetchone()['c']

    where, args = list(base_where), list(base_args)
    qc, qa = queue_clause(queue)
    if qc:
        where.append(qc)
        args.extend(qa)
    order_sql = (" ORDER BY CASE status WHEN '%s' THEN 1 ELSE 0 END,"
                 " CASE priority WHEN '紧急' THEN 0 WHEN '高' THEN 1 WHEN '中' THEN 2"
                 " WHEN '低' THEN 3 ELSE 4 END,"
                 " CASE WHEN COALESCE(expected_date,'')='' THEN 1 ELSE 0 END,"
                 ' expected_date ASC, id DESC' % STATUS_CLOSED)

    if view == 'plan':
        # v17.9.37.0：规划视角不再 SELECT * 把全部列读进内存。
        # 跨库（需求库 vs 版本库）无法 JOIN，规划桶只能留在 Python 里算，所以做法是：
        #   1) 只取算桶/算节点需要的少量列，命中数照样按全量算；
        #   2) 切片后只对当前这一页回表取完整字段。
        light_sql = (
            'SELECT id, no, status, close_source, review_result, proposer, confirmer, owner, '
            'dev_owner, scheme_owner, test_plan_owner, reviewed_by, accept_by, product_code, version_product, '
            'version_no, customer_name, source_ref, source, description, acceptance, priority, created_at, '
            'expected_date, title, level, demand_type, '
            'scheme_participants, test_plan_participants FROM %s' % _t(L_ORDERS))
        if where:
            light_sql += ' WHERE ' + ' AND '.join(where)
        scope_rows = [dict(r) for r in db.execute(light_sql + order_sql, tuple(args)).fetchall()]
        # 交付中要算 WBS 进展；“方案已定”也要算——计划外需求可能已经在 WBS 干着，
        # 不带上的话列表会一直显示“待排版本”。
        _wbs_states = ('交付中', '方案已定')
        dev_nos = sorted({(r.get('no') or '').strip() for r in scope_rows
                          if (r.get('status') or '').strip() in _wbs_states and (r.get('no') or '').strip()})
        dev_ids = sorted({int(r['id']) for r in scope_rows
                          if (r.get('status') or '').strip() in _wbs_states and r.get('id')})
        maps = _workflow_maps(demand_nos=dev_nos if dev_ids else [], order_ids=dev_ids if dev_ids else [])
        vstatus = _version_status_lookup()

        scoped = []
        wf_counts = {v['key']: 0 for v in WORKFLOW_VIEWS}
        plan_counts = {s: 0 for s in PLAN_BUCKETS}
        plan_history_rows, plan_excluded_rows = [], []
        for r in scope_rows:
            node = _workflow_node(r, maps)
            r['_node'] = node
            r['_node_key'] = node['key']
            wf_counts[node['key']] = wf_counts.get(node['key'], 0) + 1
            meta = _plan_meta(r, vstatus, wbs_info=(maps[0].get((r.get('no') or '').strip()) if maps else None))
            r.update(meta)
            if meta['plan_excluded']:
                plan_excluded_rows.append(r)
            elif meta['plan_history']:
                plan_history_rows.append(r)
            elif meta['plan_bucket'] in plan_counts:
                plan_counts[meta['plan_bucket']] += 1
            scoped.append(r)
        wf_counts['all'] = len(scoped)
        if wf and wf != 'all':
            scoped = [r for r in scoped if r['_node_key'] == wf]
        if plan_filter == PLAN_EXCLUDED:
            scoped = [r for r in scoped if r['plan_excluded']]
        else:
            scoped = [r for r in scoped if not r['plan_history'] and not r['plan_excluded']]
            if plan_filter:
                scoped = [r for r in scoped if r['plan_bucket'] == plan_filter]
        filtered_total = len(scoped)
        page_items = scoped[(page - 1) * size: page * size]
        # 只对当前页回表拿完整字段（含长文本），保证模板/导出用到的列一个不少。
        page_ids = [int(r['id']) for r in page_items if r.get('id')]
        full_by_id = {}
        if page_ids:
            fmarks = ','.join('?' * len(page_ids))
            full_by_id = {int(x['id']): dict(x) for x in db.execute(
                'SELECT * FROM %s WHERE id IN (%s)' % (_t(L_ORDERS), fmarks), tuple(page_ids)).fetchall()}
        rows = []
        for item in page_items:
            row = full_by_id.get(int(item['id'])) or dict(item)
            node = item['_node']
            row.update({'node_key': node['key'], 'node_label': node['label'],
                        'node_owner': node['owner'], 'node_role': node['role'],
                        'node_action': node['action']})
            row.update({k: v for k, v in item.items() if k.startswith('plan_')})
            rows.append(row)
    else:
        # 业务阶段列表：只拉“计算节点/计数”需要的列，先算状态视图数量；
        # 当前页再回表取完整字段。这样 8k 数据也不用把全部列和全部 plan_meta 读进内存。
        light_sql = (
            'SELECT id, no, status, close_source, review_result, proposer, confirmer, owner, '
            'dev_owner, scheme_owner, test_plan_owner, reviewed_by, accept_by, product_code, version_product, '
            'version_no, close_type, scheme_participants, test_plan_participants FROM %s' % _t(L_ORDERS))
        if where:
            light_sql += ' WHERE ' + ' AND '.join(where)
        light_rows = db.execute(light_sql + order_sql, tuple(args)).fetchall()
        # 只有“交付中”节点需要 WBS/部门测试进展；按这些需求的编号和 id 定向取，
        # 不再把全量 WBS 任务和全量测试项读进来。
        dev_rows = [dict(r) for r in light_rows if (r['status'] or '').strip() in ('交付中', '方案已定')]
        dev_nos = sorted({(r['no'] or '').strip() for r in dev_rows if (r['no'] or '').strip()})
        dev_ids = sorted({int(r['id']) for r in dev_rows if r['id']})
        maps = _workflow_maps(demand_nos=dev_nos if dev_ids else [], order_ids=dev_ids if dev_ids else [])

        scoped_light = []
        wf_counts = {v['key']: 0 for v in WORKFLOW_VIEWS}
        for raw in light_rows:
            r = dict(raw)
            node = _workflow_node(r, maps)
            r['_node_key'] = node['key']
            scoped_light.append(r)
            if node['key'] in wf_counts:
                wf_counts[node['key']] += 1
        wf_counts['all'] = len(scoped_light)

        if wf and wf != 'all':
            matching_ids = [r['id'] for r in scoped_light if r['_node_key'] == wf]
        else:
            matching_ids = None
        filtered_total = len(matching_ids) if matching_ids is not None else len(scoped_light)

        full_sql = 'SELECT * FROM %s' % _t(L_ORDERS)
        if where:
            full_sql += ' WHERE ' + ' AND '.join(where)
        if matching_ids is not None:
            page_ids = matching_ids[(page - 1) * size: page * size]
            if page_ids:
                by_id = {int(r['id']): dict(r) for r in db.execute(
                    'SELECT * FROM %s WHERE id IN (%s)' % (_t(L_ORDERS), ','.join('?' * len(page_ids))),
                    tuple(page_ids)).fetchall()}
                rows = [by_id[i] for i in page_ids if i in by_id]
            else:
                rows = []
        else:
            rows = db.execute(full_sql + order_sql + ' LIMIT ? OFFSET ?',
                              tuple(args + [size, (page - 1) * size])).fetchall()

        # 规划标签只给当前页 15 行算，不再为全量候选算一遍。
        vstatus = _version_status_lookup() if rows else {}
        rows = [dict(r) for r in rows]
        for r in rows:
            r.update(_plan_meta(r, vstatus, wbs_info=(maps[0].get((r.get('no') or '').strip()) if maps else None)))
            node = _workflow_node(r, maps)
            r['node_key'] = node['key']
            r['node_label'] = node['label']
            r['node_owner'] = node['owner']
            r['node_role'] = node['role']
            r['node_action'] = node['action']
            if node['key'] == 'wbs_done' and r['status'] != STATUS_CLOSED:
                # 活干完了就该收口：把“去排版本”换成“去结项”，别让人一直以为还得排版本。
                r['node_action'] = '确认交付并结项'
        plan_counts = {s: 0 for s in PLAN_BUCKETS}
        plan_history_rows, plan_excluded_rows = [], []

    today = date.today()
    result = []
    for raw in rows:
        r = dict(raw)
        step = dict(NEXT_STEP.get(r['status'], {'label': '查看详情', 'tab': 'overview', 'kind': 'normal'}))
        if r['status'] == '待方案' and not (r['acceptance'] or '').strip():
            step['label'] = '补资料'
        if r['status'] == '方案已定':
            step['label'] = '查看版本' if (r['version_no'] or '').strip() else ('结项' if r.get('node_key') == 'wbs_done' else '去排版本')
            step['tab'] = 'scheme'
        due_text, due_state, days = '', 'none', None
        expected = (r['expected_date'] or '').strip()
        # v17.8.22：已闭环/已发布的需求不再标逾期，否则列表里一片红，看不出真正要催的单
        if expected and r['status'] not in (STATUS_CLOSED, '已发布'):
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
        r.update({'can_review': bool(_can_review(r))})
        r.update({'next_label': step['label'], 'next_tab': step['tab'],
                  'next_kind': step['kind'], 'due_text': due_text,
                  'due_state': due_state, 'days_left': days,
                  'status_label': ('待结项' if r.get('node_key') == 'wbs_done' and r['status'] != STATUS_CLOSED
                                   else ('WBS 交付中' if r.get('node_key') == 'developing' and r['status'] == '方案已定'
                                         else STATUS_LABELS.get(r['status'], r['status']))),
                  # v17.8.22：列表展示全部需求，但无权限的行不再给链接（避免点开 403 裸页）
                  'can_view': bool(_can_view(r))})
        result.append(r)

    # v17.1.2：列表按业务表格列展示，产品名从版本规划产品档案取，不再只露代码。
    _all_products = _product_options(active_only=False)
    _product_names = {p['code']: p['name'] for p in _all_products}
    for r in result:
        r.update(_demand_table_view(r, _product_names, node_key=r.get('node_key') or ''))

    stats = {
        'total': total,
        'todo': counts['todo'],
        'submitted': counts['submitted'],
        'active': counts['active'],
        'closed': counts['closed'],
        'pending_review': db.execute("SELECT COUNT(*) c FROM %s WHERE status='待评审'" % _t(L_ORDERS)).fetchone()['c'],
        'waiting_confirm': db.execute("SELECT COUNT(*) c FROM %s WHERE status='待验收确认'" % _t(L_ORDERS)).fetchone()['c'],
        'release_auto': auto_count,
    }
    products = _product_options()
    versions = []
    for r in db.execute(
            "SELECT DISTINCT product_code, version_no FROM %s "
            "WHERE COALESCE(version_no,'')<>'' ORDER BY product_code, version_no" % _t(L_ORDERS)).fetchall():
        code, no = (r['product_code'] or '').strip(), (r['version_no'] or '').strip()
        versions.append({'key': (code + '|' + no) if code else no,
                         'label': ((code + ' · ') if code else '') + no})
    owners = [r['owner'] for r in db.execute(
        "SELECT DISTINCT owner FROM %s WHERE COALESCE(owner,'')<>'' ORDER BY owner" % _t(L_ORDERS)
    ).fetchall()]

    # 会议评审入口：管理员随时可开；普通用户只在自己有待评审单据时看到开关，
    # 避免无关角色看到一个点进去全是「无权评审」的空列表。
    review_mine = 0
    if me_aliases:
        _marks = ','.join('?' * len(me_aliases))
        review_mine = db.execute(
            "SELECT COUNT(*) c FROM %s WHERE status=? AND (confirmer IN (%s) "
            "OR (COALESCE(confirmer,'')='' AND owner IN (%s)))"
            % (_t(L_ORDERS), _marks, _marks),
            tuple([STATUS_NEW] + list(me_aliases) * 2)).fetchone()['c']
    review_entry = bool(_is_admin() or review_mine or review_mode)
    review_users = [{'username': u['username'], 'name': u['display_name'] or u['username']}
                    for u in _users() if u['username']]

    return render_template('do_list.html', rows=result, stats=stats, q=q, queue=queue,
                           review_mode=review_mode, review_entry=review_entry,
                           review_mine=review_mine, review_users=review_users,
                           page=page, size=size, total=filtered_total,
                           pages=max(1, (filtered_total + size - 1) // size),
                           products=products, versions=versions, owners=owners,
                           filter_product=product, filter_priority=priority,
                           filter_version=version, filter_owner=owner,
                           filter_close_source=close_source, close_sources=CLOSE_SOURCE_LABELS,
                           filter_wf=wf, wf_views=WORKFLOW_VIEWS, wf_counts=wf_counts,
                           PRIORITIES=PRIORITIES, LEVEL_MAP=LEVEL_MAP, NEXT_STEP=NEXT_STEP,
                           view=view, plan_filter=plan_filter, plan_counts=plan_counts,
                           plan_buckets=PLAN_BUCKETS, plan_bucket_hints=PLAN_BUCKET_HINTS,
                           plan_bucket_tags=PLAN_BUCKET_TAG, plan_excluded_label=PLAN_EXCLUDED,
                           plan_history_rows=plan_history_rows,
                           plan_excluded_rows=plan_excluded_rows,
                           plan_history_count=len(plan_history_rows),
                           plan_excluded_count=len(plan_excluded_rows))




@blueprint.route('/overview')
def overview():
    """需求全景：从产品、阶段、版本响应和风险四个维度看全部需求。

    列表页回答「我现在要处理什么」，本页回答「整体盘子怎么样、哪些产品/需求需要关注」。
    只读聚合，不改变任何工单状态。
    """
    db = get_db()
    _ensure_tables()
    orders = [dict(r) for r in db.execute(
        'SELECT id, no, title, product_code, status, priority, expected_date, complete_date, '
        'version_no, version_product, owner, scheme_owner, customer_name, '
        'created_at, updated_at, proposer, created_by FROM %s ORDER BY id DESC' % _t(L_ORDERS)
    ).fetchall()]

    products = _product_options(active_only=False)
    product_names = {p.get('code'): (p.get('name') or p.get('code')) for p in products}
    product_owner = {p.get('code'): _display_name(p.get('owner') or '') for p in products}

    # 产品档案里没有的历史编码也要能看到，不能因为档案被停用就从总览消失。
    known = {p.get('code') for p in products if p.get('code')}
    for r in orders:
        code = (r.get('product_code') or '').strip()
        if code and code not in known:
            known.add(code)
            product_names[code] = code
            product_owner[code] = ''

    stage_key = {}
    for g in STAGE_GROUPS:
        for st in g['statuses']:
            stage_key[st] = g['key']
    stage_key[STATUS_CLOSED] = 'closed'

    def blank_product(code='', name=''):
        return {
            'code': code, 'name': name or code or '未指定产品', 'owner': product_owner.get(code, ''),
            'total': 0, 'active': 0, 'closed': 0, 'hold': 0, 'overdue': 0,
            'versioned': 0, 'to_plan': 0, 'risk_unversioned': 0, 'urgent': 0, 'risk_count': 0,
            'stages': {g['key']: 0 for g in STAGE_GROUPS},
            'stage_segments': [],
        }

    overall = blank_product('__all__', '全部产品')
    overall['stages']['closed'] = 0
    groups = {}
    for p in products:
        code = (p.get('code') or '').strip()
        if code:
            groups[code] = blank_product(code, product_names.get(code) or code)
    if any(not (r.get('product_code') or '').strip() for r in orders):
        groups[''] = blank_product('', '未指定产品')

    today = date.today()
    risk_ids = set()
    for r in orders:
        status = (r.get('status') or '').strip()
        code = (r.get('product_code') or '').strip()
        if code not in groups:
            groups[code] = blank_product(code, product_names.get(code) or code)
        g = groups[code]
        skey = stage_key.get(status, 'closed')
        is_active = status in ACTIVE_STATUSES
        is_closed = status in ('已发布', STATUS_CLOSED)
        expected = (r.get('complete_date') or r.get('expected_date') or '').strip()
        overdue_days = 0
        if expected and is_active:
            try:
                overdue_days = (today - datetime.strptime(expected[:10], '%Y-%m-%d').date()).days
            except ValueError:
                overdue_days = 0
        overdue = 1 if overdue_days > 0 else 0
        versioned = 1 if (r.get('version_no') or '').strip() else 0
        risk_unversioned = 1 if status in ('交付中', '待验收确认', '验收通过') and not versioned else 0
        to_plan = 1 if status == '方案已定' and not versioned else 0
        urgent = 1 if is_active and (r.get('priority') or '') in ('紧急', '高') else 0

        age_days = 0
        created = (r.get('created_at') or '').strip()
        if created and is_active:
            try:
                age_days = max(0, (today - datetime.strptime(created[:10], '%Y-%m-%d').date()).days)
            except ValueError:
                age_days = 0

        r['_stage_key'] = skey
        r['_overdue_days'] = overdue_days
        r['_versioned'] = bool(versioned)
        r['_risk_unversioned'] = bool(risk_unversioned)
        r['_to_plan'] = bool(to_plan)
        r['_age_days'] = age_days
        r['_product_name'] = product_names.get(code) or code or '未指定产品'

        for target in (overall, g):
            target['total'] += 1
            target['active'] += 1 if is_active else 0
            target['closed'] += 1 if is_closed else 0
            target['hold'] += 1 if status == STATUS_HOLD else 0
            target['overdue'] += overdue
            target['versioned'] += versioned
            target['risk_unversioned'] += risk_unversioned
            target['to_plan'] += to_plan
            target['urgent'] += urgent
            target['stages'][skey] = target['stages'].get(skey, 0) + 1

    # 产品卡按需求量排序；空产品也保留，方便看到「这个产品还没有需求」。
    product_rows = sorted(groups.values(), key=lambda x: (-x['total'], x['code'] or 'zzz'))
    for p in product_rows:
        total = p['total'] or 1
        p['stage_segments'] = [
            {'key': g['key'], 'label': g['name'], 'count': p['stages'].get(g['key'], 0),
             'pct': round(p['stages'].get(g['key'], 0) * 100.0 / total, 1)}
            for g in STAGE_GROUPS
        ]
        closed_n = p['stages'].get(STATUS_CLOSED, 0)
        if closed_n:
            p['stage_segments'].append({'key': 'closed', 'label': '已关闭', 'count': closed_n,
                                        'pct': round(closed_n * 100.0 / total, 1)})
        p['coverage'] = round(p['versioned'] * 100.0 / p['total'], 0) if p['total'] else 0
        # 产品卡不只给数量，给一条最能代表当前盘子的需求，避免总览变成纯数字墙。
        candidates = [r for r in orders
                      if (r.get('product_code') or '').strip() == p['code'] and
                      r.get('status') not in ('已发布', STATUS_CLOSED)]
        rank = {'紧急': 0, '高': 1, '中': 2, '低': 3}
        candidates.sort(key=lambda r: (-r['_overdue_days'], rank.get(r.get('priority'), 9),
                                       r.get('expected_date') or '9999', -r['id']))
        p['sample'] = candidates[0] if candidates else None
    overall['stage_segments'] = []
    overall['coverage'] = round(overall['versioned'] * 100.0 / overall['total'], 0) if overall['total'] else 0

    stage_rows = []
    for g in STAGE_GROUPS:
        count = overall['stages'].get(g['key'], 0)
        stage_rows.append({
            'key': g['key'], 'name': g['name'], 'short': g['short'], 'count': count,
            'pct': round(count * 100.0 / overall['total'], 1) if overall['total'] else 0,
        })
    closed_count = overall['stages'].get('closed', 0)
    closed_row = {'key': 'closed', 'name': STAGE_CLOSED['name'], 'short': STAGE_CLOSED['short'],
                  'count': closed_count,
                  'pct': round(closed_count * 100.0 / overall['total'], 1) if overall['total'] else 0}

    # 需要关注：逾期最优先，其次是交付/验收阶段没有版本号，再看紧急/高优。
    attention = []
    risk_by_product = {}
    for r in orders:
        tags, score, critical = [], 0, False
        if r['_overdue_days'] > 0:
            tags.append({'kind': 'overdue', 'text': '逾期 %d 天' % r['_overdue_days']})
            score = max(score, 1000 + r['_overdue_days'])
            critical = True
        if r['_risk_unversioned']:
            tags.append({'kind': 'risk', 'text': '交付中无版本'})
            score = max(score, 500)
            critical = True
        elif r['_to_plan']:
            tags.append({'kind': 'plan', 'text': '待排版本'})
            score = max(score, 100)
        status = (r.get('status') or '').strip()
        if status == '待评审' and r['_age_days'] >= 7:
            tags.append({'kind': 'aging', 'text': '评审停留 %d 天' % r['_age_days']})
            score = max(score, 450)
            critical = True
        elif status == '待方案' and r['_age_days'] >= 14:
            tags.append({'kind': 'aging', 'text': '方案停留 %d 天' % r['_age_days']})
            score = max(score, 420)
            critical = True
        elif status in ('待验收确认', '验收通过') and r['_age_days'] >= 30:
            tags.append({'kind': 'aging', 'text': '验收停留 %d 天' % r['_age_days']})
            score = max(score, 400)
            critical = True
        if (r.get('priority') or '') in ('紧急', '高') and r.get('status') in ACTIVE_STATUSES:
            tags.append({'kind': 'urgent', 'text': '%s优先级' % r.get('priority')})
            score = max(score, 300)
        if not tags:
            continue
        if critical:
            risk_ids.add(r['id'])
            code = (r.get('product_code') or '').strip()
            risk_by_product[code] = risk_by_product.get(code, 0) + 1
        r['_tags'] = tags
        r['_risk_score'] = score
        r['_critical'] = critical
        attention.append(r)
    attention.sort(key=lambda x: (-x['_risk_score'], x.get('expected_date') or '9999', -x['id']))
    for r in attention:
        st = (r.get('status') or '').strip()
        if r.get('_risk_unversioned'):
            r['_coordinate'] = '补版本'
        elif st == '方案已定':
            r['_coordinate'] = '排版本'
        elif st == '待评审':
            r['_coordinate'] = '催评审'
        elif st == '待方案':
            r['_coordinate'] = '补方案'
        elif st == STATUS_TEST_PLAN:
            r['_coordinate'] = '催测试方案'
        elif st in ('待验收确认', '验收通过'):
            r['_coordinate'] = '发起确认'
        elif st == STATUS_HOLD:
            r['_coordinate'] = '恢复'
        elif st == '交付中':
            r['_coordinate'] = '催交付'
        else:
            r['_coordinate'] = '跟进'
    attention_total = len(attention)
    risk_total = len(risk_ids)

    # ---- 合并“我的需求”：个人待办、我负责、我提交，全部放进本页 ----
    # 原来的 /my 是一个独立子页面；这里只读聚合，不改变任何工单状态。
    me = _me()
    display = _my_name()
    aliases = {x for x in (me, display, _display_name(me)) if x}

    def mine(value):
        v = (value or '').strip()
        return bool(v and (v in aliases or _display_name(v) in aliases))

    def is_open(r):
        return (r.get('status') or '') not in ('已发布', STATUS_CLOSED)

    def due_label(days):
        if days is None:
            return '未设时间', False
        if days < 0:
            return '逾期 %d 天' % (-days), True
        if days == 0:
            return '今天到期', False
        return '剩余 %d 天' % days, False

    def row_person(r):
        return (_display_name(r.get('owner') or r.get('scheme_owner') or
                              r.get('test_plan_owner') or '') or '待指派')

    def stage_class(status):
        status = (status or '')
        if status == '方案已定':
            return 'sa'
        if status == '交付中':
            return 'sd'
        if status in ('待验收确认', '验收通过'):
            return 'sc'
        return ''

    order_map = {r['id']: r for r in orders}
    my_todos_data = my_todos(db, me)
    todo_by_id = {t['id']: t for t in my_todos_data}
    todo_ids = set(todo_by_id)

    owned_open = [r for r in orders if is_open(r) and any(
        mine(r.get(k)) for k in ('owner', 'scheme_owner', 'test_plan_owner'))]
    my_ids = set(todo_ids) | {r['id'] for r in owned_open}

    my_rows = []
    for oid in my_ids:
        r = order_map.get(oid)
        if not r:
            continue
        t = todo_by_id.get(oid) or {}
        action = (t.get('todo') or t.get('action') or '').strip()
        flags = []
        if action:
            flags.append('confirm' if action == '需求闭环确认' else 'todo')
        is_owned = any(mine(r.get(k)) for k in ('owner', 'scheme_owner', 'test_plan_owner'))
        if is_owned:
            flags.append('owned')
        days = t.get('days_left')
        if t:
            due_text, hot = due_label(days)
        else:
            raw_due = (r.get('complete_date') or r.get('expected_date') or '').strip()
            days = None
            if raw_due:
                try:
                    days = (datetime.strptime(raw_due[:10], '%Y-%m-%d').date() - today).days
                except ValueError:
                    days = None
            due_text, hot = due_label(days)
        my_rows.append({
            'id': r['id'],
            'no': r.get('no') or ('#' + str(r['id'])),
            'title': r.get('title') or '未命名需求',
            'product_code': (r.get('product_code') or '').strip(),
            'product_name': r.get('_product_name') or '未指定产品',
            'status': r.get('status') or '—',
            'stage_cls': stage_class(r.get('status')),
            'due_text': due_text,
            'hot': hot,
            'age_days': r.get('_age_days') or 0,
            'action': action or ('负责跟进' if is_owned else '处理'),
            'person': row_person(r),
            'flags': flags,
            'days': days,
            'tab': 'my',
        })
    my_rows.sort(key=lambda x: (x['days'] is None,
                                x['days'] if x['days'] is not None else 9999,
                                -x['id']))

    # ---- 我提出的需求：按“当前状态”做互斥分类，便于直接筛选和跟踪 ----
    submitted = [r for r in orders if mine(r.get('created_by')) or mine(r.get('proposer'))]

    def submitted_bucket(r):
        status = (r.get('status') or '').strip()
        if status == '已发布':
            return '已发布'
        if status == STATUS_HOLD:
            return '挂起'
        if status in ('待评审', '待方案', STATUS_TEST_PLAN):
            return '评审中'
        if (r.get('version_no') or '').strip():
            return '已排版本'
        return '其他'

    submitted_rows = []
    for r in sorted(submitted, key=lambda x: ((x.get('updated_at') or ''), x.get('id') or 0), reverse=True):
        bucket = submitted_bucket(r)
        age = r.get('_age_days') or 0
        if bucket == '已发布':
            due_text, hot = '已完成', False
        elif bucket == '挂起':
            due_text, hot = '已挂起', False
        else:
            due_text, hot = '已停留 %d 天' % age, False
        submitted_rows.append({
            'id': r['id'],
            'no': r.get('no') or ('#' + str(r['id'])),
            'title': r.get('title') or '未命名需求',
            'product_code': (r.get('product_code') or '').strip(),
            'product_name': r.get('_product_name') or '未指定产品',
            'status': r.get('status') or '—',
            'stage_cls': stage_class(r.get('status')),
            'bucket': bucket,
            'due_text': due_text,
            'hot': hot,
            'age_days': age,
            'action': {'评审中': '等评审', '已排版本': '跟踪交付', '已发布': '看闭环', '挂起': '看原因', '其他': '看状态'}.get(bucket, '跟踪'),
            'person': row_person(r),
            'flags': [],
            'days': None,
            'tab': 'submitted',
        })

    # ---- 全平台卡点：沿用总览原有风险队列，不再截断 ----
    global_rows = []
    for r in attention:
        global_rows.append({
            'id': r['id'],
            'no': r.get('no') or ('#' + str(r['id'])),
            'title': r.get('title') or '未命名需求',
            'product_code': (r.get('product_code') or '').strip(),
            'product_name': r.get('_product_name') or '未指定产品',
            'status': r.get('status') or '—',
            'stage_cls': stage_class(r.get('status')),
            'due_text': '停留 %d 天' % (r.get('_age_days') or 0),
            'hot': bool(r.get('_overdue_days')),
            'age_days': r.get('_age_days') or 0,
            'action': r.get('_coordinate') or '跟进',
            'person': row_person(r),
            'flags': [],
            'days': None,
            'tab': 'global',
        })

    todo_only_n = sum(1 for r in my_rows if 'todo' in r['flags'])
    confirm_n = sum(1 for r in my_rows if 'confirm' in r['flags'])
    my_stats = {
        'total': len(my_rows),
        'todo': todo_only_n + confirm_n,
        'todo_only': todo_only_n,
        'confirm': confirm_n,
        'owned': len(owned_open),
    }
    submitted_stats = {
        'total': len(submitted_rows),
        'reviewing': sum(1 for r in submitted_rows if r['bucket'] == '评审中'),
        'versioned': sum(1 for r in submitted_rows if r['bucket'] == '已排版本'),
        'published': sum(1 for r in submitted_rows if r['bucket'] == '已发布'),
        'hold': sum(1 for r in submitted_rows if r['bucket'] == '挂起'),
        'other': sum(1 for r in submitted_rows if r['bucket'] == '其他'),
    }

    # 工单卡：页签 + 当前页，每页 5 条；产品矩阵每页 5 个产品。
    queue_tab = (request.args.get('tab') or 'global').strip()
    if queue_tab not in ('my', 'submitted', 'global'):
        queue_tab = 'global'
    if queue_tab == 'my':
        queue_filters = [
            {'key': 'all', 'label': '全部待办', 'count': my_stats['todo']},
            {'key': 'todo', 'label': '待我处理', 'count': my_stats['todo_only']},
            {'key': 'confirm', 'label': '等我确认', 'count': my_stats['confirm']},
            {'key': 'owned', 'label': '我负责', 'count': my_stats['owned']},
        ]
        tab_rows = my_rows
    elif queue_tab == 'submitted':
        queue_filters = [
            {'key': 'all', 'label': '全部', 'count': submitted_stats['total']},
            {'key': '评审中', 'label': '评审中', 'count': submitted_stats['reviewing']},
            {'key': '已排版本', 'label': '已排版本', 'count': submitted_stats['versioned']},
            {'key': '已发布', 'label': '已发布', 'count': submitted_stats['published']},
            {'key': '挂起', 'label': '挂起', 'count': submitted_stats['hold']},
            {'key': '其他', 'label': '其他', 'count': submitted_stats['other']},
        ]
        tab_rows = submitted_rows
    else:
        queue_filters = []
        tab_rows = global_rows

    queue_filter = (request.args.get('qfilter') or 'all').strip()
    filter_keys = {f['key'] for f in queue_filters}
    if queue_filter not in filter_keys:
        queue_filter = 'all'
    if queue_tab == 'my':
        if queue_filter == 'all':
            active_rows = [r for r in tab_rows if ('todo' in r['flags'] or 'confirm' in r['flags'])]
        else:
            active_rows = [r for r in tab_rows if queue_filter in r['flags']]
    elif queue_tab == 'submitted':
        active_rows = tab_rows if queue_filter == 'all' else [
            r for r in tab_rows if r['bucket'] == queue_filter]
    else:
        active_rows = tab_rows

    queue_per_page = 5
    try:
        queue_page = int(request.args.get('page') or 1)
    except (TypeError, ValueError):
        queue_page = 1
    queue_pages = max(1, (len(active_rows) + queue_per_page - 1) // queue_per_page)
    # 从详情返回时如果 hl 落在后面的页，自动翻到那一页，保证闪烁定位可见。
    try:
        hl_id = int(request.args.get('hl') or 0)
    except (TypeError, ValueError):
        hl_id = 0
    if hl_id:
        for idx, r in enumerate(active_rows):
            if r.get('id') == hl_id:
                queue_page = idx // queue_per_page + 1
                break
    queue_page = min(max(queue_page, 1), queue_pages)
    queue_rows = active_rows[(queue_page - 1) * queue_per_page:queue_page * queue_per_page]
    queue_total = len(active_rows)
    queue_page_start = (queue_page - 1) * queue_per_page + 1 if queue_total else 0
    queue_page_end = min(queue_page * queue_per_page, queue_total)

    matrix_rows = [p for p in product_rows if p['total']]
    prod_per_page = 5
    try:
        prod_page = int(request.args.get('prod_page') or 1)
    except (TypeError, ValueError):
        prod_page = 1
    prod_pages = max(1, (len(matrix_rows) + prod_per_page - 1) // prod_per_page)
    prod_page = min(max(prod_page, 1), prod_pages)
    products_page = matrix_rows[(prod_page - 1) * prod_per_page:prod_page * prod_per_page]
    prod_total = len(matrix_rows)

    for p in product_rows:
        p['risk_count'] = risk_by_product.get(p['code'], 0)
    status_counts = {}
    for r in orders:
        status_counts[(r.get('status') or '')] = status_counts.get((r.get('status') or ''), 0) + 1
    aging_count = sum(1 for r in orders if any(t.get('kind') == 'aging' for t in (r.get('_tags') or [])))
    overdue_all, unversioned_all = 0, 0
    for r in orders:
        if r.get('status') in ACTIVE_STATUSES:
            due = (r.get('complete_date') or r.get('expected_date') or '').strip()
            if due:
                try:
                    if datetime.strptime(due[:10], '%Y-%m-%d').date() < today:
                        overdue_all += 1
                except ValueError:
                    pass
        if (r.get('status') or '') in ('交付中', '待验收确认', '验收通过') and not (r.get('version_no') or '').strip():
            unversioned_all += 1
    pending_work = sum(status_counts.get(x, 0) for x in ('待评审', '待方案', STATUS_TEST_PLAN))
    week_start = today - timedelta(days=6)
    week_closed = 0
    for r in orders:
        if (r.get('status') or '') not in ('已发布', STATUS_CLOSED):
            continue
        upd = (r.get('updated_at') or '')[:10]
        if upd:
            try:
                if datetime.strptime(upd, '%Y-%m-%d').date() >= week_start:
                    week_closed += 1
            except ValueError:
                pass
    recent = sorted(orders, key=lambda x: ((x.get('updated_at') or ''), x.get('id') or 0), reverse=True)[:8]

    stats = {
        'total': overall['total'], 'active': overall['active'], 'closed': overall['closed'],
        'versioned': overall['versioned'], 'overdue': overdue_all,
        'risk_total': risk_total, 'attention_total': attention_total,
        'pending_review': overall['stages'].get('pending', 0),
        'coverage': overall['coverage'], 'products': len([p for p in product_rows if p['total']]),
        'urgent': overall['urgent'],
        'pending_work': pending_work, 'week_closed': week_closed,
        'pending_review_n': status_counts.get('待评审', 0),
        'pending_scheme_n': status_counts.get('待方案', 0),
        'pending_test_n': status_counts.get(STATUS_TEST_PLAN, 0),
        'aging_total': aging_count, 'risk_unversioned_total': unversioned_all, 'hold': overall['stages'].get('hold', 0),
        'closed_status': status_counts.get(STATUS_CLOSED, 0),
        'published_n': status_counts.get('已发布', 0),
    }

    return render_template('do_overview_v2.html', stats=stats, products=product_rows,
                           stage_rows=stage_rows, closed_row=closed_row,
                           attention=attention, recent=recent, today=today,
                           stage_groups=STAGE_GROUPS,
                           my_stats=my_stats, submitted_stats=submitted_stats,
                           queue_tab=queue_tab, queue_filter=queue_filter,
                           queue_filters=queue_filters, queue_rows=queue_rows,
                           queue_total=queue_total, queue_page=queue_page,
                           queue_pages=queue_pages, queue_page_start=queue_page_start,
                           queue_page_end=queue_page_end,
                           products_page=products_page, prod_total=prod_total,
                           prod_page=prod_page, prod_pages=prod_pages)


def _bug_context(bug_no):
    """按缺陷编号读取部门测试缺陷，仅用于把缺陷转成需求时预填。"""
    bug_no = (bug_no or '').strip()
    if not bug_no.startswith('BUG-'):
        return None
    con = None
    try:
        con = get_plugin_db('dept_testing')
        row = con.execute(
            'SELECT id, campaign_id, bug_no, title, description, status, severity, priority, defect_type, '
            'environment, found_version, reproduce_steps, expected_result, actual_result, '
            'assignee, created_by, created_at FROM qt_defects WHERE bug_no=? '
            'ORDER BY id DESC LIMIT 1', (bug_no,)).fetchone()
        return dict(row) if row else None
    except Exception:
        return None
    finally:
        try:
            if con is not None:
                con.close()
        except Exception:
            pass


def _linked_demands_for_bug(bug_no):
    """同一条缺陷已经转过的需求；只提示，不阻止继续登记。"""
    bug_no = (bug_no or '').strip()
    if not bug_no:
        return []
    result = []
    try:
        rows = get_db().execute(
            'SELECT id, no, title, status, source_ref FROM %s WHERE source_ref LIKE ?'
            % _t(L_ORDERS), ('%%%s%%' % bug_no,)).fetchall()
    except Exception:
        return result
    for row in rows:
        refs = [x.strip() for x in (row['source_ref'] or '').replace('，', ',').split(',')
                if x.strip()]
        if bug_no in refs:
            result.append({'id': row['id'], 'no': row['no'], 'title': row['title'],
                           'status': row['status']})
    return result


def _bug_demand_data(bug):
    """把缺陷里的已知事实带进需求表单，减少同一个人重复录入。"""
    bug_no = (bug.get('bug_no') or '').strip()
    desc = (bug.get('description') or '').strip()
    # 标题只取一行：优先缺陷标题，没有标题再用描述首行，避免把复现步骤整段塞进需求标题
    head = (bug.get('title') or desc.split('\n')[0] or '').strip()
    title = ('缺陷转需求：%s' % head).strip()[:120] if head else '缺陷转需求：%s' % bug_no
    parts = ['【来源缺陷】%s' % bug_no]
    labels = [('缺陷现象', 'description'), ('复现步骤', 'reproduce_steps'),
              ('预期结果', 'expected_result'), ('实际结果', 'actual_result'),
              ('发现版本', 'found_version'), ('发现环境', 'environment')]
    for label, key in labels:
        value = (bug.get(key) or '').strip()
        if value:
            parts.append('【%s】%s' % (label, value))
    env = (bug.get('environment') or '').strip()
    source = '市场客户需求' if '客户' in env else '内部改进'
    priority = {'P0': '紧急', 'P1': '高', 'P2': '中', 'P3': '低'}.get(
        (bug.get('priority') or '').strip(), '中')
    return {
        'title': title,
        'description': '\n'.join(parts),
        'acceptance': '缺陷 %s 修复后，按原复现步骤回归通过，现场不再复现。' % bug_no,
        'remark': '由部门测试缺陷 %s 转需求；缺陷状态：%s；处理人：%s。' % (
            bug_no, bug.get('status') or '—', bug.get('assignee') or '未指定'),
        'source': source,
        'demand_type': '缺陷修复',
        'priority': priority,
        'source_ref': bug_no,
    }


def _render_new_form(data, bug_context=None, linked_demands=None):
    return render_template('do_form.html', row=None, SOURCES=SOURCES, PRIORITIES=PRIORITIES,
                           DEMAND_TYPES=DEMAND_TYPES, REVIEW_MODES=REVIEW_MODES, data=data,
                           products=_product_options(), users=_users(), LEVELS=LEVELS,
                           bug_context=bug_context, linked_demands=linked_demands or [])


@blueprint.route('/new', methods=['GET', 'POST'])
def new():
    _ensure_tables()
    if request.method == 'POST':
        bug_no = _form('bug')
        bug_context = _bug_context(bug_no) if bug_no else None
        linked_demands = _linked_demands_for_bug(bug_no) if bug_no else []
        title = _form('title')
        if not title:
            flash('需求标题不能为空', 'error')
            return _render_new_form(request.form, bug_context, linked_demands)
        if not _product_valid(_form('product_code')):
            flash('产品必须从版本规划的产品档案中选择；如档案里没有，请先在版本规划新增产品', 'error')
            return _render_new_form(request.form, bug_context, linked_demands)
        priority = _form('priority', '中')
        mode = _form('review_mode') or ('紧急需求' if priority == '紧急' else '普通需求')
        proposer = _form('proposer') or _my_name()
        confirmer = _known_username(_form('confirmer'))
        # v17.9.23.0：不强制独立确认人；不选时默认登记人本人，一人多岗可直接自评。
        if not _form('confirmer'):
            confirmer = _known_username(proposer) or _my_name()
        if not confirmer:
            flash('需求确认人不在人员档案中，请从下拉名单选择', 'error')
            return _render_new_form(request.form, bug_context, linked_demands)
        source_ref = _form('source_ref')
        if bug_context and bug_no:
            refs = [x.strip() for x in source_ref.replace('，', ',').split(',') if x.strip()]
            if bug_no not in refs:
                refs.append(bug_no)
            source_ref = ','.join(refs)
        db = get_db()
        # 工单号在登记时生成：评审前也能用编号沟通、追溯，不必等到评审通过才有号。
        # BEGIN IMMEDIATE 让“取最大号 + 插入”在同一写事务里串行，避免并发登记撞号。
        db.execute('BEGIN IMMEDIATE')
        try:
            demand_no = _next_no(_form('product_code'))
            cur = db.execute(
                'INSERT INTO %s (no, title, source, source_ref, product_code, customer_name, contact_name, demand_type, priority, '
                'description, acceptance, remark, proposer, raised_at, expected_date, review_mode, confirmer, owner, '
                'scheme_owner, scheme_participants, scheme_output_date, lead_group, dev_group, complete_date, version_no, '
                'level, level_source, status, created_by, created_at, updated_at) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)' % _t(L_ORDERS),
                (demand_no, title, _form('source'), source_ref, _form('product_code'), _form('customer_name'),
                 _form('contact_name'), _form('demand_type'), priority, _form('description'),
                 _form('acceptance'), _form('remark'), proposer,
                 _form('raised_at', _today()), _form('expected_date'), mode, confirmer, '', '', '', '',
                 _form('lead_group'), _form('dev_group'), _form('complete_date'), '',
                 _form('level'), _form('level_source', '登记时初判'), STATUS_NEW, _me(), _now(), _now()))
            oid = cur.lastrowid
            db.commit()
            try:
                from paste_images import bind_form as _paste_bind
                _paste_bind(request.form, 'demand', oid, ['description'])
            except Exception:
                pass
        except Exception:
            db.rollback()
            raise
        _tl(oid, '登记', '创建需求「%s」，优先级 %s' % (title, _form('priority', '中')))
        if bug_context and bug_no:
            _tl(oid, '关联缺陷', '由缺陷 %s 转需求' % bug_no)
        log_operation('demand_order', 'register', '需求登记 #%s %s' % (oid, title), operator=_my_name())
        _wf('demand_order.registered', business_key='D%d' % oid, title=title, record_id=oid,
            context={'title': title, 'priority': _form('priority', '中'), 'source': _form('source'),
                     'product_code': _form('product_code'), 'demand_type': _form('demand_type'),
                     'source_ref': source_ref})
        if bug_context and bug_no:
            # v17.9.40.0：转需求即视为“问题已转成排期项”，缺陷自动关闭并标原因，不再两条线同时挂着
            try:
                from plugins.dept_testing import qt_db as _QT
                closed = _QT.close_by_bug_no(bug_no, '转需求', '已转为需求 %s' % demand_no,
                                             actor=_me(), actor_name=_my_name(),
                                             resolution_code='转需求')
            except Exception:
                closed = False
            flash('需求已登记，等待评审；已关联缺陷 %s%s'
                  % (bug_no, '，该缺陷已自动关闭（原因：转出·转需求）' if closed else ''), 'success')
        else:
            flash('需求已登记，等待评审', 'success')
        return redirect(url_for('demand_order.detail', order_id=oid, tab='overview'))
    bug_no = (request.args.get('bug') or '').strip()
    bug_context = _bug_context(bug_no) if bug_no else None
    linked_demands = _linked_demands_for_bug(bug_no) if bug_context else []
    data = _bug_demand_data(bug_context) if bug_context else {}
    return _render_new_form(data, bug_context, linked_demands)


def _test_info(order_id):
    """读取部门测试最近一条需求结论（跨插件只读，表不存在时返回 None）。"""
    try:
        db = get_plugin_db('dept_testing')
        tm_expr = _test_manager_expr(db)
        r = db.execute(
            "SELECT i.result, i.note, i.tested_by, i.tested_at, b.id AS batch_id, "
            "b.batch_no, b.status AS batch_status, b.conclusion AS batch_conclusion, "
            "%s "
            "FROM dt_items i JOIN dt_batches b ON b.id=i.batch_id "
            "WHERE i.order_id=? ORDER BY i.id DESC LIMIT 1" % tm_expr, (order_id,)).fetchone()
        return dict(r) if r else None
    except Exception:
        return None


def _wbs_loop_info(row):
    """汇总本需求的 WBS 交付任务：项目、负责人、进展、是否全部完成。

    v17.11.6.0：一页里被 KPI/卡片/按钮各调一次，按需求编号在请求内缓存。
    """
    try:
        oid = int(row['id'])
    except Exception:
        oid = 0
    if not oid:
        return _wbs_loop_info_raw(row)
    return dict(_req_memo(('wbs_loop', oid), lambda: _wbs_loop_info_raw(row)))


def _wbs_loop_info_raw(row):
    info = {'tasks': [], 'work': [], 'has_tasks': False, 'has_work': False,
            'project_id': 0, 'project_name': '', 'owners': '', 'owner_names': [],
            'done_count': 0, 'pending_count': 0, 'cancel_count': 0, 'progress': 0,
            'all_done': False, 'overdue': 0, 'today': date.today().isoformat()}
    no = (row['no'] or '').strip()
    if not no:
        return info
    con = None
    try:
        con = _main_db()
        rows = con.execute(
            "SELECT t.*, p.name AS project_name FROM wbs_tasks t "
            "LEFT JOIN wbs_projects p ON p.id=t.project_id "
            "WHERE TRIM(t.demand_no)=? ORDER BY t.project_id, t.wbs_code, t.id", (no,)).fetchall()
    except Exception:
        rows = []
    finally:
        try:
            if con is not None:
                con.close()
        except Exception:
            pass
    tasks = []
    for r in rows:
        d = dict(r)
        code = (d.get('wbs_code') or '').strip()
        d['wbs_code'] = code
        d['status'] = (d.get('status') or '未开始').strip()
        d['owner_name'] = _display_name(d.get('owner')) or '未指定'
        try:
            d['progress'] = max(0, min(100, int(d.get('progress') or 0)))
        except Exception:
            d['progress'] = 0
        d['task_type'] = (d.get('task_type') or '').strip()
        d['project_name'] = (d.get('project_name') or '').strip()
        d['is_child'] = bool(d.get('parent_id')) or ('.' in code)
        d['is_overdue'] = bool(d.get('plan_end') and d.get('plan_end') < info['today']
                              and d['status'] not in ('已完成', '已取消'))
        tasks.append(d)
    work = [t for t in tasks if t['is_child']] or tasks
    owners = []
    for t in tasks:
        if t.get('owner') and t['owner_name'] not in owners:
            owners.append(t['owner_name'])
    pending = [t for t in work if t['status'] not in ('已完成', '已取消')]
    done = [t for t in work if t['status'] == '已完成']
    info.update({
        'tasks': tasks, 'work': work, 'has_tasks': bool(tasks), 'has_work': bool(work),
        'project_id': next((t['project_id'] for t in tasks if t.get('project_id')), 0),
        'project_name': next((t['project_name'] for t in tasks if t.get('project_name')), ''),
        'owners': ' / '.join(owners) if owners else '未指定',
        'owner_names': owners,
        'done_count': len(done), 'pending_count': len(pending),
        'cancel_count': sum(1 for t in work if t['status'] == '已取消'),
        'progress': round(sum(t['progress'] for t in work) / len(work)) if work else 0,
        'all_done': bool(work) and not pending,
        'overdue': sum(1 for t in work if t['is_overdue']),
    })
    return info


def _version_loop_info(row):
    """汇总版本规划：是否纳入、纳入哪个版本、版本状态、发布状态。"""
    try:
        oid = int(row['id'])
    except Exception:
        oid = 0
    if not oid:
        return _version_loop_info_raw(row)
    return dict(_req_memo(('version_loop', oid), lambda: _version_loop_info_raw(row)))


def _version_loop_info_raw(row):
    info = {'included': False, 'missing_version': False, 'version_no': '', 'product_code': '',
            'status': '', 'released': False, 'release_status': '', 'owner': '',
            'pool_state': '', 'pool_note': '', 'pool_by': '', 'freeze_date': '',
            'test_date': '', 'release_date': '', 'summary': '未纳入版本'}
    version_no = (row['version_no'] or '').strip()
    product_code = (row['version_product'] or '').strip()
    order_id = row['id']
    try:
        con = get_plugin_db('version_plan')
        if con is not None:
            pool = con.execute('SELECT state, note, decided_by FROM version_plan_pool WHERE order_id=?',
                               (order_id,)).fetchone()
            if pool:
                info['pool_state'] = (pool['state'] or '').strip()
                info['pool_note'] = (pool['note'] or '').strip()
                info['pool_by'] = _display_name(pool['decided_by']) or (pool['decided_by'] or '')
    except Exception:
        pass
    if not version_no:
        if info['pool_state']:
            info['summary'] = '未纳入 · 需求池%s' % info['pool_state']
        return info
    info['version_no'] = version_no
    info['product_code'] = product_code
    con = None
    try:
        con = get_plugin_db('version_plan')
        if con is None:
            return info
        v = con.execute(
            "SELECT * FROM version_plan_versions WHERE version_no=? "
            "AND (?='' OR product_code=?) ORDER BY id DESC LIMIT 1",
            (version_no, product_code, product_code)).fetchone()
        if not v:
            info['missing_version'] = True
            info['summary'] = '版本记录缺失'
            return info
        info['included'] = True
        info['product_code'] = (v['product_code'] or product_code or '').strip()
        info['status'] = (v['status'] or '规划中').strip()
        info['released'] = info['status'] in ('已发布', '已归档')
        info['freeze_date'] = (v['freeze_date'] or '').strip()
        info['test_date'] = (v['test_date'] or '').strip()
        info['release_date'] = (v['release_date'] or '').strip()
        rel = con.execute(
            'SELECT status, content FROM version_plan_releases WHERE version_no=? AND product_code=?',
            (info['version_no'], info['product_code'])).fetchone()
        if rel:
            info['release_status'] = (rel['status'] or '').strip()
        label = info['status']
        if info['released']:
            label = '已发布'
        elif info['release_status']:
            label = '%s / 发布评审%s' % (info['status'], info['release_status'])
        info['summary'] = '已纳入 %s · %s' % (info['version_no'], label)
        try:
            prod = con.execute('SELECT owner FROM version_plan_products WHERE code=?',
                               (info['product_code'],)).fetchone()
            if prod and prod['owner']:
                info['owner'] = _display_name(prod['owner']) or prod['owner']
        except Exception:
            pass
    except Exception:
        pass
    finally:
        try:
            if con is not None:
                con.close()
        except Exception:
            pass
    return info


def _quality_loop_info(row):
    """汇总部门测试：本需求条目、对应版本批次、结论、测试负责人。

    v17.11.6.0：按需求编号在请求内缓存，避免同一页重复拉 dt_items/dt_batches。
    """
    try:
        oid = int(row['id'])
    except Exception:
        oid = 0
    if not oid:
        return _quality_loop_info_raw(row)
    return dict(_req_memo(('quality', oid), lambda: _quality_loop_info_raw(row)))


def _quality_loop_info_raw(row):
    info = {'items': [], 'batches': [], 'has_item': False, 'latest': None,
            'result': '', 'passed': False, 'failed': False, 'note': '',
            'tested_by': '', 'tested_at': '', 'batch_id': 0, 'batch_no': '',
            'batch_status': '', 'batch_conclusion': '', 'conclusion': '',
            'total': 0, 'passed_n': 0, 'failed_n': 0, 'blocked_n': 0, 'owner': '', 'test_manager': '',
            'conditional': False, 'summary': '未进入部门测试', 'version_no': (row['version_no'] or '').strip(),
            'product_code': (row['version_product'] or '').strip()}
    order_id = row['id']
    con = None
    try:
        con = get_plugin_db('dept_testing')
        if con is None:
            return info
        tm_expr = _test_manager_expr(con)
        items = con.execute(
            "SELECT i.*, b.id AS batch_id, b.batch_no, b.status AS batch_status, "
            "b.conclusion AS batch_conclusion, b.version_no AS batch_version, "
            "b.product_code AS batch_product, b.total, b.passed AS b_passed, "
            "b.failed AS b_failed, b.blocked AS b_blocked, b.created_by, b.completed_by, "
            "%s "
            "FROM dt_items i JOIN dt_batches b ON b.id=i.batch_id "
            "WHERE i.order_id=? ORDER BY i.id DESC" % tm_expr, (order_id,)).fetchall()
        info['items'] = [dict(x) for x in items]
        if info['version_no']:
            # 同一版本内会有补测、发布后回归等迭代（5.0.0-R2 / 5.0.0-REG）。
            # 只看批次自身的 version_no 精确相等，会永远停在首轮「不通过」，
            # 让已验收关闭的需求在确认页继续显示失败结论。按基础版本匹配全部迭代。
            def _same_base(v):
                v = (v or '').strip()
                base = v.split('-')[0]
                return base == info['version_no']
            matched = [x for x in info['items']
                       if _same_base(x.get('version_no') or x.get('batch_version') or '')]
            info['items'] = matched
        batches = []
        if info['version_no']:
            batches = con.execute(
                "SELECT * FROM dt_batches WHERE version_no=? AND (?='' OR product_code=?) "
                "ORDER BY id DESC LIMIT 5",
                (info['version_no'], info['product_code'], info['product_code'])).fetchall()
        if not batches and info['items']:
            seen = set()
            for it in info['items']:
                if it['batch_id'] in seen:
                    continue
                seen.add(it['batch_id'])
                b = con.execute('SELECT * FROM dt_batches WHERE id=?', (it['batch_id'],)).fetchone()
                if b:
                    batches.append(b)
        info['batches'] = [dict(x) for x in batches]
    except Exception:
        return info
    finally:
        try:
            if con is not None:
                con.close()
        except Exception:
            pass
    if info['items']:
        latest = info['items'][0]
        info['latest'] = latest
        info['has_item'] = True
        info['result'] = (latest.get('result') or '待测试').strip()
        batch_conclusion = (latest.get('batch_conclusion') or '').strip()
        info['passed'] = info['result'] == '通过' or batch_conclusion in ('通过', '有条件通过')
        info['conditional'] = batch_conclusion == '有条件通过'
        info['failed'] = info['result'] in ('不通过', '未通过', '阻塞')
        info['note'] = (latest.get('note') or '').strip()
        info['tested_by'] = _display_name(latest.get('tested_by')) or (latest.get('tested_by') or '')
        info['test_manager'] = _display_name(latest.get('test_manager')) or (latest.get('test_manager') or '')
        info['tested_at'] = latest.get('tested_at') or ''
        info['batch_id'] = latest.get('batch_id') or 0
        info['batch_no'] = (latest.get('batch_no') or '').strip()
        info['batch_status'] = (latest.get('batch_status') or '').strip()
        info['batch_conclusion'] = (latest.get('batch_conclusion') or '').strip()
        info['conclusion'] = info['batch_conclusion'] or info['note']
        try:
            info['total'] = int(latest.get('total') or 0)
            info['passed_n'] = int(latest.get('b_passed') or 0)
            info['failed_n'] = int(latest.get('b_failed') or 0)
            info['blocked_n'] = int(latest.get('b_blocked') or 0)
        except Exception:
            pass
        # 测试负责人优先看实际执行人，其次看转测单指定的测试经理；
        # 批次完成人/创建人只代表“谁点了完成”，不能冒充测试负责人。
        info['owner'] = info['tested_by'] or info['test_manager']
        info['summary'] = '%s · 本需求%s' % (info['batch_no'] or '测试批次', info['result'])
    elif info['batches']:
        b = info['batches'][0]
        info['batch_status'] = (b.get('status') or '').strip()
        info['batch_no'] = (b.get('batch_no') or '').strip()
        info['batch_id'] = b.get('id') or 0
        info['batch_conclusion'] = (b.get('conclusion') or '').strip()
        info['owner'] = _display_name(b.get('test_manager')) or ''
        info['summary'] = '%s · 批次%s（无本需求条目）' % (info['batch_no'] or '测试批次', info['batch_status'] or '未知')
    return info


def _loop_info(row):
    """把版本、WBS、部门测试合成闭环判定，供新确认页一次渲染。

    v17.11.6.0：一页里会被 KPI/卡片/按钮渲染各调一次，按需求编号缓存本请求的结果。
    """
    try:
        oid = int(row['id'])
    except Exception:
        oid = 0
    if not oid:
        return _loop_info_raw(row)
    return dict(_req_memo(('loop_info', oid), lambda: _loop_info_raw(row)))


def _loop_info_raw(row):
    v = _version_loop_info(row)
    w = _wbs_loop_info(row)
    q = _quality_loop_info(row)
    blockers = []
    warnings = []
    if not w['has_work']:
        blockers.append('WBS 还没有对应开发任务')
    elif not w['all_done']:
        blockers.append('WBS 还有 %d 项未完成' % w['pending_count'])
    if not q['has_item']:
        blockers.append('部门测试还没有本需求记录')
    elif not q['passed']:
        blockers.append('部门测试结论为「%s」' % (q['result'] or '待测试'))
    elif q.get('conditional'):
        warnings.append('部门测试为「有条件通过」，产品负责人必须明确接受或拒绝风险')
    if v['missing_version']:
        blockers.append('所属版本 %s 在版本规划中查不到记录' % v['version_no'])
    elif v['included'] and not v['released']:
        warnings.append('所属版本 %s 还没发布' % v['version_no'])
    if not v['included'] and not v['missing_version']:
        warnings.append('本条需求没有关联正式版本')
    confirm_ready = w['all_done'] and q['passed']
    close_ready = confirm_ready and (not v['included'] or v['released'])
    if row['status'] in (STATUS_CLOSED, '已发布'):
        badge, tone = '已闭环', 'ok'
    elif close_ready:
        badge, tone = '可闭环', 'ok'
    elif confirm_ready and v['included'] and not v['released']:
        badge, tone = '待版本发布', 'wait'
    else:
        badge, tone = '待补齐', 'warn'
    return {'version': v, 'wbs': w, 'quality': q, 'blockers': blockers,
            'warnings': warnings, 'confirm_ready': confirm_ready,
            'close_ready': close_ready, 'badge': badge, 'tone': tone,
            'blocker_text': '；'.join(blockers)}


def _can_loop_confirm(row):
    if row['status'] in (STATUS_CLOSED, '已发布'):
        return False
    me = _me()
    return (_is_admin() or _same_user(me, row['proposer']) or
            _same_user(me, row['confirmer']) or _same_user(me, row['owner']))


@blueprint.route('/by-no/<path:no>')
def detail_by_no(no):
    """按需求单号跳详情，供 WBS/工作台等外部插件反向链接。"""
    _ensure_tables()
    row = get_db().execute('SELECT id FROM %s WHERE no=?' % _t(L_ORDERS), (no,)).fetchone()
    if not row:
        abort(404)
    return redirect(url_for('demand_order.detail', order_id=row['id'],
                            return_to=request.args.get('return_to', '')))


def _safe_return_to(raw):
    """只允许回站内业务页面，避免开放重定向。

    v17.8.30.0：原先只放行 /version_plan/，导致从需求列表点进详情后，
    return_to 被丢掉，返回时筛选条件和分页全部重置。这里按“已知业务前缀”
    放行，仍然拒绝 //、反斜杠、换行和 .. 路径穿越。
    """
    raw = (raw or '').strip()
    allowed = (
        '/version_plan/', '/version_plan',
        '/demand_orders/', '/demand_orders',
        '/wbs/', '/wbs',
        '/dept_testing/', '/dept_testing',
    )
    if not raw.startswith('/') or not any(raw.startswith(p) for p in allowed):
        return ''
    if raw.startswith('//') or '\\' in raw or '\n' in raw or '\r' in raw:
        return ''
    p = urlsplit(raw)
    if p.scheme or p.netloc:
        return ''
    decoded_path = unquote(p.path)
    if '..' in decoded_path.split('/'):
        return ''
    if not any(decoded_path == pfx.rstrip('/') or decoded_path.startswith(pfx) for pfx in allowed):
        return ''
    return urlunparse(('', '', p.path, '', p.query, ''))


def _append_query(back, key, value):
    """在站内返回地址后追加参数，保留原筛选/分页/锚点。"""
    p = urlsplit(back)
    q = parse_qs(p.query, keep_blank_values=True)
    q[key] = [str(value)]
    return urlunparse(('', '', p.path, '', urlencode(q, doseq=True), p.fragment))


def _return_context(raw, highlight_id=None):
    raw = (raw or '').strip()
    # 兜底：老链接或外部入口没带 return_to 时，用来源页恢复筛选；
    # 但来源是本详情页（刷新/页签）时不采用，避免“返回自己”。
    if not raw and request.referrer:
        ref = urlsplit(request.referrer)
        if ref.netloc == request.host:
            cand = ref.path + ('?' + ref.query if ref.query else '')
            if not re.match(r'^/demand_orders/(?:\d+|by-no/|detail)', cand):
                raw = cand
    back = _safe_return_to(raw)
    if not back:
        return {'back_url': url_for('demand_order.index'), 'back_label': '← 返回需求工单',
                'back_breadcrumb': '需求工单'}
    path = urlsplit(back).path
    list_paths = ('/demand_orders', '/demand_orders/my', '/demand_orders/overview', '/demand_orders/overview_v2')
    # 回到列表时把刚看的那条带上 hl，由列表页滚动定位并闪烁提示；筛选串原样保留
    if highlight_id and (path.rstrip('/') in list_paths
                         or path.startswith('/version_plan/pool')
                         or path.startswith('/dept_testing')):
        back = _append_query(back, 'hl', highlight_id)
    if path.startswith('/demand_orders'):
        q = parse_qs(urlsplit(back).query, keep_blank_values=True)
        has_filter = any(k for k in q if k != 'hl')
        if path.rstrip('/') == '/demand_orders/my':
            label, crumb = '← 返回我的需求', '需求工单 / 我的需求'
        elif path.rstrip('/') in ('/demand_orders/overview', '/demand_orders/overview_v2'):
            label, crumb = '← 返回需求总览', '需求工单 / 需求总览'
        elif has_filter:
            label, crumb = '← 返回筛选结果', '需求工单 / 筛选结果'
        else:
            label, crumb = '← 返回需求工单', '需求工单'
        return {'back_url': back, 'back_label': label, 'back_breadcrumb': crumb}
    if path.startswith('/wbs'):
        month = (parse_qs(urlsplit(back).query).get('month') or [''])[0]
        label = '← 返回 WBS 项目 · %s' % month if month else '← 返回 WBS 项目'
        return {'back_url': back, 'back_label': label,
                'back_breadcrumb': '计划管理 / WBS 项目' + (' / ' + month if month else '')}
    if path.startswith('/dept_testing'):
        has_filter = any(k for k in parse_qs(urlsplit(back).query, keep_blank_values=True) if k != 'hl')
        return {'back_url': back,
                'back_label': '← 返回部门测试 · 筛选结果' if has_filter else '← 返回部门测试',
                'back_breadcrumb': '部门测试管理' + (' / 筛选结果' if has_filter else '')}
    if path.startswith('/version_plan/pool'):
        state = (parse_qs(urlsplit(back).query).get('state') or ['需求池'])[0] or '需求池'
        return {'back_url': back, 'back_label': '← 返回需求池 · %s' % state,
                'back_breadcrumb': '版本规划管理 / 需求池 / %s' % state}
    if path.startswith('/version_plan/versions/'):
        parts = [x for x in path.strip('/').split('/') if x]
        no = parts[2] if len(parts) >= 3 else ''
        return {'back_url': back, 'back_label': '← 返回版本 %s' % no,
                'back_breadcrumb': '版本规划管理 / 版本 %s' % no}
    return {'back_url': back, 'back_label': '← 返回版本规划',
            'back_breadcrumb': '版本规划管理'}


def _linked_defects(row):
    """需求侧只读展示关联缺陷：编号存在 source_ref，缺陷正文仍留在部门测试。"""
    tokens = [x.strip() for x in (row['source_ref'] or '').replace('，', ',').split(',') if x.strip()]
    bug_nos = [x for x in tokens if re.match(r'^BUG-[A-Za-z0-9\-]+$', x)]
    if not bug_nos:
        return []
    con = None
    try:
        con = get_plugin_db('dept_testing')
        marks = ','.join('?' * len(bug_nos))
        rows = con.execute(
            'SELECT id, campaign_id, bug_no, description, status, severity, assignee, created_at '
            'FROM qt_defects WHERE bug_no IN (%s) ORDER BY id DESC' % marks, tuple(bug_nos)).fetchall()
        ordered = {r['bug_no']: dict(r) for r in rows}
        return [ordered[x] for x in bug_nos if x in ordered]
    except Exception:
        return []
    finally:
        try:
            if con is not None:
                con.close()
        except Exception:
            pass


@blueprint.route('/<int:order_id>')
def detail(order_id):
    _ensure_tables()
    row = _get(order_id)
    if not _can_view(row):
        abort(403)
    _ensure_legacy_steps(row)
    default_tab = {
        '待评审': 'overview', '待方案': 'scheme', STATUS_TEST_PLAN: 'test_design', '方案已定': 'scheme',
        '交付中': 'confirm', '待验收确认': 'confirm', '验收通过': 'confirm',
        '已发布': 'records', STATUS_HOLD: 'overview', STATUS_CLOSED: 'overview',
    }.get(row['status'], 'overview')
    tab = (request.args.get('tab') or default_tab).strip()
    me = _me()
    # 产品验收与关单分开：产品负责人验收风险，版本发布评审通过后系统自动关闭。
    can_accept = _can_accept_order(row)
    if tab in ('dev', 'build', 'delivery'):
        tab = 'confirm'
    if tab not in ('overview', 'scheme', 'test_design', 'confirm', 'records'):
        tab = default_tab
    scheme = _current_scheme(order_id)
    pending = _pending_step(order_id)
    timeline = _timeline(order_id)
    loop = _loop_info(row) if tab == 'confirm' else None
    node = _workflow_node(dict(row), _workflow_maps())
    can_loop = _can_loop_confirm(row)
    can_edit_role = _can_edit(row)
    can_edit_basic = _can_basic_edit(row)
    scheme_role_ok = _can_scheme_role(row)
    scheme_editable = _can_scheme_edit(row)
    scheme_locked = _scheme_is_locked(row)
    scheme_unlock = _unlock_view(order_id, 'scheme')
    test_unlock = _unlock_view(order_id, 'test_plan')
    test_design_editable = _can_test_design_edit(row)
    test_locked = bool((row['test_plan_locked_at'] or '').strip())
    current_test_owner = ((scheme['test_plan_owner'] if scheme else '') or row['test_plan_owner'] or '').strip()
    current_test_participants = ((scheme['test_plan_participants'] if scheme else '')
                                 or row['test_plan_participants'] or '').strip()
    current_test_output_date = ((scheme['test_plan_output_date'] if scheme else '')
                                or row['test_plan_output_date'] or '').strip()
    current_test_plan_note = ((scheme['test_plan_note'] if scheme else '')
                              or (row['test_plan_note'] if 'test_plan_note' in row.keys() else '')
                              or '').strip()
    # v17.9.23.0：一人多岗，测试方案确认人允许与方案制定人、提出人、登记人重复，不再过滤候选人。
    assignable_users = list(_users())
    # 方案已固定后不再展示新增/编辑用例窗口；只有管理员批准的限时解除窗口才重新开放。
    test_design_form_editable = bool(test_design_editable and (not test_locked or test_unlock.get('grant') or _is_admin()))
    test_cases = test_design.cases_for(dict(row))
    test_summary = test_design.summary_for(dict(row))
    edit_case_id = int(request.args.get('edit_case') or 0) if test_design_form_editable else 0
    edit_case = next((c for c in test_cases if int(c['id']) == edit_case_id), None)
    baseline_keyword = (request.args.get('baseline_q') or '').strip()
    baseline_type = (request.args.get('baseline_type') or '').strip()
    baseline_env = (request.args.get('baseline_env') or '').strip()
    try:
        baseline_page = max(1, int(request.args.get('baseline_page') or 1))
    except (TypeError, ValueError):
        baseline_page = 1
    baseline_per = 4  # v17.9.53.2：每页只列 4 条，页面不再被长列表撑长
    baseline_total = test_assets.Q.library_case_stats(
        keyword=baseline_keyword, case_type=baseline_type, test_env=baseline_env,
        include_disabled=False)['total']
    baseline_pages = max(1, (baseline_total + baseline_per - 1) // baseline_per)
    baseline_page = min(baseline_page, baseline_pages)
    baseline_list = test_assets.Q.library_cases(
        keyword=baseline_keyword, case_type=baseline_type, test_env=baseline_env,
        include_disabled=False, limit=baseline_per,
        offset=(baseline_page - 1) * baseline_per)
    # v17.11.4.9：用例库里已引用过的行就地标「已引用」，不用整页刷新也能看出刚引过哪条。
    try:
        _cited_req = test_design.requirement_for(dict(row))
        _cited_ids = test_design.linked_case_ids(int(_cited_req['id'])) if _cited_req else set()
    except Exception:
        _cited_ids = set()
    for _b in baseline_list:
        try:
            _b['is_cited'] = int(_b.get('id') or 0) in _cited_ids
        except Exception:
            _b['is_cited'] = False
    can_review = _can_review(row)
    # “报缺陷”默认只给直接参与测试/研发的人；管理者、提出人折叠到“更多操作”，减少误触。
    def _assigned_to_me(*values):
        me_name = _me()
        for raw in values:
            for token in re.split(r'[,，、;；/]', raw or ''):
                if _same_user(me_name, token.strip()):
                    return True
        return False
    can_report_defect = bool(not _is_admin() and _assigned_to_me(
        row['dev_owner'], row['test_plan_owner'], row['test_plan_participants']))
    confirmer_raw = (row['confirmer'] or '').strip()
    effective_confirmer = confirmer_raw or (row['owner'] or '').strip()
    reviewer_label = _display_name(effective_confirmer) or '未指定确认人'
    admin_override_review = bool(_is_admin() and row['status'] == STATUS_NEW
                                 and effective_confirmer and not _same_user(_me(), effective_confirmer))
    review_blocked_reason = ''
    if row['status'] == STATUS_NEW and not can_review and not effective_confirmer:
        review_blocked_reason = '未指定需求确认人，无法评审'
    transfer_users = [u for u in _users()
                      if not _same_user(u['username'], effective_confirmer)]
    back_ctx = _return_context(request.args.get('return_to'), highlight_id=row['id'])
    _one_maps = _workflow_maps(demand_nos=[(row['no'] or '').strip()] if (row['no'] or '').strip() else [],
                               order_ids=[int(order_id)])
    plan_meta = _plan_meta(dict(row), _version_status_lookup(),
                           wbs_info=_one_maps[0].get((row['no'] or '').strip()))
    wbs_ev = _wbs_evidence(row)
    closed_now = row['status'] == STATUS_CLOSED
    close_log = next((t for t in reversed(timeline or [])
                      if (t['action'] or '').strip() in ('结项：完成', '结项：取消')), None)
    can_close = _can_close(row)
    # 状态展示与节点口径统一：WBS 干完了就不再挂“待排版本”，否则用户会一直以为还得去排版本。
    _node_key = ((_one_maps[2] or {}).get(int(order_id)) or {}).get('key') if len(_one_maps) > 2 else ''
    _node_key = _node_key or ((plan_meta or {}).get('node_key') or '')
    status_label_cn = STATUS_LABELS.get(row['status'], row['status'])
    if not closed_now and row['status'] == '方案已定' and wbs_ev.get('total'):
        status_label_cn = '待结项' if not wbs_ev.get('pending') else 'WBS 交付中'
    return render_template('do_detail.html', row=row, tab=tab, default_tab=default_tab, scheme=scheme,
                           wbs_evidence=wbs_ev, can_close=can_close, status_label_cn=status_label_cn,
                           can_reopen=bool(closed_now and _is_admin()),
                           close_log=close_log,
                           close_type_value=close_type_of(dict(row)),
                           close_type_label=CLOSE_TYPE_LABELS.get(close_type_of(dict(row)), ''),
                           close_type_labels=CLOSE_TYPE_LABELS,
                           close_forced=bool(int(row['close_force'] or 0)) if 'close_force' in row.keys() else False,
                           timeline=timeline, can_edit=can_edit_basic, can_edit_role=can_edit_role,
                           edit_status_locked=bool(can_edit_role and not can_edit_basic),
                           can_review=can_review, can_report_defect=can_report_defect,
                           can_transfer=_can_transfer(row),
                           admin_override_review=admin_override_review,
                           reviewer_label=reviewer_label, review_blocked_reason=review_blocked_reason,
                           transfer_users=transfer_users,
                           can_scheme_edit=scheme_editable,
                           can_scheme_transfer=bool(scheme_editable and not scheme_locked),
                           can_test_transfer=bool(row['status'] == STATUS_TEST_PLAN and not test_locked
                                                  and (_is_admin() or _same_user(me, row['test_plan_owner']))),
                           scheme_role_ok=scheme_role_ok,
                           scheme_status_locked=bool(scheme_role_ok and not scheme_editable),
                           scheme_locked=scheme_locked, scheme_unlock=scheme_unlock,
                           test_unlock=test_unlock, test_locked=test_locked,
                           current_test_owner=current_test_owner,
                           current_test_participants=current_test_participants,
                           current_test_output_date=current_test_output_date,
                           assignable_users=assignable_users,
                           scheme_files=_scheme_files(order_id),
                           test_plan_text=current_test_plan_note,
                           test_plan_files=_test_plan_files(order_id),
                           can_test_design_edit=test_design_editable,
                           test_design_form_editable=test_design_form_editable,
                           test_design_admin_override=bool(_is_admin() and test_locked and (row['status'] == STATUS_CLOSED or test_locked)),
                           test_design_role_ok=_can_test_design_role(row),
                           test_cases=test_cases, test_summary=test_summary,
                           baseline_cases=baseline_list, baseline_keyword=baseline_keyword, baseline_total=baseline_total,
                           baseline_pages=baseline_pages, baseline_page=baseline_page,
                           baseline_type=baseline_type, baseline_env=baseline_env,
                           edit_case=edit_case, edit_case_id=edit_case_id,
                           test_case_types=test_assets.Q.case_type_options(),
                           test_envs=test_assets.Q.test_env_options(),
                           test_priorities=TEST_CASE_PRIORITIES,
                           confirmer_logs=[t for t in timeline if t['action'] == '转交需求确认人'],
                           next_action=NEXT_ACTION.get(row['status']), ADVANCE=ADVANCE,
                           LEVELS=LEVELS, LEVEL_MAP=LEVEL_MAP, PRIORITIES=PRIORITIES,
                           SOURCES=SOURCES, DEMAND_TYPES=DEMAND_TYPES, REVIEW_MODES=REVIEW_MODES,
                           REVIEW_MODE_MAP=REVIEW_MODE_MAP, users=_users(), is_admin=_is_admin(),
                           is_platform_admin=_is_platform_admin(),
                           STATUS_CLOSED=STATUS_CLOSED, STATUS_HOLD=STATUS_HOLD,
                           STATUS_LABELS=STATUS_LABELS, today=_today(), current_node=node,
                           linked_defects=_linked_defects(row),
                           transfer=_transfer_of(order_id), qt_base=QT_BASE_URL, test_info=_test_info(order_id),
                           steps=_step_records(order_id), pending_step=pending,
                           step_status_labels=STEP_STATUS_LABELS, step_action_labels=STEP_ACTION_LABELS,
                           step_payload_labels=STEP_PAYLOAD_LABELS,
                           suggested_approver=_suggest_approver(row), me_username=_me(),
                           approver_users=[u for u in _users() if not _same_user(u['username'], _me())],
                           products=_product_options(),
                           close_source_labels=CLOSE_SOURCE_LABELS,
                           loop=loop, can_loop=_can_loop_confirm(row),
                           can_accept=can_accept,
                           urge_logs=[t for t in timeline if t['action'] == '催办'],
                           back_url=back_ctx['back_url'], back_label=back_ctx['back_label'],
                           back_breadcrumb=back_ctx['back_breadcrumb'],
                           plan_meta=plan_meta, plan_bucket_tags=PLAN_BUCKET_TAG)


@blueprint.route('/<int:order_id>/admin-delete', methods=['POST'])
def admin_delete(order_id):
    """平台管理员删除错误登记的需求。

    只允许在需求没有进入版本规划、WBS 和测试任务时删除；已经产生下游事实的工单
    应走关闭/退回，不能靠硬删除抹掉历史。
    """
    _ensure_tables()
    if not _is_platform_admin():
        flash('只有平台管理员可以删除需求工单', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))
    row = _get(order_id)
    if not row:
        flash('需求工单不存在或已删除', 'error')
        return redirect(url_for('demand_order.index'))

    blockers = []
    if (row['version_no'] or '').strip():
        blockers.append('已纳入版本 %s' % (row['version_no'] or ''))
    wbs_id = int(row['wbs_project_id'] or 0)
    if wbs_id:
        try:
            wcon = get_plugin_db('wbs')
            if wcon.execute('SELECT 1 FROM wbs_projects WHERE id=?', (wbs_id,)).fetchone():
                blockers.append('已有 WBS 项目 #%s' % wbs_id)
        except Exception:
            blockers.append('已有 WBS 项目 #%s' % wbs_id)
    try:
        from plugins.dept_testing import qt_db as Q
        Q.ensure()
        no = (row['no'] or '').strip()
        task_refs = Q.scalar(
            'SELECT COUNT(*) FROM %s WHERE campaign_id>0 AND (demand_id=? OR '
            '(?<>"" AND COALESCE(demand_no,"")=?))' % Q.t('qt_requirements'),
            (order_id, no, no))
        if task_refs:
            blockers.append('%d 个测试任务仍引用该需求' % task_refs)
    except Exception:
        blockers.append('无法核对测试任务引用，已阻止删除')
    if blockers:
        flash('不能删除：%s。请先撤销版本/WBS/测试任务，或改为关闭工单。' % '；'.join(blockers), 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))

    db = get_db()
    qcon = None
    demand_committed = False
    try:
        from plugins.dept_testing import qt_db as Q
        Q.ensure()
        qcon = Q.db()
        no = (row['no'] or '').strip()
        req_rows = qcon.execute(
            'SELECT id FROM %s WHERE campaign_id=0 AND (demand_id=? OR '
            '(?<>"" AND COALESCE(demand_no,"")=?))' % Q.t('qt_requirements'),
            (order_id, no, no)).fetchall()
        req_ids = [int(x[0]) for x in req_rows]
        case_ids = []
        if req_ids:
            marks = ','.join('?' * len(req_ids))
            case_rows = qcon.execute(
                'SELECT id FROM %s WHERE campaign_id=0 AND requirement_id IN (%s)'
                % (Q.t('qt_cases'), marks), tuple(req_ids)).fetchall()
            case_ids = [int(x[0]) for x in case_rows]
        if case_ids:
            cmarks = ','.join('?' * len(case_ids))
            qcon.execute('DELETE FROM %s WHERE case_id IN (%s)' % (Q.t('qt_case_suite_items'), cmarks),
                         tuple(case_ids))
            for table in ('qt_case_reviewers', 'qt_case_review_logs'):
                qcon.execute('DELETE FROM %s WHERE case_id IN (%s)' % (Q.t(table), cmarks),
                             tuple(case_ids))
            qcon.execute('DELETE FROM %s WHERE case_id IN (%s)' % (Q.t('qt_req_case_links'), cmarks),
                         tuple(case_ids))
            qcon.execute('DELETE FROM %s WHERE id IN (%s)' % (Q.t('qt_cases'), cmarks),
                         tuple(case_ids))
        if req_ids:
            rmarks = ','.join('?' * len(req_ids))
            qcon.execute('DELETE FROM %s WHERE requirement_id IN (%s)' % (Q.t('qt_req_case_links'), rmarks),
                         tuple(req_ids))
            qcon.execute('DELETE FROM %s WHERE id IN (%s)' % (Q.t('qt_requirements'), rmarks),
                         tuple(req_ids))

        # 先把主库删除提交，再提交公共用例清理；主库失败时公共用例可整体回滚。
        db.execute('BEGIN IMMEDIATE')
        for table in (L_UNLOCK_GRANTS, L_FILES, L_STEPS, L_TRANSFERS, L_TIMELINE, L_SCHEMES):
            db.execute('DELETE FROM %s WHERE order_id=?' % _t(table), (order_id,))
        db.execute('DELETE FROM %s WHERE id=?' % _t(L_ORDERS), (order_id,))
        db.commit()
        demand_committed = True
        qcon.commit()

        try:
            pcon = get_plugin_db('version_plan')
            pcon.execute('DELETE FROM version_plan_pool WHERE order_id=?', (order_id,))
            pcon.commit()
        except Exception:
            pass
    except Exception as exc:
        try:
            db.rollback()
        except Exception:
            pass
        try:
            if qcon is not None:
                qcon.rollback()
        except Exception:
            pass
        if demand_committed:
            flash('需求工单已删除，但关联公共用例清理失败：%s。请到用例库检查并手工清理。' % exc, 'error')
            return redirect(url_for('demand_order.index'))
        flash('删除失败，数据未改动：%s' % exc, 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))

    try:
        folder = os.path.join(UPLOAD_ROOT, 'demand_order', str(order_id))
        if os.path.isdir(folder):
            shutil.rmtree(folder)
    except Exception:
        pass
    log_operation('demand_order', 'admin_delete',
                  '平台管理员删除需求 %s（%s）' % (row['no'] or ('#' + str(order_id)), row['title']),
                  operator=_my_name())
    flash('需求工单已删除，关联的方案、时间线、附件和测试方案用例已一并清理。', 'success')
    return redirect(url_for('demand_order.index'))


# ---------------------------------------------------------------- 编辑（分区块、分权限）
BASIC_FIELDS = ['title', 'source', 'product_code', 'customer_name', 'contact_name',
                'demand_type', 'priority', 'description', 'acceptance', 'remark', 'expected_date']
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
    if section == 'basic' and not _can_basic_edit(row):
        flash('方案已锁定，需求定义已冻结；如需修改请先提交「申请解除方案锁定」，管理员审批通过后再改', 'error')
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
    try:
        from paste_images import bind_form as _paste_bind
        _paste_bind(request.form, 'demand', order_id,
                    ['description', 'dev_plan', 'acceptance', 'test_plan_note'])
    except Exception:
        pass
    if changed:
        _tl(order_id, '修改', '；'.join(changed[:4]) + ('…' if len(changed) > 4 else ''))
    log_operation('demand_order', 'edit', '工单 #%s 修改 %s 区 %d 项' % (order_id, section, len(changed)),
                  operator=_my_name())
    # 已进入测试方案的需求，需求信息变更要回写到部门测试公共资产库，保持同一份数据。
    try:
        updated = dict(_get(order_id))
        if test_design.requirement_for(updated):
            test_design.sync_demand_requirement(updated)
    except Exception:
        pass
    flash('已保存', 'success')
    tab = {'basic': 'overview', 'owner': 'overview', 'dev': 'dev'}.get(section, 'overview')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='scheme'))


# ---------------------------------------------------------------- 确认人转交
@blueprint.route('/<int:order_id>/transfer_confirmer', methods=['POST'])
def transfer_confirmer(order_id):
    _ensure_tables()
    row = _get(order_id)
    if row['status'] != STATUS_NEW:
        flash('只有「待评审」的需求可以转交需求确认人', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))
    current = (row['confirmer'] or row['owner'] or '').strip()
    if not (_is_admin() or (_same_user(_me(), current))):
        flash('只有当前需求确认人或管理员可以转交', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))
    new_confirmer = _known_username(_form('new_confirmer'))
    note = _form('transfer_note')
    if not _form('new_confirmer'):
        flash('请填写转交后的需求确认人', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='overview'))
    if not new_confirmer:
        flash('转交对象不在人员档案中，请从下拉名单选择', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='overview'))
    if _same_user(new_confirmer, current):
        flash('转交对象不能是当前确认人', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='overview'))
    db = get_db()
    db.execute('UPDATE %s SET confirmer=?, updated_at=? WHERE id=?' % _t(L_ORDERS),
               (new_confirmer, _now(), order_id))
    db.commit()
    _tl(order_id, '转交需求确认人', '%s → %s%s' % (_display_name(current) or '未指定',
                                                   _display_name(new_confirmer),
                                                   ('；原因：' + note) if note else ''))
    log_operation('demand_order', 'transfer_confirmer',
                  '需求 #%s 确认人转交给 %s' % (order_id, new_confirmer), operator=_my_name())
    flash('已转交给 %s，等待其评审' % _display_name(new_confirmer), 'success')
    # 转交后原确认人可能已不在可见范围；若仍跳详情会得到 403，改为回需求列表保留成功提示。
    if _can_view(_get(order_id)):
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='overview'))
    return redirect(url_for('demand_order.index'))


# ---------------------------------------------------------------- 评审
@blueprint.route('/<int:order_id>/review', methods=['POST'])
def review(order_id):
    """单条评审：只做参数收集，落地逻辑与会议批量评审共用 _apply_review。"""
    _ensure_tables()
    row = _get(order_id)
    if not row:
        abort(404)
    ok, msg, extra = _apply_review(
        row,
        result=_form('result', 'pass'),
        note=_form('review_note'),
        priority=_form('priority', row['priority']),
        level=_form('level', row['level']),
        scheme_owner=_form('scheme_owner') or _form('owner') or (row['scheme_owner'] or ''),
        participants=_form('scheme_participants') or (row['scheme_participants'] or ''),
        plan_date=(_form('scheme_output_date') or (row['scheme_output_date'] or '')
                   or (row['expected_date'] or '')),
    )
    if not ok:
        flash(msg, 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id))
    if extra.get('result') == 'reject':
        flash('已驳回并关闭该需求', 'success')
        return redirect(url_for('demand_order.detail', order_id=order_id))
    flash('评审通过，已生成工单 %s，进入方案与验收标准' % extra.get('no'), 'success')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='scheme'))


def _review_batch_no():
    """会议评审批次号：R + 日期 + 当日序号。

    只用于散会后回看「这次会过了哪几条」，不参与任何状态判断；
    历史单据该字段为空，界面按「单独评审」展示，不当成缺失。
    """
    prefix = 'R%s-' % datetime.now().strftime('%Y%m%d')
    rows = get_db().execute('SELECT review_batch FROM %s WHERE review_batch LIKE ?' % _t(L_ORDERS),
                            (prefix + '%',)).fetchall()
    mx = 0
    for r in rows:
        tail = (r['review_batch'] or '')[len(prefix):]
        if tail.isdigit():
            mx = max(mx, int(tail))
    return '%s%d' % (prefix, mx + 1)


def _apply_review(row, result='pass', note='', priority=None, level=None, scheme_owner=None,
                  participants=None, plan_date=None, batch='', expect_updated_at='',
                  require_pending=False, strict_owner=False):
    """评审落地：单条评审与会议批量评审共用这一份实现。

    返回 (ok, msg, extra)。批量入口只换触发方式，任何一条校验都不放松：
    确认人权限、待评审状态、审批门禁、必填项、版本校验逐条判断。
    """
    order_id = int(row['id'])
    result = (result or 'pass').strip()
    if result not in ('pass', 'reject'):
        return False, '评审结论只能是「要做」或「不做」', {}
    if require_pending and (row['status'] or '') != STATUS_NEW:
        return False, '已不在待评审（当前：%s），可能已被他人评审' % (row['status'] or '—'), {}
    if not _can_review(row):
        return False, '你不是这张需求的确认人，需先转交或由管理员代评审', {}
    if row['status'] != STATUS_NEW and not _is_admin():
        return False, '只有「待评审」的需求可以评审，当前状态：%s' % row['status'], {}
    if expect_updated_at and (row['updated_at'] or '') != expect_updated_at:
        return False, '该条已被他人评审或改动，请刷新后重看', {}
    confirmer = (row['confirmer'] or row['owner'] or '').strip()
    admin_override = bool(_is_admin() and not _same_user(_me(), confirmer))
    # v17.9.23.0：允许一人多岗；自评不拦截，只把事实写进时间线。
    self_review = bool(
        confirmer and _same_user(_me(), confirmer)
        and (_same_user(_me(), row['proposer']) or _same_user(_me(), row['created_by'])))
    override_note = ''
    if admin_override:
        override_note = '；系统管理员代评审，原确认人 %s' % (_display_name(confirmer) or confirmer or '未指定')
    elif self_review:
        override_note = '；本人评审（一人多岗：登记/提出/确认为同一人，已留审计记录）'
    batch_note = ('；会议批量评审 %s' % batch) if batch else ''
    # 审批后台化：平台给「需求登记」配了审批时，评审必须等审批实例完成，不能绕过。
    allowed, reason, review_gate, _ = _wf_gate('demand_order.review', row, 'demand_order.registered')
    if not allowed:
        return False, '审批未完成：%s' % reason, {}
    priority = (priority if priority is not None else row['priority']) or row['priority']
    if priority not in PRIORITIES:
        return False, '优先级只能是：%s' % ' / '.join(PRIORITIES), {}
    # 评审方式在登记时已固定，评审页只读，不再允许中途改口径。
    mode = (row['review_mode'] or '').strip()
    if mode not in REVIEW_MODE_MAP:
        mode = '紧急需求' if priority == '紧急' else '普通需求'
    level = level if level is not None else (row['level'] or '')
    level = (level or '').strip()
    if level and level not in LEVEL_MAP:
        return False, '方案等级只能是 L1/L2/L3', {}
    db = get_db()
    now = _now()
    if result == 'reject':
        if not (note or '').strip():
            return False, '判「不做」必须填写不做的原因', {}
        db.execute('UPDATE %s SET status=?, review_result=?, review_note=?, review_mode=?, priority=?, '
                   'reviewed_by=?, reviewed_at=?, close_reason=?, close_source=?, review_batch=?, '
                   'updated_at=? WHERE id=? AND (updated_at IS NULL OR updated_at=?)'
                   % _t(L_ORDERS),
                   (STATUS_CLOSED, 'rejected', note, mode, priority, _my_name(), now, note,
                    CLOSE_SOURCE_REVIEW, batch, now, order_id, row['updated_at'] or ''))
        if db.execute('SELECT changes() c').fetchone()['c'] < 1:
            db.rollback()
            return False, '该条已被他人评审或改动，请刷新后重看', {}
        db.commit()
        _tl(order_id, '评审结论：不做', note + override_note + batch_note)
        log_operation('demand_order', 'review',
                      '需求 #%s 评审驳回%s%s' % (order_id, '（管理员代评审）' if admin_override else '',
                                             ('（会议批量 %s）' % batch) if batch else ''),
                      operator=_my_name())
        _wf_gate_consume(review_gate, True, '评审驳回')
        return True, '已判不做并关闭', {'result': 'reject', 'status': STATUS_CLOSED, 'order_id': order_id}
    scheme_owner = (scheme_owner or '').strip() or (row['scheme_owner'] or '')
    if not scheme_owner:
        return False, '评审通过必须指定「方案与验收标准」负责人', {}
    # 批量入口的负责人来自手填/下拉，必须能对上人员名单，避免拼错造出孤儿责任人。
    resolved_owner = _known_username(scheme_owner)
    if strict_owner and not resolved_owner:
        return False, '方案负责人「%s」不在人员名单里' % scheme_owner, {}
    scheme_owner = resolved_owner or scheme_owner
    participants = participants if participants is not None else (row['scheme_participants'] or '')
    plan_date = plan_date if plan_date is not None else (
        (row['scheme_output_date'] or '') or (row['expected_date'] or ''))
    # 时间只记录、不强制：现场往往要先排资源再定具体日期，硬填日期会逼人乱填。
    no = row['no'] or _next_no(row['product_code'])
    db.execute('UPDATE %s SET no=?, status=?, review_result=?, review_note=?, review_mode=?, priority=?, level=?, '
               'confirmer=?, owner=?, scheme_owner=?, scheme_participants=?, scheme_output_date=?, '
               'reviewed_by=?, reviewed_at=?, close_reason=?, close_source=?, review_batch=?, '
               'updated_at=? WHERE id=? AND (updated_at IS NULL OR updated_at=?)'
               % _t(L_ORDERS),
               (no, '待方案', 'passed', note, mode, priority, level, confirmer, scheme_owner, scheme_owner,
                participants, plan_date, _my_name(), now, '', '', batch, now, order_id,
                row['updated_at'] or ''))
    if db.execute('SELECT changes() c').fetchone()['c'] < 1:
        db.rollback()
        return False, '该条已被他人评审或改动，请刷新后重看', {}
    db.commit()
    _tl(order_id, '评审结论：要做',
        '评审方式：%s；生成工单号 %s；优先级 %s；方案负责人 %s；参与人 %s；方案输出 %s%s'
        % (mode, no, priority, _display_name(scheme_owner), participants or '—', plan_date or '未指定',
           ('；初判方案等级 %s' % level) if level else '') + override_note + batch_note)
    log_operation('demand_order', 'review',
                  '需求 #%s 评审通过，工单 %s%s%s' % (order_id, no, '（管理员代评审）' if admin_override else '',
                                                 ('（会议批量 %s）' % batch) if batch else ''),
                  operator=_my_name())
    _wf_gate_consume(review_gate, True, '评审通过 %s' % no)
    _wf('demand_order.review.passed', business_key=no, title=row['title'], record_id=order_id,
        context={'no': no, 'title': row['title'], 'priority': priority, 'review_mode': mode,
                 'level': level, 'product_code': row['product_code'], 'scheme_owner': scheme_owner,
                 'scheme_participants': participants, 'scheme_output_date': plan_date})
    return True, '评审通过，工单 %s' % no, {'result': 'pass', 'status': '待方案', 'order_id': order_id, 'no': no}


@blueprint.route('/review/batch', methods=['POST'])
def review_batch():
    """会议评审模式的一次提交。

    逐条独立事务：某一条因必填项、审批或并发冲突失败，不影响其余条目，
    会上已经定下的结论不会因为一条异常全部作废。
    """
    _ensure_tables()
    payload = request.get_json(silent=True) or {}
    items = payload.get('items')
    if not isinstance(items, list) or not items:
        return jsonify({'ok': False, 'error': '没有收到要提交的评审结论'}), 400
    if len(items) > 100:
        return jsonify({'ok': False, 'error': '一次最多提交 100 条，请分批'}), 400
    batch = _review_batch_no()
    out, ok_count = [], 0
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            oid = int(item.get('id') or 0)
        except (TypeError, ValueError):
            oid = 0
        if not oid:
            out.append({'id': 0, 'ok': False, 'title': (item.get('title') or '')[:40],
                        'error': '条目缺少工单编号'})
            continue
        try:
            row = _get(oid)
        except Exception:
            row = None
        if not row:
            out.append({'id': oid, 'ok': False, 'title': (item.get('title') or '')[:40],
                        'error': '需求不存在或已删除'})
            continue
        try:
            ok, msg, extra = _apply_review(
                row,
                result=item.get('result'),
                note=item.get('note') or '',
                priority=item.get('priority'),
                level=item.get('level'),
                scheme_owner=item.get('scheme_owner') or item.get('owner'),
                expect_updated_at=(item.get('updated_at') or ''),
                batch=batch,
                require_pending=True,
                strict_owner=True,
            )
        except Exception as exc:  # 单条异常不影响整批，写清原因便于会上当场改
            get_db().rollback()
            ok, msg, extra = False, '写入失败：%s' % exc, {}
        if ok:
            ok_count += 1
        out.append({'id': oid, 'ok': bool(ok), 'error': '' if ok else msg,
                    'title': row['title'], 'no': extra.get('no') or row['no'] or '',
                    'result': extra.get('result') or ''})
    return jsonify({'ok': True, 'batch': batch, 'total': len(out), 'success': ok_count,
                    'failed': len(out) - ok_count, 'items': out})


# ---------------------------------------------------------------- 优先级最终确认
# 顺序口径（v16.0.6.0）：评审只做初筛与分流，正式单出来后由牵头人做一次「优先级最终确认」，
# 把优先级、期望/承诺完成时间、方案等级定死，再进方案锁定。此步可挂审批（与评审并行）。
@blueprint.route('/<int:order_id>/confirm_priority', methods=['POST'])
def confirm_priority(order_id):
    _ensure_tables()
    flash('v17 已取消「优先级确认」独立动作：评审时直接定优先级，方案阶段写承诺完成时间。', 'error')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='overview'))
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


# ---------------------------------------------------------------- 方案附件
@blueprint.route('/<int:order_id>/scheme/upload', methods=['POST'])
def scheme_upload(order_id):
    _ensure_tables()
    row = _get(order_id)
    field = _form('field')
    if field == TEST_PLAN_FIELD:
        if not _can_test_design_edit(row):
            return _attach_deny(order_id, '测试方案已固定或当前账号无权限上传附件', 'test_design')
        label = TEST_PLAN_LABEL
    else:
        if not _can_scheme_edit(row):
            return _attach_deny(order_id, '当前工单状态或账号权限不允许上传方案附件（仅待方案阶段，方案负责人/参与人可写）')
        label = SCHEME_FILE_FIELDS.get(field) or ''
    if field not in SCHEME_FILE_FIELDS and field != TEST_PLAN_FIELD:
        return _attach_deny(order_id, '未知的附件归属字段')
    files = request.files.getlist('files')
    saved = 0
    skipped = 0
    notes = []
    db = get_db()
    for f in files:
        if not f or not f.filename:
            continue
        if f.content_length and f.content_length > 20 * 1024 * 1024:
            notes.append('「%s」超过 20MB，已跳过' % f.filename)
            skipped += 1
            continue
        ext = os.path.splitext(f.filename)[1].lower()
        ext = ext if re.fullmatch(r'\.[a-z0-9]{1,8}', ext or '') else ''
        subdir = str(order_id)
        os.makedirs(os.path.join(UPLOAD_ROOT, 'demand_order', subdir), exist_ok=True)
        stored = uuid.uuid4().hex + ext
        rel = os.path.join('demand_order', subdir, stored).replace('\\', '/')
        f.save(os.path.join(UPLOAD_ROOT, rel))
        size = os.path.getsize(os.path.join(UPLOAD_ROOT, rel))
        if size > 20 * 1024 * 1024:
            os.remove(os.path.join(UPLOAD_ROOT, rel))
            notes.append('「%s」超过 20MB，已跳过' % f.filename)
            skipped += 1
            continue
        if size == 0:
            os.remove(os.path.join(UPLOAD_ROOT, rel))
            notes.append('「%s」是空文件，已跳过' % f.filename)
            skipped += 1
            continue
        orig = _safe_original_name(f.filename)
        # v17.10.1.0：同字段下同名同大小的文件视为重复上传，直接跳过，避免一份文件存两条
        dup = db.execute('SELECT id FROM %s WHERE order_id=? AND field=? AND original_name=? AND size=?'
                         % _t(L_FILES), (order_id, field, orig, size)).fetchone()
        if dup:
            os.remove(os.path.join(UPLOAD_ROOT, rel))
            notes.append('「%s」刚才已经传过，已跳过' % orig)
            skipped += 1
            continue
        db.execute('INSERT INTO %s (order_id, field, filename, original_name, size, uploaded_by, uploaded_at) '
                   'VALUES (?,?,?,?,?,?,?)' % _t(L_FILES),
                   (order_id, field, rel, orig, size, _my_name(), _now()))
        saved += 1
    db.commit()
    if saved:
        _tl(order_id, '上传方案附件', '%s：%d 个文件' % (label, saved))
        msg = '已上传 %d 个附件到「%s」' % (saved, label)
        if notes:
            msg += '；' + '；'.join(notes)
        level = 'success'
    else:
        msg = '；'.join(notes) if notes else '没有选择可上传的文件'
        level = 'error' if not notes else 'warning'
    if _wants_ajax():
        return jsonify(ok=bool(saved), msg=msg, level=level,
                       html=_scheme_attach_html(order_id, field), field=field)
    flash(msg, level)
    return redirect(url_for('demand_order.detail', order_id=order_id,
                           tab='test_design' if field == TEST_PLAN_FIELD else 'scheme') + '#test-plan-card')


@blueprint.route('/<int:order_id>/scheme/file/<int:file_id>')
def scheme_file(order_id, file_id):
    _ensure_tables()
    row = _get(order_id)
    if not _can_view(row):
        abort(403)
    f = get_db().execute('SELECT * FROM %s WHERE id=? AND order_id=?' % _t(L_FILES),
                         (file_id, order_id)).fetchone()
    if not f:
        abort(404)
    return send_from_directory(UPLOAD_ROOT, f['filename'], as_attachment=True,
                               download_name=_safe_original_name(f['original_name'])
                               or os.path.basename(f['filename']))


@blueprint.route('/<int:order_id>/scheme/file/<int:file_id>/delete', methods=['POST'])
def scheme_file_delete(order_id, file_id):
    _ensure_tables()
    row = _get(order_id)
    if not _can_scheme_edit(row):
        return _attach_deny(order_id, '当前工单状态或账号权限不允许删除方案附件（仅待方案阶段，方案负责人/参与人可写）')
    db = get_db()
    f = db.execute('SELECT * FROM %s WHERE id=? AND order_id=?' % _t(L_FILES), (file_id, order_id)).fetchone()
    if not f:
        if _wants_ajax():
            return jsonify(ok=False, msg='附件不存在或已删除', level='error')
        abort(404)
    path = os.path.join(UPLOAD_ROOT, f['filename'])
    if os.path.isfile(path):
        try:
            os.remove(path)
        except OSError:
            pass
    db.execute('DELETE FROM %s WHERE id=?' % _t(L_FILES), (file_id,))
    db.commit()
    _tl(order_id, '删除方案附件', '%s：%s' % (SCHEME_FILE_FIELDS.get(f['field'], f['field']), f['original_name']))
    if _wants_ajax():
        return jsonify(ok=True, msg='已删除「%s」' % f['original_name'], level='success',
                       html=_scheme_attach_html(order_id, f['field']))
    flash('附件已删除', 'success')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='scheme'))


# ---------------------------------------------------------------- 测试方案正文 + 附件
def _persist_test_plan(order_id, note=None):
    """把「测试方案」正文与附件落到当前方案版本；返回 (正文字数, 新增附件数)。

    v17.9.53.5：从 test_plan_save 抽出，供「固定测试方案」复用。
    固定按钮原先提交的是一个空表单，正文根本没提交到服务端，
    导致库里正文仍为空 → 报「必须填写正文」并把整页刷掉（文本框内容丢失）。
    现在固定动作先用同一份表单提交，这里负责先落库再校验。
    """
    files = request.files.getlist('files')
    db = get_db()
    saved = 0
    for f in files:
        if not f or not f.filename:
            continue
        if f.content_length and f.content_length > 20 * 1024 * 1024:
            flash('附件「%s」超过 20MB，已跳过' % f.filename, 'error')
            continue
        ext = os.path.splitext(f.filename)[1].lower()
        ext = ext if re.fullmatch(r'\.[a-z0-9]{1,8}', ext or '') else ''
        subdir = str(order_id)
        os.makedirs(os.path.join(UPLOAD_ROOT, 'demand_order', subdir), exist_ok=True)
        stored = uuid.uuid4().hex + ext
        rel = os.path.join('demand_order', subdir, stored).replace('\\', '/')
        f.save(os.path.join(UPLOAD_ROOT, rel))
        size = os.path.getsize(os.path.join(UPLOAD_ROOT, rel))
        if size > 20 * 1024 * 1024 or size == 0:
            try:
                os.remove(os.path.join(UPLOAD_ROOT, rel))
            except OSError:
                pass
            flash('附件「%s」%s，已跳过' % (f.filename, '超过 20MB' if size > 20 * 1024 * 1024 else '是空文件'), 'error')
            continue
        db.execute('INSERT INTO %s (order_id, field, filename, original_name, size, uploaded_by, uploaded_at) '
                   'VALUES (?,?,?,?,?,?,?)' % _t(L_FILES),
                   (order_id, TEST_PLAN_FIELD, rel, _safe_original_name(f.filename), size, _my_name(), _now()))
        saved += 1
    if note is not None:
        if not _update_current_scheme(order_id, 'test_plan_note=?', (note,)):
            # 该需求还没有任何方案行：补一行，绝不让正文只停在文本框里
            db.execute('INSERT INTO %s (order_id, test_plan_note, is_current) VALUES (?,?,1)' % _t(L_SCHEMES),
                       (order_id, note))
    try:
        from paste_images import bind_form as _paste_bind
        _paste_bind(request.form, 'demand', order_id, ['test_plan_note'])
    except Exception:
        pass
    db.commit()
    return (len(note) if note is not None else 0), saved


@blueprint.route('/<int:order_id>/test-plan', methods=['POST'])
def test_plan_save(order_id):
    """测试方案确认人在「测试方案」页编写方案正文并上传可选附件。

    v17.9.23.0：正文写入当前方案版本，附件落到 demand_order_attachments(field=test_plan)，
    资料中心会按需求附件来源统一建索引、核 SHA256，可参与审计回溯。
    v17.10.1.0：表单改为局部提交；校验失败只在页面提示，不再整页重载把正文冲掉。
    """
    _ensure_tables()
    row = _get(order_id)
    back = url_for('demand_order.detail', order_id=order_id, tab='test_design') + '#test-plan-card'

    def _fail(msg, level='error'):
        if _wants_ajax():
            return jsonify(ok=False, msg=msg, level=level)
        flash(msg, level)
        return redirect(back)

    if not _can_test_design_edit(row):
        return _fail('测试方案已固定或当前账号无权限；如需修改请先申请解除测试方案固定')
    note = _form('test_plan_note')
    if not note:
        return _fail('测试方案正文必填；请写清测试范围、策略、环境和出口标准')
    _, saved = _persist_test_plan(order_id, note)
    _tl(order_id, '保存测试方案', '正文 %d 字；新增附件 %d 个' % (len(note), saved))
    log_operation('demand_order', 'test_plan_save',
                  '需求 #%s 保存测试方案，正文 %d 字，附件 %d 个' % (order_id, len(note), saved),
                  operator=_my_name())
    msg = '测试方案已保存%s' % ('，并上传 %d 个附件' % saved if saved else '')
    if _wants_ajax():
        return jsonify(ok=True, msg=msg, redirect=back, field='test_plan',
                       html=_tp_files_html(order_id))
    flash(msg, 'success')
    return redirect(back)


@blueprint.route('/<int:order_id>/test-plan/file/<int:file_id>/delete', methods=['POST'])
def test_plan_file_delete(order_id, file_id):
    _ensure_tables()
    row = _get(order_id)
    back = url_for('demand_order.detail', order_id=order_id, tab='test_design') + '#test-plan-card'
    if not _can_test_design_edit(row):
        if _wants_ajax():
            return jsonify(ok=False, msg='测试方案已固定或当前账号无权限；如需删改请先申请解除测试方案固定', level='error')
        flash('测试方案已固定或当前账号无权限；如需删改请先申请解除测试方案固定', 'error')
        return redirect(back)
    db = get_db()
    f = db.execute('SELECT * FROM %s WHERE id=? AND order_id=? AND field=?' % _t(L_FILES),
                   (file_id, order_id, TEST_PLAN_FIELD)).fetchone()
    if not f:
        if _wants_ajax():
            return jsonify(ok=False, msg='附件不存在或已删除', level='error')
        abort(404)
    path = os.path.join(UPLOAD_ROOT, f['filename'])
    if os.path.isfile(path):
        try:
            os.remove(path)
        except OSError:
            pass
    db.execute('DELETE FROM %s WHERE id=?' % _t(L_FILES), (file_id,))
    db.commit()
    _tl(order_id, '删除测试方案附件', f['original_name'])
    log_operation('demand_order', 'test_plan_file_delete',
                  '需求 #%s 删除测试方案附件 %s' % (order_id, f['original_name']), operator=_my_name())
    if _wants_ajax():
        return jsonify(ok=True, msg='已删除「%s」' % f['original_name'], level='success',
                       html=_tp_attach_html(order_id))
    flash('测试方案附件已删除', 'success')
    return redirect(back)


# ---------------------------------------------------------------- 方案锁定 + 指派测试方案确认人
@blueprint.route('/<int:order_id>/assign_plan', methods=['POST'])
def assign_plan(order_id):
    """实现方案/测试方案负责人转派：必须写原因，原负责人或管理员可操作。"""
    _ensure_tables()
    row = _get(order_id)
    kind = _form('kind')
    target = _known_username(_form('target'))
    reason = _form('reason')
    if kind not in ('scheme', 'test'):
        flash('转派类型不合法', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='scheme'))
    if not target:
        flash('请选择接收人（必须在人员档案里）', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='scheme'))
    if len(reason) < 5:
        flash('请写清转派原因，至少 5 个字', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='scheme'))
    if _same_user(target, _me()):
        flash('接收人不能是自己', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='scheme'))
    db = get_db()
    if kind == 'scheme':
        if row['status'] not in ('待方案', '待评审'):
            flash('只有「待方案/待评审」阶段可以转派实现方案负责人', 'error')
            return redirect(url_for('demand_order.detail', order_id=order_id, tab='scheme'))
        if _scheme_is_locked(row):
            flash('实现方案已锁定，不能直接转派；请先走解除锁定审批', 'error')
            return redirect(url_for('demand_order.detail', order_id=order_id, tab='scheme'))
        if not (_is_admin() or _same_user(_me(), row['scheme_owner'])):
            flash('只有当前方案负责人或管理员可以转派', 'error')
            return redirect(url_for('demand_order.detail', order_id=order_id, tab='scheme'))
        db.execute('UPDATE %s SET scheme_owner=?, updated_at=? WHERE id=?'
                   % _t(L_ORDERS), (target, _now(), order_id))
        # 方案表只有测试方案负责人，没有实现方案负责人；实现负责人以工单字段为准。
        label, tab = '实现方案负责人', 'scheme'
    else:
        if row['status'] != STATUS_TEST_PLAN:
            flash('只有「待测试方案」阶段可以转派测试方案确认人', 'error')
            return redirect(url_for('demand_order.detail', order_id=order_id, tab='scheme'))
        if not _scheme_is_locked(row):
            flash('实现方案还未锁定，不能转派测试方案确认人', 'error')
            return redirect(url_for('demand_order.detail', order_id=order_id, tab='scheme'))
        if (row['test_plan_locked_at'] or '').strip():
            flash('测试方案已锁定，不能直接转派；请先走解除锁定审批', 'error')
            return redirect(url_for('demand_order.detail', order_id=order_id, tab='scheme'))
        if not (_is_admin() or _same_user(_me(), row['test_plan_owner'])):
            flash('只有当前测试方案确认人或管理员可以转派', 'error')
            return redirect(url_for('demand_order.detail', order_id=order_id, tab='scheme'))
        db.execute('UPDATE %s SET test_plan_owner=?, updated_at=? WHERE id=?'
                   % _t(L_ORDERS), (target, _now(), order_id))
        _update_current_scheme(order_id, 'test_plan_owner=?', (target,))
        label, tab = '测试方案确认人', 'test_design'
    db.commit()
    _tl(order_id, '转派%s' % label,
        '%s：%s → %s；原因：%s' % (label, _display_name(row['scheme_owner'] if kind == 'scheme' else row['test_plan_owner']),
                                _display_name(target), reason))
    log_operation('demand_order', 'assign_plan',
                  '工单 %s 转派%s给 %s' % (row['no'] or order_id, label, target), operator=_my_name())
    flash('%s已转派给 %s，接收人会在「我的待办」看到并继续填写' % (label, _display_name(target)), 'success')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab=tab))


@blueprint.route('/<int:order_id>/scheme', methods=['POST'])
def scheme(order_id):
    _ensure_tables()
    row = _get(order_id)

    def _deny(msg, level='error'):
        """v17.10.1.0：校验不过只在页面上提示，不再整页重载（重载会冲掉正在写的方案）。"""
        if _wants_ajax():
            return jsonify(ok=False, msg=msg, level=level)
        flash(msg, level)
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='scheme'))

    admin_override = bool(_is_admin() and not _can_scheme_role(row))
    grant = _unlock_grant(order_id, 'scheme')
    if not _can_scheme_edit(row):
        return _deny('只有方案负责人、参与人或管理员可以修改方案；方案锁定后请先提交解除锁定申请', 'error')
    if row['status'] not in ('待方案', STATUS_TEST_PLAN, '方案已定', STATUS_CLOSED) \
            and not grant:
        return _deny('当前状态「%s」不能修改方案' % row['status'], 'error')
    if row['status'] != '待方案' and not grant:
        return _deny('方案已固定；如需修改请先申请解除固定，审批通过后再改', 'error')
    lock = _form('lock') == '1'
    scheme_was_locked = _scheme_is_locked(row)
    if lock and scheme_was_locked and not grant:
        return _deny('方案已固定，不能重复锁定；如需调整请先申请解除固定', 'error')
    # 页面没提交等级时沿用库里旧等级，避免整表单覆盖把等级写空。
    level = (_form('level') or _current_scheme(order_id) and (_current_scheme(order_id)['level'] or '')
             or (row['level'] or ''))
    if level and level not in LEVEL_MAP:
        return _deny('方案等级只能是 L1/L2/L3', 'error')
    # v17.9.53.7：本页每个卡片独立提交，整表单覆盖会把没提交的字段写成空值。
    # 规则：表单里没有这个字段，就沿用库里旧值，不参与覆盖。
    old_scheme = _current_scheme(order_id)

    def _oldv(key):
        return (old_scheme[key] if old_scheme and key in old_scheme.keys() else '')

    if 'test_scope' in request.form:
        scope_val = ','.join([x for x in request.form.getlist('test_scope')
                              if x in ('新增设计', '基线功能', '回归缺陷')])
    else:
        scope_val = _oldv('test_scope')
    scheme_test_plan_note = _fkeep('test_plan_note', _oldv('test_plan_note'))
    dev_plan_val = _fkeep('dev_plan', _oldv('dev_plan'))
    change_scope_val = _fkeep('change_scope', _oldv('change_scope'))
    self_test_val = _fkeep('self_test_points', _oldv('self_test_points'))
    qa_points_val = _fkeep('qa_test_points', _oldv('qa_test_points'))
    dev_done_val = _fkeep('dev_done_date', _oldv('dev_done_date'))
    test_date_val = _fkeep('test_date', _oldv('test_date'))
    note_val = _fkeep('note', _oldv('note'))
    acceptance_val = _fkeep('acceptance', row['acceptance'])
    current_test_owner = (row['test_plan_owner'] or '').strip()
    if lock:
        raw_owner = _form('test_plan_owner').strip()
        test_plan_owner = _known_username(raw_owner) if raw_owner else current_test_owner
        # 下一步交接字段只在“固定方案”这一刻写入；普通保存不提前落库，
        # 避免方案还没定就把测试确认人挂到工单上。
        test_plan_participants = (_form('test_plan_participants')
                                  if 'test_plan_participants' in request.form
                                  else (row['test_plan_participants'] or ''))
        test_plan_output_date = (_form('test_plan_output_date')
                                 if 'test_plan_output_date' in request.form
                                 else (row['test_plan_output_date'] or ''))
    else:
        test_plan_owner = current_test_owner
        test_plan_participants = row['test_plan_participants'] or ''
        test_plan_output_date = row['test_plan_output_date'] or ''
    if lock and not (row['product_code'] or '').strip():
        return _deny('锁定方案前必须指定产品；请先在「基本信息」里补产品，否则版本候选永远看不到这条需求', 'error')
    if lock and not level:
        return _deny('锁定方案前必须选择方案等级', 'error')
    if lock and not dev_plan_val:
        return _deny('锁定方案前必须填写实现方案', 'error')
    if lock and not self_test_val:
        return _deny('锁定方案前必须填写开发自测点', 'error')
    if lock and not (acceptance_val or '').strip():
        return _deny('锁定方案前必须写清验收标准（需求人按这个标准确认）', 'error')
    if lock and not current_test_owner and not _form('test_plan_owner'):
        return _deny('锁定方案前必须指定「测试方案确认人」，由其继续编写测试用例和测试方法', 'error')
    if lock and not test_plan_owner:
        return _deny('测试方案确认人不在人员档案中，请从下拉名单选择', 'error')
    if lock and scheme_was_locked and current_test_owner \
            and not _same_user(test_plan_owner, current_test_owner):
        return _deny('方案已固定，重新固定不能顺带更换测试方案确认人；如需换人，请在重新固定后走「转派测试方案确认人」并写明原因', 'error')
    # v17.9.23.0：一人多岗，测试方案确认人允许由方案制定人/提出人/登记人本人兼任，不再拦截。
    scheme_gate = ''
    if lock:
        allowed, reason, scheme_gate, _ = _wf_gate('demand_order.scheme.lock', row, 'demand_order.review.passed')
        if not allowed:
            return _deny('方案锁定被审批拦住：%s' % reason, 'error')

    db = get_db()
    old = old_scheme
    scope = scope_val
    # 方案输出时间在评审通过时已定，本页只读；老数据从原方案或期望时间兜底。
    plan_date = ((row['scheme_output_date'] if 'scheme_output_date' in row.keys() else '')
                 or _oldv('scheme_output_date') or (row['expected_date'] or ''))
    data = (level, LEVEL_MAP.get(level, ('', ''))[1],
            dev_plan_val, change_scope_val, self_test_val, qa_points_val,
            plan_date, dev_done_val, test_date_val,
            scope, scheme_test_plan_note, test_plan_owner, test_plan_participants,
            test_plan_output_date, note_val)
    if old and not lock:
        db.execute('UPDATE %s SET level=?, decider=?, dev_plan=?, change_scope=?, self_test_points=?, '
                   'qa_test_points=?, scheme_output_date=?, dev_done_date=?, test_date=?, test_scope=?, '
                   'test_plan_note=?, test_plan_owner=?, test_plan_participants=?, test_plan_output_date=?, '
                   'note=? WHERE id=?' % _t(L_SCHEMES), data + (old['id'],))
    else:
        if lock:
            db.execute('UPDATE %s SET is_current=0 WHERE order_id=?' % _t(L_SCHEMES), (order_id,))
        db.execute('INSERT INTO %s (order_id, level, decider, dev_plan, change_scope, self_test_points, '
                   'qa_test_points, scheme_output_date, dev_done_date, test_date, test_scope, test_plan_note, '
                   'test_plan_owner, test_plan_participants, test_plan_output_date, note, is_current, '
                   'locked_by, locked_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)' % _t(L_SCHEMES),
                   (order_id,) + data + ((_my_name(), _now()) if lock else ('', '')))
    try:
        from paste_images import bind_form as _paste_bind
        _paste_bind(request.form, 'demand', order_id, ['dev_plan', 'acceptance', 'test_plan_note'])
    except Exception:
        pass
    if lock:
        # 首次锁定进入「待测试方案」；审批解锁后的重新锁定沿用业务状态，
        # 但方案内容变了，测试方案必须重做，因此清空测试方案锁定事实。
        target_status = STATUS_TEST_PLAN if row['status'] in ('待方案', STATUS_TEST_PLAN, '方案已定') else row['status']
        clear_test = ', test_plan_locked_by="", test_plan_locked_at=""' if target_status == STATUS_TEST_PLAN else ''
        db.execute('UPDATE %s SET status=?, level=?, level_source=?, acceptance=?, test_plan_owner=?, '
                   'test_plan_participants=?, test_plan_output_date=?, updated_at=?%s WHERE id=?'
                   % (_t(L_ORDERS), clear_test),
                   (target_status, level, '方案锁定', acceptance_val,
                    test_plan_owner, test_plan_participants, test_plan_output_date, _now(), order_id))
    else:
        reopen = row['status'] == '方案已定'
        extra = ', status=?, test_plan_locked_by=?, test_plan_locked_at=?' if reopen else ''
        params = (level or row['level'], '方案锁定', acceptance_val,
                  test_plan_owner or row['test_plan_owner'], test_plan_participants,
                  test_plan_output_date, _now(), order_id)
        if reopen:
            params = params[:-1] + (STATUS_TEST_PLAN, '', '', order_id)
        db.execute('UPDATE %s SET level=?, level_source=?, acceptance=?, test_plan_owner=?, '
                   'test_plan_participants=?, test_plan_output_date=?, updated_at=?%s WHERE id=?' % (_t(L_ORDERS), extra),
                   params)
        if reopen:
            flash('方案内容已修改，测试方案已退回「待测试方案」，请测试方案确认人复核用例后重新锁定', 'warning')
    # 保存后把这个工单的「当前版本」标记收敛好，避免老数据 is_current 缺失导致下次读不到。
    _normalize_scheme_current(db, order_id)
    db.commit()
    if lock:
        _close_unlock_window(order_id, 'scheme')
    locked_row = dict(row)
    locked_row.update({'test_plan_owner': test_plan_owner, 'test_plan_participants': test_plan_participants,
                       'test_plan_output_date': test_plan_output_date,
                       'acceptance': acceptance_val})
    try:
        test_design.sync_demand_requirement(locked_row, {
            'dev_plan': dev_plan_val, 'change_scope': change_scope_val,
            'qa_test_points': qa_points_val})
    except Exception as exc:
        flash('方案已保存，但测试资产库同步失败：%s；请稍后重新保存或联系管理员' % exc, 'warning')
    if lock:
        _tl(order_id, '方案锁定并指派测试方案确认人',
            '%s（%s），决策体：%s；测试范围：%s；自测点 %d 条；测试方案确认人 %s%s'
            % (LEVEL_MAP[level][0], level, LEVEL_MAP[level][1], scope.replace(',', ' / '),
               len([x for x in self_test_val.splitlines() if x.strip()]),
               _display_name(test_plan_owner) or test_plan_owner,
               ('；系统管理员代写方案' if admin_override else '')))
        log_operation('demand_order', 'lock', '工单 %s 方案锁定 %s，测试方案确认人 %s%s'
                      % (row['no'] or order_id, level, test_plan_owner,
                         '（管理员代写）' if admin_override else ''),
                      operator=_my_name())
        _wf_gate_consume(scheme_gate, True, '方案锁定 %s' % level)
        _wf('demand_order.scheme.locked', business_key=row['no'] or 'D%d' % order_id, title=row['title'],
            record_id=order_id, context={'no': row['no'], 'level': level, 'locked_by': _my_name(),
                                         'priority': row['priority'], 'test_plan_owner': test_plan_owner})
        final_msg = ('方案已锁定为 %s，已指派 %s 继续编写并锁定测试方案'
                     % (LEVEL_MAP[level][0], _display_name(test_plan_owner) or test_plan_owner))
        flash(final_msg, 'success')
    else:
        _tl(order_id, '修改方案', '方案内容更新（未锁定）%s'
            % ('；系统管理员代写方案' if admin_override else ''))
        final_msg = '方案已保存（未锁定）'
        flash(final_msg, 'success')
    if _wants_ajax():
        return jsonify(ok=True, msg=final_msg, redirect=url_for('demand_order.detail',
                                                               order_id=order_id, tab='scheme'))
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='scheme'))


# ---------------------------------------------------------------- 测试方案（用例与测试方法）
@blueprint.route('/<int:order_id>/test-design/cases', methods=['POST'])
def test_case_save(order_id):
    _ensure_tables()
    row = _get(order_id)
    if not _can_test_design_edit(row):
        flash('测试方案已固定或当前账号无权限；如需修改请先提交「申请解除测试方案固定」并由管理员审批', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='test_design',
                            _anchor='case-form'))
    case_id = _int('case_id')
    try:
        saved_id = test_design.save_case(dict(row), request.form, actor=_my_name(), case_id=case_id, allow_locked=_is_admin())
    except ValueError as exc:
        flash(str(exc), 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='test_design',
                                edit_case=case_id or None))
    _tl(order_id, '保存测试用例' if case_id else '新增测试用例', '用例 #%s：%s' % (saved_id, _form('title')))
    log_operation('demand_order', 'test_case_save',
                  '需求 #%s %s测试用例 #%s' % (order_id, '更新' if case_id else '新增', saved_id),
                  operator=_my_name())
    flash('测试用例已保存', 'success')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='test_design',
                            _anchor='case-form'))


@blueprint.route('/<int:order_id>/test-design/cases/<int:case_id>/delete', methods=['POST'])
def test_case_delete(order_id, case_id):
    _ensure_tables()
    row = _get(order_id)
    if not _can_test_design_edit(row):
        flash('测试方案已固定或当前账号无权限；如需删除请先申请解除测试方案固定', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='test_design',
                            _anchor='case-list'))
    try:
        test_design.delete_case(dict(row), case_id, allow_locked=_is_admin(), actor=_my_name())
    except ValueError as exc:
        flash(str(exc), 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='test_design',
                            _anchor='case-list'))
    _tl(order_id, '删除测试用例', '用例 #%s' % case_id)
    flash('测试用例已删除', 'success')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='test_design',
                            _anchor='case-list'))


@blueprint.route('/<int:order_id>/test-design/lock', methods=['POST'])
def test_design_lock(order_id):
    _ensure_tables()
    row = _get(order_id)

    def _reply(ok, msg, level=None, anchor='case-form'):
        """v17.11.3.1：固定按钮走局部提交（data-ajax-save），这里必须回 JSON；
        以前无论成败都 302，前端只能当网络异常处理。"""
        if _wants_ajax():
            return jsonify(ok=ok, msg=msg, level=level or ('success' if ok else 'error'),
                           redirect=url_for('demand_order.detail', order_id=order_id,
                                            tab='test_design', _anchor=anchor))
        flash(msg, level or ('success' if ok else 'error'))
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='test_design',
                                _anchor=anchor))

    if not _can_test_design_edit(row):
        return _reply(False, '只有测试方案确认人/参与人，或已获管理员批准的修改窗口，才能锁定测试方案')
    # v17.9.53.5：固定按钮现在提交整张测试方案表单，先把正文/贴图/附件落库，
    # 再按库里的正文判断能否固定；校验不过也不会丢用户已填的内容。
    posted_note = _form('test_plan_note')
    if posted_note:
        _persist_test_plan(order_id, posted_note)
    scheme_now = _current_scheme(order_id)  # 保存后重取，避免读到保存前的旧方案行
    plan_note = _current_test_plan_note(row, scheme_now)
    if not plan_note:
        return _reply(False, '固定测试方案前必须填写「测试方案」正文（测试范围、策略、环境与出口标准）；内容未保存，请补写后再固定', 'error', 'case-form')
    summary = test_assets.plan_summary(dict(row))
    # v17.11.4.3：先判「有没有用例 / 用例是否完整」再动锁定标记。
    # 原来先 lock_plan 落库、再在校验不过时返回错误，库已锁、页面还提示不能固定，两边说法不一致。
    if not summary['case_total']:
        return _reply(False, '锁定前至少需要 1 条需求用例', 'error', 'case-form')
    ok, msg = test_assets.lock_plan(dict(row), _my_name())
    if not ok:
        return _reply(False, msg, 'error', 'case-form')
    locked = summary['custom_count']
    db = get_db()
    db.execute('UPDATE %s SET status=?, test_plan_locked_by=?, test_plan_locked_at=?, updated_at=? WHERE id=?'
               % _t(L_ORDERS), ('方案已定', _my_name(), _now(), _now(), order_id))
    _update_current_scheme(order_id, 'test_plan_locked_by=?, test_plan_locked_at=?', (_my_name(), _now()))
    db.commit()
    _close_unlock_window(order_id, 'test_plan')
    _tl(order_id, '测试方案锁定', '测试方案正文 %d 字、方案附件 %d 个、测试用例 %d 条；锁定人 %s'
        % (len(plan_note), len(_test_plan_files(order_id)), locked, _my_name()))
    log_operation('demand_order', 'test_design_lock',
                  '工单 %s 测试方案锁定，用例 %d 条' % (row['no'] or order_id, locked),
                  operator=_my_name())
    _wf('demand_order.test_plan.locked', business_key=row['no'] or 'D%d' % order_id, title=row['title'],
        record_id=order_id, context={'no': row['no'], 'locked_by': _my_name(), 'case_count': locked,
                                     'test_plan_owner': row['test_plan_owner']})
    return _reply(True, '测试方案已锁定（%d 条用例），需求已进入版本规划候选' % locked, 'success', 'case-form')


def _back_to_cases(order_id):
    """v17.9.53.4：引用/移除用例后回到原筛选与页码，并落在用例库位置。

    原来固定跳到「未筛选的第 1 页 + #case-list 锚点」，用户在下方用例库点“引用”会被弹回页面顶部，
    列表也回到全量第一页，看起来像页面自己跳位置。
    """
    def _v(key):
        val = (request.form.get(key) or '').strip() if request.form else ''
        return val or None
    try:
        page = int(_v('back_page') or '')
    except (TypeError, ValueError):
        page = None
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='test_design',
                            baseline_q=_v('back_q'), baseline_type=_v('back_type'),
                            baseline_env=_v('back_env'), baseline_page=(page if page and page > 1 else None),
                            _anchor='case-lib'))




@blueprint.route('/<int:order_id>/test-design/refs', methods=['POST'])
def test_case_ref_add(order_id):
    """把公共用例库中的用例引用到当前需求；只登记关系，不复制用例行。"""
    _ensure_tables()
    row = _get(order_id)
    if not _can_test_design_edit(row):
        flash('测试方案已固定或当前账号无权限；如需调整请先申请解除测试方案固定', 'error')
        return _back_to_cases(order_id)
    case_id = _int('case_id')
    if not case_id:
        flash('请选择要引用的公共用例', 'error')
        return _back_to_cases(order_id)
    link_id, msg = test_design.link_library_case(dict(row), case_id, _my_name())
    if msg:
        flash(msg, 'error')
    else:
        _tl(order_id, '引用用例库用例', '公共用例 #%s → 当前需求引用 #%s' % (case_id, link_id))
        flash('已引用到当前需求；用例库不会生成副本，转测时再按版本快照带入', 'success')
    return _back_to_cases(order_id)


@blueprint.route('/<int:order_id>/test-design/refs/<int:case_id>/remove', methods=['POST'])
def test_case_ref_remove(order_id, case_id):
    """移除需求对公共用例的引用，不删除公共库原用例。"""
    _ensure_tables()
    row = _get(order_id)
    if not _can_test_design_edit(row):
        flash('测试方案已固定或当前账号无权限；如需调整请先申请解除测试方案固定', 'error')
        return _back_to_cases(order_id)
    try:
        test_design.unlink_library_case(dict(row), case_id, _my_name())
    except ValueError as exc:
        flash(str(exc), 'error')
    else:
        _tl(order_id, '移除用例库引用', '移除公共用例 #%s 的引用' % case_id)
        flash('已移除引用；公共用例库中的原用例不受影响', 'success')
    return _back_to_cases(order_id)




@blueprint.route('/<int:order_id>/test-design/relock', methods=['POST'])
def test_design_relock(order_id):
    """兼容入口：测试方案解锁后重新锁定；v17.9 起不再有引用漂移概念。"""
    _ensure_tables()
    row = _get(order_id)
    if not _can_test_design_edit(row):
        flash('只有测试方案确认人/参与人，或已获管理员批准的修改窗口，才能重新锁定', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='test_design',
                            _anchor='case-form'))
    ok, msg = test_assets.relock_plan(dict(row), _my_name())
    if not ok:
        flash(msg, 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='test_design',
                            _anchor='case-form'))
    if row['status'] == STATUS_TEST_PLAN:
        db = get_db()
        db.execute('UPDATE %s SET status=?, test_plan_locked_by=?, test_plan_locked_at=?, updated_at=? WHERE id=?'
                   % _t(L_ORDERS), ('方案已定', _my_name(), _now(), _now(), order_id))
        db.commit()
    _close_unlock_window(order_id, 'test_plan')
    _tl(order_id, '复核并重新锁定测试方案', '按当前需求用例内容重新锁定')
    flash('测试方案已按当前用例内容重新锁定', 'success')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='test_design',
                            _anchor='case-form'))


# ---------------------------------------------------------------- 状态推进
# v17.1 收敛：需求状态不再由需求工单手动推进。
# 方案已定 → 交付中由版本规划进入「开发中」回写；交付中 → 待验收确认由部门测试完成批次回写；
# 验收通过 → 已发布由版本规划发布评审回写。这里只保留兼容入口，防止旧链接绕过业务链路。


@blueprint.route('/<int:order_id>/advance', methods=['POST'])
def advance(order_id):
    flash('需求状态由版本规划和部门测试自动回写，不能在需求工单手动推进', 'error')
    return redirect(url_for('demand_order.detail', order_id=order_id))


# ---------------------------------------------------------------- 结项（关闭需求）
def _wbs_evidence(order):
    """把关联 WBS 任务的完成情况收成一份结项依据。

    只读主库 wbs_tasks（按需求单号关联），不改 WBS 任何数据；查不到就返回空结构，
    调用方按“没有关联任务”处理，WBS 停用也不能把结项入口带崩。
    """
    out = {'total': 0, 'done': 0, 'pending': 0, 'pending_rows': [], 'done_rows': [],
           'deliverables': [], 'progress': [], 'project_name': '', 'project_ids': []}
    if not order:
        return out
    no = (order['no'] or '').strip()
    if not no:
        return out
    con = None
    try:
        con = _main_db()
        rows = [dict(r) for r in con.execute(
            "SELECT wbs_code, name, owner, status, progress, deliverable, remark, notes, project_id "
            "FROM wbs_tasks WHERE TRIM(COALESCE(demand_no,''))=? ORDER BY wbs_code", (no,)).fetchall()]
        pid = 0
        for r in rows:
            if not pid and r.get('project_id'):
                pid = int(r['project_id'])
        if pid:
            proj = con.execute('SELECT name FROM wbs_projects WHERE id=?', (pid,)).fetchone()
            out['project_name'] = (proj['name'] or '') if proj else ''
        for r in rows:
            st = (r.get('status') or '').strip()
            code = (r.get('wbs_code') or '').strip()
            name = (r.get('name') or '').strip()
            label = ('任务%s' % code) if code else '任务'
            out['total'] += 1
            if st in ('已完成', '已取消'):
                out['done'] += 1
                out['done_rows'].append({'label': label, 'name': name,
                                         'owner': _display_name(r.get('owner')) or r.get('owner') or '',
                                         'status': st, 'deliverable': (r.get('deliverable') or '').strip()})
            else:
                out['pending'] += 1
                out['pending_rows'].append({'label': label, 'name': name,
                                            'owner': _display_name(r.get('owner')) or r.get('owner') or '',
                                            'status': st or '未开始'})
            dv = (r.get('deliverable') or '').strip()
            if dv:
                out['deliverables'].append('%s：%s' % (label, dv))
            note = (r.get('remark') or '').strip() or (r.get('notes') or '').strip()
            if note:
                out['progress'].append('%s：%s' % (label, note))
    except Exception:
        return out
    finally:
        try:
            if con is not None:
                con.close()
        except Exception:
            pass
    return out


def _wbs_close_note(ev, reason='', forced=False):
    """结项依据写成一句能看懂、能进履历、能导出的话。"""
    bits = []
    if ev.get('total'):
        bits.append('WBS 项目「%s」任务 %d/%d 完成' % (ev.get('project_name') or '未命名', ev.get('done') or 0, ev.get('total')))
    if ev.get('done_rows'):
        _names = '、'.join((x.get('name') or '')[:28] for x in ev['done_rows'][:4] if x.get('name'))
        if _names:
            bits.append('已完成：' + _names)
    if ev.get('deliverables'):
        bits.append('交付物：' + '；'.join(d[:80] for d in ev['deliverables'][:6]))
    if ev.get('progress'):
        bits.append('进展：' + '；'.join(t[:80] for t in ev['progress'][:3]))
    if ev.get('pending_rows'):
        bits.append('未完成：' + '、'.join('%s（%s）' % (x['label'], x['owner'] or '未指派') for x in ev['pending_rows'][:6]))
    if forced:
        bits.append('管理员强制结项（WBS 未全部完成）')
    if reason:
        bits.append('结项说明：' + reason)
    return '｜'.join(bits)


def _can_close(row):
    """结项权限：需求负责人、需求确认人、需求产品负责人、管理员。"""
    if not row or row['status'] in (STATUS_CLOSED, '已发布'):
        return False
    if _is_admin():
        return True
    me = _me()
    if _same_user(me, row['owner']) or _same_user(me, row['confirmer']):
        return True
    return any(_same_user(me, name) for name in _product_owner_aliases(row['product_code']))


@blueprint.route('/<int:order_id>/close', methods=['POST'])
def close(order_id):
    """结项：只分“完成”和“取消”两类，依据必须留痕。"""
    _ensure_tables()
    row = _get(order_id)
    if not row:
        abort(404)
    back = redirect(url_for('demand_order.detail', order_id=order_id))
    if row['status'] in (STATUS_CLOSED, '已发布'):
        flash('这条需求已经结项了，不用重复关闭', 'warning')
        return back
    if not _can_close(row):
        flash('只有需求负责人、需求确认人、产品负责人或管理员可以结项', 'error')
        return back
    version_no = (row['version_no'] or '').strip()
    if version_no:
        flash('工单已排入版本「%s / %s」，不能直接结项。请先到版本规划把需求移出版本，'
              '或在需求池标记不做' % (row['version_product'] or '未记录产品', version_no), 'error')
        return back

    ctype = (_form('close_type') or '').strip() or CLOSE_TYPE_CANCEL
    if ctype not in (CLOSE_TYPE_DONE, CLOSE_TYPE_CANCEL):
        flash('请选择结项类型：完成 或 取消', 'error')
        return back
    reason = (_form('close_reason') or '').strip()
    if len(reason) < 4:
        flash('请写清结项说明（至少 4 个字）：做完了什么，或为什么不做了', 'error')
        return back

    ev = _wbs_evidence(row)
    forced = False
    if ctype == CLOSE_TYPE_DONE:
        if not ev['total']:
            flash('这条需求没有关联 WBS 任务，不能按「完成」结项。'
                  '如果确实不做了，请选「取消」；如果还要做，请先到 WBS 导入该需求并派任务。', 'error')
            return back
        if ev['pending']:
            if not _is_admin():
                flash('还有 %d 个 WBS 任务未完成（%s），不能按「完成」结项。'
                      '请先在 WBS 把任务做到已完成；确实要强行结项请联系管理员。'
                      % (ev['pending'], '、'.join('%s·%s' % (x['label'], x['owner'] or '未指派')
                                                  for x in ev['pending_rows'][:4])), 'error')
                return back
            forced = True

    close_source = CLOSE_SOURCE_WBS if ctype == CLOSE_TYPE_DONE else CLOSE_SOURCE_MANUAL
    db = get_db()
    db.execute('UPDATE %s SET status=?, close_reason=?, close_source=?, close_type=?, close_force=?, '
               'close_prev_status=?, updated_at=? WHERE id=?'
               % _t(L_ORDERS),
               (STATUS_CLOSED, reason, close_source, ctype, 1 if forced else 0,
                (row['status'] or '').strip(), _now(), order_id))
    db.commit()
    try:
        from paste_images import bind_form as _paste_bind
        _paste_bind(request.form, 'demand', order_id, ('close_reason',))
    except Exception:
        pass
    label = '结项：完成' if ctype == CLOSE_TYPE_DONE else '结项：取消'
    _tl(order_id, label, _wbs_close_note(ev, reason, forced=forced))
    log_operation('demand_order', 'close',
                  '工单 %s 结项（%s）：%s' % (row['no'] or order_id, CLOSE_TYPE_LABELS.get(ctype, ctype), reason),
                  operator=_my_name())
    flash('已结项：%s' % CLOSE_TYPE_LABELS.get(ctype, ctype), 'success')
    return back


@blueprint.route('/<int:order_id>/reopen', methods=['POST'])
def reopen(order_id):
    """恢复结项：只有管理员能撤销，撤销后回到结项前的状态并留痕。"""
    _ensure_tables()
    row = _get(order_id)
    if not row:
        abort(404)
    back = redirect(url_for('demand_order.detail', order_id=order_id))
    if not _is_admin():
        flash('只有管理员可以恢复已结项的需求', 'error')
        return back
    if row['status'] != STATUS_CLOSED:
        flash('只有已关闭的需求才需要恢复', 'error')
        return back
    prev = (row['close_prev_status'] or '').strip()
    valid = [x for x in STATUS_FLOW if x != STATUS_CLOSED]
    if prev not in valid:
        prev = '方案已定'
    reason = (_form('reopen_reason') or '').strip() or '管理员恢复结项'
    db = get_db()
    db.execute('UPDATE %s SET status=?, close_reason="", close_source="", close_type="", '
               'close_force=0, close_prev_status="", updated_at=? WHERE id=?'
               % _t(L_ORDERS), (prev, _now(), order_id))
    db.commit()
    _tl(order_id, '恢复结项', '由「%s」恢复为「%s」：%s'
        % (CLOSE_TYPE_LABELS.get(close_type_of(row), '已关闭'), STATUS_LABELS.get(prev, prev), reason))
    log_operation('demand_order', 'reopen', '工单 %s 恢复为 %s：%s'
                  % (row['no'] or order_id, prev, reason), operator=_my_name())
    flash('已恢复为「%s」' % STATUS_LABELS.get(prev, prev), 'success')
    return back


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
    """v17 已迁出：转测准备与构建在 WBS，部门测试从已转测版本开始。"""
    _ensure_tables()
    flash('v17 已取消需求工单里的转测动作：构建/冒烟/转测准备请在 WBS 建交付任务，部门测试插件按版本接。', 'error')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='confirm'))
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
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='build'))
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
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='build'))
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
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='build'))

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
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='build'))


# ---------------------------------------------------------------- 需求完成确认（验收）
# 转测结论出来后不能直接入库：由需求方（提出人/牵头人）确认「这条需求是否真的被响应了」，
# 通过才进「验收通过」→ 入库；不通过退回开发重做。
def _reopen_after_rework(row, note):
    """验收退回不是只改需求状态：废测试、退版本、重开 WBS，否则旧证据还能再次发布。"""
    version_no = (row['version_no'] or '').strip()
    product = (row['version_product'] or row['product_code'] or '').strip()
    touched = {'batches': 0, 'version': '', 'tasks': 0}
    if version_no:
        # 1) 本版本所有未作废批次：旧结论失效，必须重新建批次。
        try:
            qdb = get_plugin_db('dept_testing')
            rows = qdb.execute(
                "SELECT id FROM dt_batches WHERE version_no=? AND COALESCE(product_code,'')=? "
                "AND status IN ('测试中','测试完成','已完成')",
                (version_no, product)).fetchall()
            for r in rows:
                qdb.execute("UPDATE dt_batches SET status='已作废', conclusion=?, updated_at=? WHERE id=?",
                            ('验收退回：%s' % (note or '需求闭环确认未达成'), _now(), r['id']))
            qdb.commit()
            touched['batches'] = len(rows)
        except Exception:
            pass
        # 2) 版本退回开发中，并撤回未完成的发布评审。
        try:
            vdb = get_plugin_db('version_plan')
            v = vdb.execute(
                "SELECT * FROM version_plan_versions WHERE version_no=? AND COALESCE(product_code,'')=?",
                (version_no, product)).fetchone()
            if v and (v['status'] or '') in ('测试中', '待发布评审'):
                vdb.execute(
                    "UPDATE version_plan_versions SET status='开发中', release_review_status='未提交', "
                    "release_reviewer='', release_review_by='', release_review_at='', "
                    "release_review_note=?, updated_at=? WHERE id=?",
                    ('验收退回自动撤回发布评审：%s' % (note or ''), _now(), v['id']))
                vdb.execute(
                    "UPDATE version_plan_releases SET status='草稿', updated_at=? "
                    "WHERE version_no=? AND COALESCE(product_code,'')=?",
                    (_now(), version_no, product))
                vdb.commit()
                touched['version'] = '开发中'
        except Exception:
            pass
    # 3) WBS 任务重开：已完成的任务退回进行中，保留原进度作为历史参考但不再算完成。
    demand_no = (row['no'] or ('D%d' % row['id'])).strip()
    try:
        wdb = _main_db()
        rows = wdb.execute(
            "SELECT id, status, progress FROM wbs_tasks WHERE TRIM(COALESCE(demand_no,''))=? "
            "AND COALESCE(version_no,'')=? "
            "AND (COALESCE(version_product,'')=? OR COALESCE(version_product,'')='') "
            "AND status NOT IN ('已取消')",
            (demand_no, version_no, product)).fetchall()
        for t in rows:
            prog = min(90, int(t['progress'] or 0))
            wdb.execute(
                "UPDATE wbs_tasks SET status='进行中', progress=?, "
                "remark=TRIM(COALESCE(remark,'') || ?) WHERE id=?",
                (prog, '\n[验收退回] %s %s' % (_now(), note or ''), t['id']))
        wdb.commit()
        touched['tasks'] = len(rows)
    except Exception:
        pass
    return touched


def _urge_target(loop, target):
    if target == 'version':
        v = loop['version']
        who = v['owner'] or '版本规划负责人'
        what = ('版本 %s' % v['version_no']) if v['version_no'] else '需求纳入版本'
        return '版本规划·%s' % who, what
    if target == 'wbs':
        w = loop['wbs']
        who = w['owners'] if w['has_tasks'] else 'WBS 负责人'
        what = w['project_name'] or 'WBS 开发任务'
        return 'WBS·%s' % who, what
    if target == 'test':
        q = loop['quality']
        who = q['owner'] or '部门测试负责人'
        what = q['batch_no'] or '本需求测试'
        return '部门测试·%s' % who, what
    return '', ''


@blueprint.route('/<int:order_id>/urge', methods=['POST'])
def urge(order_id):
    """在需求工单内催办版本规划/WBS/部门测试，只留时间线记录，不改对方数据。"""
    _ensure_tables()
    row = _get(order_id)
    if not _can_view(row):
        abort(403)
    if not _can_loop_confirm(row):
        flash('只有需求提出人、需求确认人、牵头人或管理员可以催办', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='confirm'))
    target = _form('target')
    if target not in ('version', 'wbs', 'test'):
        flash('催办对象只能是版本规划、WBS 或部门测试', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='confirm'))
    loop = _loop_info(row)
    who, what = _urge_target(loop, target)
    note = _form('urge_note')
    default_note = {
        'version': '请确认本条需求是否纳入版本，并回填计划版本与排期。',
        'wbs': '请更新开发任务负责人、进展和预计完成时间。',
        'test': '请安排本需求测试并回填测试结论。',
    }[target]
    note = note or default_note
    detail = '向%s催办「%s」：%s' % (who or '对应负责人', what or '对应条目', note)
    _tl(order_id, '催办', detail)
    log_operation('demand_order', 'urge',
                  '工单 %s 催办 %s' % (row['no'] or order_id, who or target), operator=_my_name())
    flash('已记录催办：%s。对方插件的数据不会被自动修改，请同步跟进。' % (who or '对应负责人'), 'success')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='confirm'))


@blueprint.route('/<int:order_id>/close_loop', methods=['POST'])
def close_loop(order_id):
    """旧版人工确认关闭入口：保留软着陆，不再写库，统一提示已改为自动关闭。"""
    row = _get(order_id)
    if not row:
        abort(404)
    flash('人工确认关闭已取消：需求在关联版本发布评审通过后自动关闭，不需要提出人再确认', 'warning')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='confirm'))


@blueprint.route('/<int:order_id>/accept', methods=['POST'])
def accept(order_id):
    """产品验收：判「有条件通过」时由产品负责人明确接受/不接受风险。"""
    _ensure_tables()
    row = _get(order_id)
    if row['status'] != '待验收确认' and not _is_admin():
        flash('只有「待验收确认」的工单能做产品验收（当前：%s）' % row['status'], 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='confirm'))
    if not _can_accept_order(row):
        flash('只有产品负责人、需求确认人或管理员可以做产品验收；关单由版本发布自动完成', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='confirm'))
    result = _form('result')
    note = _form('accept_note') or _form('close_note')
    if result not in ('pass', 'rework'):
        flash('请选择「接受风险并验收」或「不接受风险，退回重做」', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='confirm'))
    if not note:
        flash('验收结论必须写清楚：对照验收标准逐条说是否达成、接受/不接受什么风险', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='confirm'))
    allowed, reason, gate_token, gate_code = _wf_gate('demand_order.acceptance.confirm', row,
                                           'demand_order.test.passed')
    if not allowed:
        flash('产品验收被审批拦住：%s' % reason, 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='confirm'))
    loop = _loop_info(row)
    released = bool(loop['version']['included'] and loop['version']['released'])
    db = get_db()
    target = '验收通过' if result == 'pass' else '交付中'
    db.execute('UPDATE %s SET status=?, accept_result=?, accept_note=?, accept_by=?, accept_at=?, '
               'updated_at=? WHERE id=?' % _t(L_ORDERS),
               (target, '达成' if result == 'pass' else '未达成', note, _my_name(), _now(),
                _now(), order_id))
    if result != 'pass':
        db.execute('UPDATE %s SET superseded=1 WHERE order_id=?' % _t(L_TRANSFERS), (order_id,))
    db.commit()
    try:
        from plugins.version_plan.routes import sync_release_after_accept
        sync_release_after_accept(row['version_no'], row['version_product'])
    except Exception:
        pass
    _wf_gate_consume(gate_token, True, '验收结论 %s' % ('达成' if result == 'pass' else '未达成'))
    if result == 'pass':
        _tl(order_id, '产品验收通过（接受风险）' if loop['quality']['result'] == '有条件通过' else '产品验收通过',
            '%s｜版本：%s%s' % (note, loop['version']['summary'] or '未纳入版本',
                              '｜版本已发布，系统自动关闭' if released else '｜等待版本发布后自动关闭'))
    else:
        _tl(order_id, '验收未通过，退回开发', note)
    log_operation('demand_order', 'accept',
                  '工单 %s 产品验收%s' % (row['no'] or order_id, '通过' if result == 'pass' else '退回'),
                  operator=_my_name())
    _wf('demand_order.acceptance.passed', business_key=row['no'] or 'D%d' % order_id, title=row['title'],
        record_id=order_id, context={'no': row['no'], 'result': 'pass' if result == 'pass' else 'rework',
                                     'version_no': row['version_no'], 'accept_by': _my_name()})
    if result == 'pass':
        flash('产品验收已通过，验收记录已留痕；%s' % ('版本已发布，需求已自动关闭' if released else '版本发布评审通过后系统会自动关闭需求工单'), 'success')
    else:
        touched = _reopen_after_rework(row, note)
        flash('已标记不接受风险并退回：版本退回开发中，作废 %d 个旧批次，重开 %d 个 WBS 任务；'
              '修完后需重新转测、重新验收。' % (touched['batches'], touched['tasks']), 'success')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='confirm'))


@blueprint.route('/<int:order_id>/stock_in', methods=['POST'])
def stock_in(order_id):
    _ensure_tables()
    flash('v17 已取消需求工单的入库动作：版本发布由版本规划发布评审统一收口。', 'error')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='confirm'))
    row = _get(order_id)
    if row['status'] != '验收通过':
        flash('只有「验收通过」的工单才能申请入库（当前：%s）' % row['status'], 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='confirm'))
    if not _can_edit(row):
        flash('你没有申请入库的权限', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='confirm'))
    note = _form('stock_note')
    location = _form('stock_location')
    receiver = _form('stock_receiver')
    package = _form('package_path')
    if not location or not receiver or not package:
        flash('库位、接收人、包路径都要填（入库要能追到实物/文件落在哪）', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='confirm'))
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
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='confirm'))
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
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='delivery'))


@blueprint.route('/<int:order_id>/stock_out', methods=['POST'])
def stock_out(order_id):
    _ensure_tables()
    flash('v17 已取消需求工单的出库动作：版本发布由版本规划发布评审统一收口。', 'error')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='records'))
    row = _get(order_id)
    if row['status'] != '已入库':
        flash('只有「已入库」的工单才能申请出库（当前：%s）' % row['status'], 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='confirm'))
    if not _can_edit(row):
        flash('你没有申请出库的权限', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='confirm'))
    receiver = _form('out_receiver')
    destination = _form('out_destination')
    note = _form('out_note')
    if not receiver or not destination:
        flash('领用人和出库去向都要填（要能追到谁领走、去了哪里）', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='confirm'))
    vstatus, _vp = _version_state(row)
    if vstatus and vstatus not in ('已发布', '已归档'):
        flash('版本 %s 当前是「%s」，未发布不能出库' % (row['version_no'], vstatus), 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='confirm'))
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
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='confirm'))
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
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='delivery'))


@blueprint.route('/<int:order_id>/transfer/sync', methods=['POST'])
def transfer_sync(order_id):
    _ensure_tables()
    flash('v17 已取消外部质量系统拉取：测试结论在「部门测试」插件内记录。', 'error')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='confirm'))
    row = _get(order_id)
    tr = _transfer_of(order_id)
    if not tr or not tr['round_id']:
        flash('这张工单还没有发起过转测', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='build'))
    try:
        token = _qt_token()
        d = _qt_call('GET', '/api/rounds/%s' % tr['round_id'], token)
    except RuntimeError as e:
        flash('拉取失败：%s' % e, 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='build'))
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
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='build'))


@blueprint.route('/<int:order_id>/transfer/confirm', methods=['POST'])
def transfer_confirm(order_id):
    _ensure_tables()
    flash('v17 已取消转测结论人工确认：部门测试完成后直接写回「待验收确认」。', 'error')
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='confirm'))
    row = _get(order_id)
    tr = _transfer_of(order_id)
    if row['status'] != '转测中' or not tr:
        flash('只有「转测中」的工单才能确认结论', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='build'))
    if not _can_edit(row):
        flash('你没有确认转测结论的权限', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='build'))
    result = _form('result')
    note = _form('confirm_note')
    if result not in ('pass', 'reject'):
        flash('请选择通过或退回', 'error')
        return redirect(url_for('demand_order.detail', order_id=order_id, tab='build'))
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
    return redirect(url_for('demand_order.detail', order_id=order_id, tab='build'))


# ---------------------------------------------------------------- 我的 / 导出
def _export_query():
    """导出用的筛选：与列表的字段筛选一致（q/产品/优先级/版本/负责人/状态）。
    队列与状态视图是页面内的待办口径，导出按“当前字段筛选的全部数据”取，
    避免导出结果与截图条数对不上时无法解释。"""
    q = (request.args.get('q') or '').strip()
    product = (request.args.get('product') or '').strip()
    priority = (request.args.get('priority') or '').strip()
    version = (request.args.get('version') or '').strip()
    version_product, version_no = _split_version_filter(version)
    owner = (request.args.get('owner') or '').strip()
    status = (request.args.get('status') or '').strip()
    close_source = (request.args.get('close_source') or '').strip()
    if close_source not in CLOSE_SOURCE_LABELS:
        close_source = ''
    where, args = [], []
    if q:
        where.append('(title LIKE ? OR no LIKE ? OR customer_name LIKE ? OR description LIKE ?)')
        args.extend(['%%%s%%' % q] * 4)
    if product:
        where.append('product_code=?')
        args.append(product)
    if priority:
        where.append('priority=?')
        args.append(priority)
    if version_no:
        where.append('version_no=?')
        args.append(version_no)
        if version_product:
            where.append('product_code=?')
            args.append(version_product)
        elif product:
            where.append('product_code=?')
            args.append(product)
    if owner:
        where.append('owner=?')
        args.append(owner)
    if status:
        where.append('status=?')
        args.append(status)
    if close_source:
        where.append('close_source=?')
        args.append(close_source)
    sql = 'SELECT * FROM %s' % _t(L_ORDERS)
    if where:
        sql += ' WHERE ' + ' AND '.join(where)
    sql += ' ORDER BY id DESC'
    return get_db().execute(sql, args).fetchall()


def _export_rows(rows):
    names = {p['code']: p['name'] for p in _product_options(active_only=False)}
    out = []
    for r in rows:
        _nk = ''
        try:
            _nk = (r['node_key'] or '') if 'node_key' in r.keys() else ''
        except Exception:
            _nk = ''
        c = _demand_table_view(r, names, node_key=_nk)
        prod = c['product_name']
        if r['product_code'] and prod != r['product_code']:
            prod = '%s（%s）' % (prod, r['product_code'])
        out.append([
            r['no'] or '待编号', r['title'] or '', prod, r['priority'] or '',
            r['demand_type'] or '', r['source'] or '', r['customer_name'] or '',
            c['contact_name'] if c['contact_name'] != '—' else '',
            STATUS_LABELS.get(r['status'] or '', r['status'] or ''),
            c['adopted_label'], c['response_main'] + ('（%s）' % c['response_sub'] if c['response_sub'] else ''),
            c['closed_label'],
            r['version_no'] or '', r['level'] or '',
            _display_name(r['owner'] or ''), _display_name(r['scheme_owner'] or ''),
            _display_name(r['test_plan_owner'] or ''),
            r['expected_date'] or '', r['complete_date'] or '',
            (r['description'] or '').replace('\r', ''), (r['acceptance'] or '').replace('\r', ''),
            (r['remark'] or '').replace('\r', '') if 'remark' in r.keys() else '',
            r['created_at'] or '', r['updated_at'] or '',
        ])
    return out


EXPORT_HEADERS = ['工单号', '需求标题', '产品', '优先级', '需求类型', '需求来源', '需求单位/客户',
                  '联络人', '业务状态', '是否采纳', '版本响应', '是否闭环', '版本号', '方案等级',
                  '需求负责人', '方案负责人', '测试方案确认人', '期望完成', '计划完成',
                  '需求描述', '验收标准', '备注', '创建时间', '更新时间']


def _xlsx_bytes(headers, rows, sheet_name, widths=None):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_name[:31]
    head_fill = PatternFill('solid', fgColor='EAF0FA')
    for i, h in enumerate(headers, 1):
        cell = ws.cell(row=1, column=i, value=h)
        cell.font = Font(name='微软雅黑', size=10, bold=True, color='1F3355')
        cell.fill = head_fill
        cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
    for r in rows:
        ws.append([('' if v is None else v) for v in r])
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            cell.font = Font(name='微软雅黑', size=10)
            cell.alignment = Alignment(vertical='top', wrap_text=True)
    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = 'A1:%s%d' % (get_column_letter(len(headers)), max(1, len(rows) + 1))
    widths = widths or []
    for i in range(1, len(headers) + 1):
        w = widths[i - 1] if i - 1 < len(widths) else 16
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.row_dimensions[1].height = 30
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@blueprint.route('/export.xlsx')
def export_xlsx():
    _ensure_tables()
    rows = [r for r in _export_query() if _can_view(r)]
    data = _xlsx_bytes(EXPORT_HEADERS, _export_rows(rows), '需求工单',
                      widths=[16, 34, 18, 8, 10, 14, 18, 12, 12, 9, 26, 9, 12, 9, 11, 11, 13, 12, 12, 46, 40, 28, 19, 19])
    name = '需求工单_%s.xlsx' % datetime.now().strftime('%Y%m%d_%H%M')
    return send_file(io.BytesIO(data), as_attachment=True, download_name=name,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@blueprint.route('/<int:order_id>/timeline.html')
def timeline_html(order_id):
    """单条需求的流转记录导出：流程档案 + 原始时间线，独立 HTML，可直接发人。"""
    _ensure_tables()
    row = _get(order_id)
    if not row:
        abort(404)
    if not _can_view(row):
        abort(403)
    steps = _step_records(order_id)
    timeline = _timeline(order_id)
    esc = html_escape
    pname = {p['code']: p['name'] for p in _product_options(active_only=False)}.get(row['product_code'] or '', '')
    title = '%s %s' % (row['no'] or ('#' + str(row['id'])), row['title'] or '')

    def kv(label, value):
        return '<div class="kv"><span>%s</span><b>%s</b></div>' % (esc(label), esc(value or '—'))

    parts = []
    parts.append('<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">')
    parts.append('<title>%s · 流转记录</title>' % esc(title))
    parts.append('''<style>
body{margin:0;background:#f4f7fb;color:#172033;font:15px/1.65 "微软雅黑","Microsoft YaHei",sans-serif}
.page{max-width:1000px;margin:0 auto;padding:28px 24px 48px}
.head{background:#fff;border:1px solid #e3eaf5;border-radius:14px;padding:22px 26px;margin-bottom:16px}
.head .no{font-size:13px;color:#2455d6;font-weight:700;letter-spacing:.4px}
.head h1{margin:6px 0 4px;font-size:24px;line-height:1.35}
.head p{margin:0;color:#5d6d84;font-size:13.5px}
.grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px 20px;margin-top:18px;padding-top:18px;border-top:1px dashed #e3eaf5}
.kv span{display:block;font-size:12px;color:#5d6d84}
.kv b{display:block;font-size:14.5px;margin-top:3px;word-break:break-word}
.card{background:#fff;border:1px solid #e3eaf5;border-radius:14px;padding:20px 24px;margin-bottom:16px}
.card h2{margin:0 0 4px;font-size:17px;display:flex;align-items:center;gap:8px}
.card h2 .idx{width:24px;height:24px;border-radius:8px;background:#eef3ff;color:#2455d6;font-size:12px;display:inline-flex;align-items:center;justify-content:center}
.card .sub{margin:0 0 14px;color:#5d6d84;font-size:12.5px}
.step{border:1px solid #e8eef7;border-radius:11px;padding:14px 16px;margin-bottom:12px;background:#fbfdff}
.step .t{display:flex;justify-content:space-between;gap:12px;font-weight:700}
.step .t small{font-weight:400;color:#5d6d84}
.step .meta{color:#5d6d84;font-size:12.5px;margin-top:3px}
.step table{width:100%;border-collapse:collapse;margin-top:10px;font-size:13.5px}
.step th,.step td{border:1px solid #e6edf7;padding:7px 9px;text-align:left;vertical-align:top}
.step th{background:#f6f9fe;color:#43536b;width:130px}
.step .log{margin-top:10px;background:#fff;border:1px dashed #dbe4f0;border-radius:9px;padding:9px 12px;font-size:13px}
.tl{list-style:none;margin:0;padding:0}
.tl li{border-left:2px solid #cfe0ff;padding:0 0 14px 16px;position:relative}
.tl li:before{content:"";position:absolute;left:-6px;top:4px;width:8px;height:8px;border-radius:50%;background:#2455d6}
.tl b{font-size:14px}
.tl span{color:#5d6d84;font-size:12.5px;margin-left:8px}
.tl p{margin:4px 0 0;color:#43536b;font-size:13px;white-space:pre-wrap}
.empty{color:#7b8aa0;padding:18px;text-align:center;font-size:14px}
.foot{color:#7b8aa0;font-size:12px;text-align:center;margin-top:8px}
@media print{body{background:#fff}.card,.head{box-shadow:none;break-inside:avoid}.page{padding:0}}
</style></head><body><div class="page">''')
    parts.append('<div class="head"><span class="no">%s</span><h1>%s</h1><p>%s · 需求流转记录 · 导出时间 %s</p><div class="grid">' % (
        esc(row['no'] or ('#' + str(row['id']))), esc(row['title'] or ''),
        esc(STATUS_LABELS.get(row['status'] or '', row['status'] or '')), esc(datetime.now().strftime('%Y-%m-%d %H:%M'))))
    parts.append(kv('产品', pname or row['product_code'] or '—'))
    parts.append(kv('优先级', row['priority'] or '—'))
    parts.append(kv('需求单位', row['customer_name'] or '—'))
    parts.append(kv('需求负责人', _display_name(row['owner'] or '')))
    parts.append(kv('需求确认人', _display_name(row['confirmer'] or '')))
    parts.append(kv('期望完成', row['expected_date'] or '—'))
    parts.append(kv('版本号', row['version_no'] or '—'))
    parts.append(kv('方案等级', row['level'] or '未定'))
    parts.append('</div></div>')

    parts.append('<div class="card"><h2><span class="idx">1</span>需求内容</h2><p class="sub">登记时的原始描述与验收标准，后续方案与用例以此为准。</p>')
    parts.append('<div class="kv"><span>需求描述</span><b style="white-space:pre-wrap">%s</b></div>' % esc(row['description'] or '—'))
    parts.append('<div class="kv" style="margin-top:12px"><span>验收标准</span><b style="white-space:pre-wrap">%s</b></div>' % esc(row['acceptance'] or '—'))
    parts.append('</div>')

    if (row['status'] or '') == STATUS_CLOSED:
        ctype = close_type_of(dict(row))
        parts.append('<div class="card"><h2><span class="idx">★</span>结项依据</h2>'
                     '<p class="sub">这条需求是怎么收尾的：谁关的、凭什么关。</p>')
        parts.append('<div class="kv"><span>结项类型</span><b>%s</b></div>'
                     % esc(CLOSE_TYPE_LABELS.get(ctype, '已关闭') + ('（管理员强制）' if (row['close_force'] or 0) else '')))
        parts.append('<div class="kv" style="margin-top:10px"><span>关闭来源</span><b>%s</b></div>'
                     % esc(CLOSE_SOURCE_LABELS.get((row['close_source'] or '').strip(), row['close_source'] or '—')))
        if row['close_reason']:
            parts.append('<div class="kv" style="margin-top:10px"><span>结项说明</span><b style="white-space:pre-wrap">%s</b></div>'
                         % esc(row['close_reason']))
        _close_tl = next((t for t in reversed(timeline) if (t['action'] or '').strip() in ('结项：完成', '结项：取消')), None)
        if _close_tl and _close_tl['detail']:
            parts.append('<div class="kv" style="margin-top:10px"><span>WBS 交付依据</span><b style="white-space:pre-wrap">%s</b></div>'
                         % esc(_close_tl['detail']))
        parts.append('</div>')

    parts.append('<div class="card"><h2><span class="idx">2</span>流程档案</h2><p class="sub">按节点顺序记录谁提交、谁审批、提交了什么。</p>')
    if not steps:
        parts.append('<div class="empty">还没有流程档案。</div>')
    for i, s in enumerate(steps, 1):
        parts.append('<div class="step"><div class="t"><span>%d. %s</span><small>%s · %s</small></div>' % (
            i, esc(s.get('step_name') or s.get('action') or '流程节点'),
            esc(s.get('status_label') or s.get('approval_status') or ''), esc(s.get('completed_at') or s.get('created_at') or '')))
        meta = []
        if s.get('submitter'):
            meta.append('提交人：' + _display_name(s['submitter']))
        if s.get('approver_names'):
            meta.append('审批人：' + '、'.join([x for x in s['approver_names'] if x]))
        if s.get('mode_label'):
            meta.append(s['mode_label'])
        if meta:
            parts.append('<div class="meta">%s</div>' % esc(' · '.join(meta)))
        if s.get('payload'):
            parts.append('<table>')
            for k, v in s['payload'].items():
                parts.append('<tr><th>%s</th><td>%s</td></tr>' % (esc(STEP_PAYLOAD_LABELS.get(k, k)),
                                                                    esc(v if v not in (None, '') else '—')))
            parts.append('</table>')
        if s.get('decision_note'):
            parts.append('<div class="log">审批意见：%s</div>' % esc(s['decision_note']))
        for a in s.get('approval_log') or []:
            parts.append('<div class="log"><b>%s</b> · %s · %s<br>%s</div>' % (
                esc(a.get('assignee') or ''), esc(a.get('decision') or ''), esc(a.get('at') or ''),
                esc(a.get('comment') or '未填写意见')))
        parts.append('</div>')
    parts.append('</div>')

    parts.append('<div class="card"><h2><span class="idx">3</span>原始时间线</h2><p class="sub">系统落库的每一次动作，按时间倒序。</p><ul class="tl">')
    if not timeline:
        parts.append('<div class="empty">还没有记录。</div>')
    for t in timeline:
        parts.append('<li><b>%s</b><span>%s · %s</span>%s</li>' % (
            esc(t['action'] or ''), esc(t['created_at'] or ''), esc(_display_name(t['operator'] or '')),
            ('<p>%s</p>' % esc(t['detail'])) if t['detail'] else ''))
    parts.append('</ul></div>')
    parts.append('<div class="foot">业务高效运转系统 · 需求工单流转记录 · %s</div></div></body></html>' % esc(title))
    return Response(''.join(parts), mimetype='text/html; charset=utf-8',
                    headers={'Content-Disposition': "inline; filename=timeline_%d.html" % order_id})


@blueprint.route('/my')
def my():
    """旧“我的需求”入口：v17.9.9.0 起合并到需求总览，保留跳转兼容旧链接。"""
    return redirect(url_for('demand_order.overview', tab='my'))


# ---------------------------------------------------------------- 工作台待办契约
def my_todos(db, username):
    """待我处理的需求工单：与列表 todo 队列共用 _todo_action_for 口径。"""
    u = (username or '').strip()
    if not u:
        return []
    try:
        # 本插件是独立库（data/demand_order.db），平台传进来的是主库连接，
        # 这里必须换成插件自己的库，否则永远查不到待办。
        from plugin_system import get_plugin_db
        _db = get_plugin_db(PID) or db
        _ensure_tables()
        cond, cond_args = _todo_sql_condition()
        rows = _db.execute('SELECT * FROM %s WHERE status NOT IN (?, ?) AND %s ORDER BY id DESC'
                           % (_t(L_ORDERS), cond), (STATUS_CLOSED, '已发布') + tuple(cond_args)).fetchall()
    except Exception:
        return []
    todos = []
    for r in rows:
        status = r['status'] or ''
        who = _todo_action_for(r)
        if not who:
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
            'url': '/demand_orders/%d?tab=%s&return_to=/demand_orders/overview?tab=my' % (
                r['id'],
                'overview' if status == STATUS_NEW else
                ('scheme' if status in ('待方案', '方案已定') else
                 ('test_design' if status == STATUS_TEST_PLAN else 'confirm'))),
        })
    order = {'overdue': 0, 'soon': 1, 'near': 2, 'later': 3, 'none': 4}
    todos.sort(key=lambda x: (order.get(x['level'], 9), x['days_left'] if x['days_left'] is not None else 9999))
    return todos


# ---------------------------------------------------------------- 全局搜索契约
def global_search(q, username):
    """需求工单搜索：先按关键字召回，再用 _can_view 做关系人/产品负责人过滤。"""
    q = (q or '').strip()
    if len(q) < 2:
        return []
    db = get_plugin_db(PID) or get_db()
    _ensure_tables()
    _gs_sql, _gs_args = listkit.like_any(q, ['no', 'title', 'customer_name', 'description'])
    try:
        rows = db.execute(
            'SELECT * FROM %s WHERE %s ORDER BY id DESC LIMIT 40' % (_t(L_ORDERS), _gs_sql),
            tuple(_gs_args)).fetchall()
    finally:
        try:
            db.close()
        except Exception:
            pass
    out = []
    for r in rows:
        if not _can_view(r):
            continue
        out.append({
            'type': '需求工单',
            'title': '%s %s' % (r['no'] or ('#' + str(r['id'])), r['title'] or ''),
            'subtitle': ' · '.join(x for x in (
                r['product_code'] or '', r['status'] or '',
                ('负责人 ' + (r['owner'] or r['scheme_owner'] or '')) if (r['owner'] or r['scheme_owner']) else ''
            ) if x),
            'url': '/demand_orders/%d' % r['id'],
        })
        if len(out) >= 8:
            break
    return out


# ==================== 数据开放（OpenAPI v1，只读） ====================
# 《插件开发规范》§13：插件自带两个只读接口，平台 AI 与报表工具按逻辑表名读取。
#   GET /demand_orders/__openapi/datasets -> 声明数据集、字段与行数
#   GET /demand_orders/__openapi/rows?table=&limit=&offset= -> 分页取行
# 平台侧在进程内直接调用视图函数，不经过 HTTP、不校验登录；外部直接访问仍受平台登录守卫。
OPENAPI_TABLES = [
    ('demand_order_orders', '需求工单', [
        'id', 'no', 'title', 'source', 'product_code', 'customer_name', 'demand_type', 'priority',
        'level', 'status', 'owner', 'scheme_owner', 'test_plan_owner', 'version_no', 'version_product',
        'proposer', 'raised_at', 'expected_date', 'review_result', 'review_mode', 'confirmer',
        'lead_group', 'dev_group', 'complete_date', 'accept_result', 'wbs_project_id', 'wbs_task_count',
        'close_reason', 'close_source', 'created_by', 'created_at', 'updated_at']),
    ('demand_order_schemes', '实现方案', [
        'id', 'order_id', 'level', 'decider', 'dev_plan', 'change_scope', 'self_test_points',
        'qa_test_points', 'scheme_output_date', 'dev_done_date', 'test_date', 'test_scope',
        'test_plan_note', 'note', 'is_current', 'locked_by', 'locked_at', 'test_plan_owner',
        'test_plan_output_date', 'test_plan_locked_at']),
    ('demand_order_timeline', '流转记录', [
        'id', 'order_id', 'action', 'detail', 'operator', 'created_at']),
    ('demand_order_steps', '审批步骤', [
        'id', 'order_id', 'action', 'action_label', 'from_status', 'to_status', 'submitter',
        'submitted_at', 'approval_status', 'decided_by', 'decided_at', 'decision_note', 'created_at']),
    ('demand_order_transfers', '转测交接', [
        'id', 'order_id', 'campaign_id', 'round_id', 'campaign_name', 'req_item_id', 'point_count',
        'last_stage', 'last_status', 'last_pass_rate', 'last_conclusion', 'last_sync_at',
        'superseded', 'pushed_by', 'created_at']),
    ('demand_order_attachments', '附件', [
        'id', 'order_id', 'field', 'filename', 'original_name', 'size', 'uploaded_by', 'uploaded_at']),
]


def _openapi_conn():
    """开放接口专用连接：显式取本插件库，不依赖当前请求的 endpoint 路由。"""
    return get_plugin_db(PID)


@blueprint.route('/__openapi/datasets')
def openapi_datasets():
    _ensure_tables()
    con = _openapi_conn()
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


@blueprint.route('/__openapi/rows')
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
    _ensure_tables()
    name = _t(logical)
    con = _openapi_conn()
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
    """平台管理员看到的待评审需求总量。"""
    try:
        n = db.execute("SELECT COUNT(*) c FROM %s WHERE status='待评审'" % _t(L_ORDERS)).fetchone()['c']
    except Exception:
        n = 0
    return [{
        'key': 'demand_pending_review',
        'name': '需求评审',
        'count': int(n or 0),
        'url': '/demand_orders?status=待评审',
        'icon': '📝',
        'note': '状态为「待评审」的需求工单',
    }]
