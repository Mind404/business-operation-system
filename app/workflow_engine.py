# -*- coding: utf-8 -*-
"""平台级流程内核：以 SpiffWorkflow 为执行层，平台负责审批任务、待办、动作回调与审计。

设计边界：
- 流程定义存平台主库，实例钉住定义版本；
- 插件业务数据仍在各自库，平台只保存 record_id / business_key / 上下文快照；
- 审批任务由平台生成，审批通过后由 manualTask 动作节点回调插件；
- 动作失败时实例停在 error，可人工重试，不把“审批通过”直接当成“业务已生效”。
"""
try:
    from timeutil import now_str as _bos_now
    from timeutil import today_str as _bos_today
    from timeutil import fmt as bos_fmt
    from timeutil import TS as BOS_TS
except ImportError:
    from app.timeutil import now_str as _bos_now, today_str as _bos_today, fmt as bos_fmt, TS as BOS_TS
import copy
import hashlib
import hmac
import importlib
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta

from flask import current_app, has_request_context, session

# v17.8.3.0 启动加速：SpiffWorkflow 会连带导入 numpy，冷启动约 1-2 秒。
# 平台登录、需求池、版本规划等页面并不需要流程引擎，改为首次真正发起/推进审批时再加载。
BpmnWorkflow = None
BpmnParser = None
BpmnWorkflowSerializer = None
TaskState = None
SPIFF_AVAILABLE = None
_SPIFF_ERROR = ''
_SPIFF_LOCK = threading.Lock()


def ensure_spiff():
    """按需加载流程引擎；未安装时给出可读错误，不影响平台其他模块启动。"""
    global BpmnWorkflow, BpmnParser, BpmnWorkflowSerializer, TaskState
    global SPIFF_AVAILABLE, _SPIFF_ERROR
    if SPIFF_AVAILABLE is True:
        return True
    if SPIFF_AVAILABLE is False:
        raise RuntimeError('SpiffWorkflow 未安装：%s' % _SPIFF_ERROR)
    with _SPIFF_LOCK:
        if SPIFF_AVAILABLE is True:
            return True
        if SPIFF_AVAILABLE is False:
            raise RuntimeError('SpiffWorkflow 未安装：%s' % _SPIFF_ERROR)
        try:
            from SpiffWorkflow.bpmn import BpmnWorkflow as _BpmnWorkflow
            from SpiffWorkflow.bpmn.parser import BpmnParser as _BpmnParser
            from SpiffWorkflow.bpmn.serializer.workflow import BpmnWorkflowSerializer as _Serializer
            from SpiffWorkflow.task import TaskState as _TaskState
            BpmnWorkflow = _BpmnWorkflow
            BpmnParser = _BpmnParser
            BpmnWorkflowSerializer = _Serializer
            TaskState = _TaskState
            SPIFF_AVAILABLE = True
            return True
        except Exception as _spiff_err:  # pragma: no cover
            _SPIFF_ERROR = str(_spiff_err)
            SPIFF_AVAILABLE = False
            raise RuntimeError('SpiffWorkflow 未安装：%s' % _SPIFF_ERROR)

BPMN_NS = 'http://www.omg.org/spec/BPMN/20100524/MODEL'
XSI_NS = 'http://www.w3.org/2001/XMLSchema-instance'
SERVICE_NODE_TYPES = {'action'}
APPROVAL_NODE_TYPES = {'approval'}
NODE_TYPES = {'start', 'end', 'approval', 'action', 'exclusive', 'parallel'}


def _now():
    return _bos_now()


def _today():
    return datetime.now().strftime('%Y-%m-%d')


def _connect(db=None):
    if db is not None:
        return db
    con = sqlite3.connect(current_app.config['DATABASE'], timeout=30.0)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA busy_timeout = 30000')
    return con


WORKFLOW_SCHEMA = """
CREATE TABLE IF NOT EXISTS wf_definitions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    def_key TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    category TEXT DEFAULT '通用',
    description TEXT DEFAULT '',
    enabled INTEGER DEFAULT 1,
    current_version INTEGER DEFAULT 0,
    created_by TEXT DEFAULT '系统',
    created_at TEXT DEFAULT (datetime('now','localtime')),
    updated_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS wf_definition_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    def_key TEXT NOT NULL,
    version INTEGER NOT NULL,
    name TEXT NOT NULL,
    graph_json TEXT NOT NULL,
    bpmn_xml TEXT NOT NULL,
    checksum TEXT,
    published_by TEXT DEFAULT '系统',
    published_at TEXT DEFAULT (datetime('now','localtime')),
    UNIQUE(def_key, version)
);
CREATE INDEX IF NOT EXISTS idx_wf_def_versions ON wf_definition_versions(def_key, version);
CREATE TABLE IF NOT EXISTS wf_instances (
    id TEXT PRIMARY KEY,
    def_key TEXT NOT NULL,
    def_version INTEGER NOT NULL,
    plugin_id TEXT DEFAULT 'platform',
    event_key TEXT DEFAULT '',
    record_type TEXT DEFAULT '',
    record_id TEXT DEFAULT '',
    business_key TEXT DEFAULT '',
    title TEXT DEFAULT '',
    initiator_id INTEGER,
    initiator_name TEXT DEFAULT '',
    status TEXT DEFAULT 'running',
    current_node TEXT DEFAULT '',
    decision TEXT DEFAULT '',
    context_json TEXT DEFAULT '{}',
    -- v16.0.2.0：发起时命中的规则快照，规则改名/改条件后仍能说清"这一单当初按哪条规则走"
    rule_id INTEGER DEFAULT 0,
    rule_name TEXT DEFAULT '',
    rule_conditions TEXT DEFAULT '',
    workflow_json TEXT DEFAULT '',
    last_error TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now','localtime')),
    updated_at TEXT DEFAULT (datetime('now','localtime')),
    ended_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_wf_instances_status ON wf_instances(status, updated_at);
CREATE INDEX IF NOT EXISTS idx_wf_instances_business ON wf_instances(plugin_id, record_type, record_id);
CREATE TABLE IF NOT EXISTS wf_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    instance_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    spiff_task_id TEXT DEFAULT '',
    name TEXT DEFAULT '',
    assignee_id INTEGER,
    assignee_name TEXT DEFAULT '',
    candidate_role TEXT DEFAULT '',
    mode TEXT DEFAULT 'single',
    status TEXT DEFAULT 'pending',
    decision TEXT DEFAULT '',
    comment TEXT DEFAULT '',
    due_at TEXT DEFAULT '',
    parent_task_id INTEGER DEFAULT 0,
    is_sign INTEGER DEFAULT 0,
    sign_position TEXT DEFAULT '',
    sign_note TEXT DEFAULT '',
    reminded_at TEXT DEFAULT '',
    require_comment INTEGER DEFAULT 0,
    require_attachment INTEGER DEFAULT 0,
    checklist_json TEXT DEFAULT '[]',
    required_count INTEGER DEFAULT 0,
    attachment_path TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now','localtime')),
    completed_at TEXT,
    FOREIGN KEY (instance_id) REFERENCES wf_instances(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_wf_tasks_assignee ON wf_tasks(assignee_id, status, due_at);
CREATE INDEX IF NOT EXISTS idx_wf_tasks_role ON wf_tasks(candidate_role, status, due_at);
CREATE INDEX IF NOT EXISTS idx_wf_tasks_instance ON wf_tasks(instance_id, status);
-- v14 平台审批门禁：审批通过后发放一次性“放行条”，插件凭条执行受控动作。
-- 审批状态（wf_instances.status）与执行状态（execution_status）分开记录：
-- 审批通过但执行失败时，这里保留 failed，业务侧可重试，不会把“审批通过”当成“业务已完成”。
CREATE TABLE IF NOT EXISTS wf_gate_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token TEXT NOT NULL UNIQUE,
    plugin_id TEXT NOT NULL,
    action_key TEXT NOT NULL,
    event_key TEXT DEFAULT '',
    record_type TEXT DEFAULT '',
    record_id TEXT DEFAULT '',
    business_key TEXT DEFAULT '',
    instance_id TEXT DEFAULT '',
    status TEXT DEFAULT 'issued',              -- issued / used / revoked / expired
    issued_to INTEGER,
    issued_to_name TEXT DEFAULT '',
    issued_at TEXT DEFAULT (datetime('now','localtime')),
    expires_at TEXT DEFAULT '',
    used_at TEXT,
    used_by INTEGER,
    used_by_name TEXT DEFAULT '',
    execution_status TEXT DEFAULT 'pending',  -- pending / succeeded / failed
    result_json TEXT DEFAULT '{}',
    revoke_reason TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now','localtime')),
    updated_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_wf_gate_lookup
    ON wf_gate_tokens(plugin_id, action_key, record_type, record_id, status);
CREATE INDEX IF NOT EXISTS idx_wf_gate_instance ON wf_gate_tokens(instance_id, status);
CREATE TABLE IF NOT EXISTS wf_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    instance_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    actor_id INTEGER,
    actor_name TEXT DEFAULT '',
    detail_json TEXT DEFAULT '{}',
    prev_hash TEXT DEFAULT '',
    hash TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_wf_events_instance ON wf_events(instance_id, seq);
CREATE TABLE IF NOT EXISTS wf_subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plugin_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    action TEXT NOT NULL,
    filter_json TEXT DEFAULT '{}',
    enabled INTEGER DEFAULT 1,
    created_at TEXT DEFAULT (datetime('now','localtime')),
    UNIQUE(plugin_id, event_type, action)
);
CREATE TABLE IF NOT EXISTS wf_outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    instance_id TEXT NOT NULL,
    event_id INTEGER,
    target_plugin TEXT NOT NULL,
    action TEXT NOT NULL,
    payload_json TEXT DEFAULT '{}',
    status TEXT DEFAULT 'pending',
    retry_count INTEGER DEFAULT 0,
    next_retry_at TEXT DEFAULT '',
    last_error TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now','localtime')),
    updated_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_wf_outbox_status ON wf_outbox(status, next_retry_at);
CREATE TABLE IF NOT EXISTS wf_triggers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    def_key TEXT NOT NULL UNIQUE,
    plugin_id TEXT NOT NULL,
    event_key TEXT NOT NULL,
    mode TEXT DEFAULT 'confirm',
    enabled INTEGER DEFAULT 1,
    scope_type TEXT NOT NULL DEFAULT 'all',
    scope_value TEXT NOT NULL DEFAULT '',
    -- v16.0.2.0 按事定条件：同一节点+同一范围可以有多条规则，靠条件区分
    rule_name TEXT NOT NULL DEFAULT '',
    conditions_json TEXT NOT NULL DEFAULT '',
    condition_sig TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 0,
    created_by TEXT DEFAULT '系统',
    created_at TEXT DEFAULT (datetime('now','localtime')),
    updated_at TEXT DEFAULT (datetime('now','localtime')),
    UNIQUE(plugin_id, event_key, scope_type, scope_value, condition_sig)
);
CREATE INDEX IF NOT EXISTS idx_wf_triggers_event ON wf_triggers(plugin_id, event_key, enabled, scope_type);
-- v16.0.2.0：状态变更节点清单落库。v13 基线没有插件清单规范，事件只在进程内注册，
-- 重启/多进程就丢；落库后审批中心才能稳定列出"有哪些节点可配规则"。
CREATE TABLE IF NOT EXISTS wf_event_registry (
    event_key TEXT PRIMARY KEY,
    plugin_id TEXT NOT NULL,
    label TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    icon TEXT NOT NULL DEFAULT '',
    record_type TEXT NOT NULL DEFAULT '',
    meta_json TEXT NOT NULL DEFAULT '{}',
    enabled INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS wf_trigger_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger_id INTEGER,
    def_key TEXT NOT NULL,
    plugin_id TEXT NOT NULL,
    event_key TEXT NOT NULL,
    record_type TEXT DEFAULT '',
    record_id TEXT DEFAULT '',
    business_key TEXT DEFAULT '',
    title TEXT DEFAULT '',
    context_json TEXT DEFAULT '{}',
    initiator_id INTEGER,
    initiator_name TEXT DEFAULT '',
    status TEXT DEFAULT 'pending',
    instance_id TEXT DEFAULT '',
    handled_by TEXT DEFAULT '',
    handled_at TEXT,
    created_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_wf_queue_status ON wf_trigger_queue(status, created_at);
CREATE TABLE IF NOT EXISTS wf_event_policies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plugin_id TEXT NOT NULL,
    event_key TEXT NOT NULL,
    policy TEXT NOT NULL DEFAULT 'block',
    updated_by TEXT DEFAULT '',
    updated_at TEXT DEFAULT (datetime('now','localtime')),
    UNIQUE(plugin_id, event_key)
);
CREATE TABLE IF NOT EXISTS wf_settings (
    key TEXT PRIMARY KEY,
    value TEXT DEFAULT '',
    updated_by TEXT DEFAULT '',
    updated_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE TABLE IF NOT EXISTS wf_event_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plugin_id TEXT NOT NULL,
    event_key TEXT NOT NULL,
    business_key TEXT DEFAULT '',
    title TEXT DEFAULT '',
    context_json TEXT DEFAULT '{}',
    matched INTEGER DEFAULT 0,
    mode TEXT DEFAULT 'unmatched',
    instance_id TEXT DEFAULT '',
    queue_id INTEGER,
    created_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_wf_event_log_key ON wf_event_log(plugin_id, event_key, created_at);
CREATE TABLE IF NOT EXISTS wf_notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    username TEXT DEFAULT '',
    display_name TEXT DEFAULT '',
    plugin_id TEXT DEFAULT 'workflow',
    event_key TEXT DEFAULT '',
    title TEXT DEFAULT '',
    body TEXT DEFAULT '',
    url TEXT DEFAULT '',
    instance_id TEXT DEFAULT '',
    business_key TEXT DEFAULT '',
    read_at TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_wf_notifications_user ON wf_notifications(user_id, read_at, created_at);
CREATE INDEX IF NOT EXISTS idx_wf_notifications_instance ON wf_notifications(instance_id, user_id, event_key);
"""


_INIT_LOCK = threading.Lock()
_INITIALIZED_PATHS = set()

def _db_identity(con):
    try:
        rows = con.execute('PRAGMA database_list').fetchall()
        return rows[0][2] if rows else ''
    except Exception:
        return ''

def event_meta_snapshot(key, meta):
    """事件元数据存库格式：除 key/plugin/label 外的信息全部塞 meta_json。"""
    payload = {k: v for k, v in (meta or {}).items() if k not in ('key', 'plugin', 'label')}
    return payload


def persist_events_to_db(db):
    """把进程内注册的事件写进 wf_event_registry，重启后仍能列出。"""
    if not _EVENT_META:
        return 0
    n = 0
    for key, meta in list(_EVENT_META.items()):
        db.execute(
            'INSERT INTO wf_event_registry (event_key, plugin_id, label, description, icon, record_type, meta_json, enabled, updated_at) '
            "VALUES (?,?,?,?,?,?,?,1,datetime('now','localtime')) "
            'ON CONFLICT(event_key) DO UPDATE SET plugin_id=excluded.plugin_id, label=excluded.label, '
            'description=excluded.description, icon=excluded.icon, record_type=excluded.record_type, '
            "meta_json=excluded.meta_json, updated_at=datetime('now','localtime')",
            (key, meta.get('plugin') or '', meta.get('label') or key, meta.get('description') or '',
             meta.get('icon') or '', meta.get('record_type') or '',
             json.dumps(event_meta_snapshot(key, meta), ensure_ascii=False)))
        n += 1
    db.commit()
    return n


def load_events_from_db(db):
    """启动时把库里的节点清单装回进程内注册表，供目录/规则页直接使用。"""
    try:
        rows = db.execute('SELECT * FROM wf_event_registry WHERE enabled=1').fetchall()
    except Exception:
        return 0
    n = 0
    for row in rows:
        key = row['event_key']
        if key in _EVENT_META:
            continue
        try:
            meta = json.loads(row['meta_json'] or '{}')
        except Exception:
            meta = {}
        meta.update({'key': key, 'plugin': row['plugin_id'], 'label': row['label'],
                     'description': row['description'] or '', 'icon': row['icon'] or '◆',
                     'record_type': row['record_type'] or ''})
        _EVENT_META[key] = meta
        n += 1
    return n


_TRIGGERS_DDL_V2 = """
CREATE TABLE wf_triggers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    def_key TEXT NOT NULL UNIQUE,
    plugin_id TEXT NOT NULL,
    event_key TEXT NOT NULL,
    mode TEXT DEFAULT 'confirm',
    enabled INTEGER DEFAULT 1,
    scope_type TEXT NOT NULL DEFAULT 'all',
    scope_value TEXT NOT NULL DEFAULT '',
    rule_name TEXT NOT NULL DEFAULT '',
    conditions_json TEXT NOT NULL DEFAULT '',
    condition_sig TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 0,
    created_by TEXT DEFAULT '系统',
    created_at TEXT DEFAULT (datetime('now','localtime')),
    updated_at TEXT DEFAULT (datetime('now','localtime')),
    UNIQUE(plugin_id, event_key, scope_type, scope_value, condition_sig)
)
"""


def migrate_triggers_v2(db):
    """把 v15 的"一个范围一条规则"扩成"同范围多条条件规则"。

    SQLite 不能就地改 UNIQUE 约束，只能重建表；旧行原样搬过去，
    condition_sig 留空，行为与升级前完全一致（等价于"无条件规则"）。
    """
    try:
        row = db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='wf_triggers'").fetchone()
        ddl = (row[0] if row else '') or ''
    except Exception:
        return False
    if not ddl or 'condition_sig' in ddl:
        return False
    cols = [r[1] for r in db.execute('PRAGMA table_info(wf_triggers)').fetchall()]
    legacy = [c for c in ('def_key', 'plugin_id', 'event_key', 'mode', 'enabled', 'scope_type',
                          'scope_value', 'created_by', 'created_at', 'updated_at') if c in cols]
    db.execute('ALTER TABLE wf_triggers RENAME TO wf_triggers_v1')
    db.executescript(_TRIGGERS_DDL_V2)
    db.execute('INSERT INTO wf_triggers (%s, condition_sig) SELECT %s, \'\' FROM wf_triggers_v1'
               % (', '.join(legacy), ', '.join(legacy)))
    db.execute('DROP TABLE wf_triggers_v1')
    db.execute('CREATE INDEX IF NOT EXISTS idx_wf_triggers_event '
               'ON wf_triggers(plugin_id, event_key, enabled, scope_type)')
    db.commit()
    return True


def init_tables(db=None, force=False):
    con = _connect(db)
    # v13.6.3：流程页 before_request 每次都会调用本函数。原实现每次执行
    # 通知去重 DELETE + 建索引 + 流水清理，在 1.8 万通知下会长时间持有写锁，
    # 并发登录/写入就会 database is locked。进程内每库只做一次完整初始化。
    path = _db_identity(con)
    if not force and path and path in _INITIALIZED_PATHS:
        return con
    with _INIT_LOCK:
        if not force and path and path in _INITIALIZED_PATHS:
            return con
        con.executescript(WORKFLOW_SCHEMA)
        # v16.0.2.0：老库把 wf_triggers 重建成可承载条件规则的结构（幂等）
        try:
            load_events_from_db(con)
            persist_events_to_db(con)
        except Exception as _e2:
            try:
                current_app.logger.warning('事件清单落库/装载失败：%s', _e2)
            except Exception:
                pass
        try:
            migrate_triggers_v2(con)
        except Exception as _e:
            try:
                current_app.logger.warning('wf_triggers 条件规则迁移失败：%s', _e)
            except Exception:
                pass
        # v13.9：老库补加签/超时字段。SQLite 的 ALTER TABLE 不支持 IF NOT EXISTS，
        # 这里按 PRAGMA 结果幂等补齐，失败只记日志，不阻断审批入口。
        try:
            cols = {r[1] for r in con.execute('PRAGMA table_info(wf_tasks)').fetchall()}
            for name, ddl in (
                ('parent_task_id', 'INTEGER DEFAULT 0'),
                ('is_sign', 'INTEGER DEFAULT 0'),
                ('sign_position', "TEXT DEFAULT ''"),
                ('sign_note', "TEXT DEFAULT ''"),
                ('reminded_at', "TEXT DEFAULT ''"),
                ('require_comment', 'INTEGER DEFAULT 0'),
                ('require_attachment', 'INTEGER DEFAULT 0'),
                ('checklist_json', "TEXT DEFAULT '[]'"),
                ('required_count', 'INTEGER DEFAULT 0'),
                ('rule_id', 'INTEGER DEFAULT 0'),
                ('rule_name', "TEXT DEFAULT ''"),
                ('rule_conditions', "TEXT DEFAULT ''"),
                ('attachment_path', "TEXT DEFAULT ''"),
            ):
                if name not in cols:
                    con.execute('ALTER TABLE wf_tasks ADD COLUMN %s %s' % (name, ddl))
            inst_cols = {r[1] for r in con.execute('PRAGMA table_info(wf_instances)').fetchall()}
            for name, ddl in (
                ('event_key', "TEXT DEFAULT ''"),
                ('rule_id', 'INTEGER DEFAULT 0'),
                ('rule_name', "TEXT DEFAULT ''"),
                ('rule_conditions', "TEXT DEFAULT ''"),
            ):
                if name not in inst_cols:
                    con.execute('ALTER TABLE wf_instances ADD COLUMN %s %s' % (name, ddl))
            con.commit()
        except Exception as e:
            print('[workflow] v13.9 字段补齐失败：%s' % e)
            con.rollback()
    con.commit()
    # v13.5：同一流程模板 + 同一业务单号只允许一个未结束实例。
    # 用部分唯一索引兜住并发上报的 check-then-insert 竞态；老库若已有重复数据，
    # 建索引会失败，此时降级为无索引并打印告警，不阻断系统启动。
    try:
        con.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_wf_open_business "
                    "ON wf_instances(def_key, business_key) "
                    "WHERE business_key<>'' AND status IN ('running','waiting','error')")
        con.commit()
    except sqlite3.IntegrityError as e:
        print('[workflow] 未创建业务单号唯一索引（存在历史重复实例）：%s' % e)
        con.rollback()
    # v13.6：通知幂等索引，兜住并发写入的 check-then-insert 竞态。
    try:
        con.execute(
            "DELETE FROM wf_notifications WHERE id NOT IN ("
            "SELECT MAX(id) FROM wf_notifications WHERE instance_id<>'' AND event_key<>'' "
            "GROUP BY instance_id, user_id, event_key) "
            "AND instance_id<>'' AND event_key<>''")
        con.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_wf_notification_instance_event "
            "ON wf_notifications(instance_id, user_id, event_key) "
            "WHERE instance_id<>'' AND event_key<>''")
        con.commit()
    except Exception as e:
        print('[workflow] 通知幂等索引未创建：%s' % e)
        con.rollback()
    try:
        prune_event_log(con)
    except Exception as e:
        print('[workflow] 事件流水清理跳过：%s' % e)
    if path:
        _INITIALIZED_PATHS.add(path)
    return con


# v13.6 事件流水保留策略：默认保留 180 天，且最多 50 万条。
# 每次进程首次初始化触发一次（内部按自然日节流），不放在每个请求里跑。
_EVENT_LOG_KEEP_DAYS = 180
_EVENT_LOG_MAX_ROWS = 500000
_last_event_log_prune = ''


def prune_event_log(db, keep_days=None, max_rows=None, force=False):
    """清理超期/超量 wf_event_log；返回删除条数。

    - 先删除早于保留天数的行；
    - 若总量仍超过上限，再按 id 从旧到新删除多余行。
    同一个进程每个自然日只真正执行一次（force=True 可绕过，供测试/手动维护）。
    """
    global _last_event_log_prune
    keep_days = int(_EVENT_LOG_KEEP_DAYS if keep_days is None else keep_days)
    max_rows = int(_EVENT_LOG_MAX_ROWS if max_rows is None else max_rows)
    today = datetime.now().strftime('%Y-%m-%d')
    if not force and _last_event_log_prune == today:
        return 0
    deleted = 0
    cutoff = (datetime.now() - timedelta(days=max(1, keep_days))).strftime('%Y-%m-%d %H:%M:%S')
    cur = db.execute('DELETE FROM wf_event_log WHERE created_at < ?', (cutoff,))
    deleted += max(0, cur.rowcount or 0)
    if max_rows > 0:
        row = db.execute('SELECT COUNT(*) c FROM wf_event_log').fetchone()
        total = row['c'] if hasattr(row, 'keys') else row[0]
        if total > max_rows:
            extra = total - max_rows
            cur = db.execute(
                'DELETE FROM wf_event_log WHERE id IN ('
                'SELECT id FROM wf_event_log ORDER BY id ASC LIMIT ?)', (extra,))
            deleted += max(0, cur.rowcount or 0)
    db.commit()
    _last_event_log_prune = today
    return deleted


# ============================================================
# 定义校验 / BPMN 生成
# ============================================================

def _clean_id(raw, prefix='n'):
    s = re.sub(r'[^A-Za-z0-9_\-]', '_', str(raw or '').strip())
    if not s or not re.match(r'^[A-Za-z_]', s):
        s = prefix + '_' + s
    return s[:80]


def _node_map(definition):
    return {n.get('id'): n for n in definition.get('nodes', []) if n.get('id')}


def validate_definition(definition):
    if not isinstance(definition, dict):
        raise ValueError('流程定义必须是 JSON 对象')
    key = str(definition.get('key') or '').strip()
    name = str(definition.get('name') or '').strip()
    if not key or not re.match(r'^[a-z0-9][a-z0-9_\-]{1,60}$', key):
        raise ValueError('def_key 只能使用小写字母、数字、下划线、短横线，长度 2-61')
    if not name:
        raise ValueError('流程名称不能为空')
    nodes = definition.get('nodes')
    if not isinstance(nodes, list) or len(nodes) < 2:
        raise ValueError('至少需要两个节点（开始 + 结束）')
    ids = set()
    for n in nodes:
        if not isinstance(n, dict):
            raise ValueError('节点必须是对象')
        nid = str(n.get('id') or '').strip()
        if not nid or nid in ids:
            raise ValueError('节点 id 不能为空且不能重复：%s' % nid)
        if not re.match(r'^[A-Za-z_][A-Za-z0-9_\-]{0,79}$', nid):
            raise ValueError('节点 id 只能使用字母、数字、下划线、短横线，且必须以字母或下划线开头：%s' % nid)
        ids.add(nid)
        ntype = n.get('type')
        if ntype not in NODE_TYPES:
            raise ValueError('节点 %s 的 type 不支持：%s' % (nid, ntype))
        if ntype == 'approval':
            rule = n.get('assignee') or {'type': 'initiator'}
            if not isinstance(rule, dict) or rule.get('type') not in ('initiator', 'user', 'role', 'record_field', 'project_participants'):
                raise ValueError('节点 %s 的审批人规则不合法' % nid)
            mode = n.get('mode') or 'single'
            if mode not in ('single', 'any', 'countersign', 'quota'):
                raise ValueError('节点 %s 的审批模式不支持：%s' % (nid, mode))
        if ntype == 'action':
            if not n.get('action'):
                raise ValueError('动作节点 %s 缺少 action' % nid)
            if not n.get('plugin'):
                n['plugin'] = 'platform'
    starts = [n for n in nodes if n.get('type') == 'start']
    ends = [n for n in nodes if n.get('type') == 'end']
    if len(starts) != 1:
        raise ValueError('必须有且只有一个开始节点')
    if not ends:
        raise ValueError('至少需要一个结束节点')
    # next 目标存在性
    for n in nodes:
        nxt = n.get('next')
        if isinstance(nxt, dict):
            for v in nxt.values():
                if v and str(v) not in ids:
                    raise ValueError('节点 %s 的 next 指向不存在的节点：%s' % (n.get('id'), v))
        elif isinstance(nxt, str) and nxt and nxt not in ids:
            raise ValueError('节点 %s 的 next 指向不存在的节点：%s' % (n.get('id'), nxt))
        if n.get('type') != 'end' and not nxt:
            raise ValueError('节点 %s 缺少 next' % n.get('id'))
        if n.get('type') == 'approval':
            if not isinstance(nxt, dict):
                raise ValueError('审批节点 %s 的 next 必须是 approve/reject 映射' % n.get('id'))
            for need in ('approve', 'reject'):
                if need not in nxt:
                    raise ValueError('审批节点 %s 的 next 缺少 %s 分支' % (n.get('id'), need))
    # 简单可达性：从 start 出发
    reachable = set()
    queue = [starts[0].get('id')]
    while queue:
        cur = queue.pop(0)
        if cur in reachable:
            continue
        reachable.add(cur)
        node = next((x for x in nodes if x.get('id') == cur), None)
        if not node:
            continue
        nxt = node.get('next')
        targets = list(nxt.values()) if isinstance(nxt, dict) else ([nxt] if isinstance(nxt, str) else [])
        for t in targets:
            if t and t not in reachable:
                queue.append(t)
    missing = ids - reachable
    if missing:
        raise ValueError('存在从开始节点不可达的节点：%s' % ', '.join(sorted(missing)))
    return definition


def _build_bpmn(definition):
    import xml.etree.ElementTree as ET
    ET.register_namespace('bpmn', BPMN_NS)
    ET.register_namespace('xsi', XSI_NS)
    key = definition['key']
    version = int(definition.get('version') or 1)
    process_id = 'Process_%s_%s' % (_clean_id(key, 'p'), version)
    root = ET.Element('{%s}definitions' % BPMN_NS, {
        'id': 'Definitions_%s' % process_id,
        'targetNamespace': 'http://bpmn.io/schema/bpmn',
    })
    proc = ET.SubElement(root, '{%s}process' % BPMN_NS, {'id': process_id, 'isExecutable': 'true'})
    nodes = definition.get('nodes', [])
    nmap = _node_map(definition)

    def tag(name):
        return '{%s}%s' % (BPMN_NS, name)

    def add_flow(fid, src, tgt, condition=None):
        f = ET.SubElement(proc, tag('sequenceFlow'), {
            'id': _clean_id(fid, 'flow'), 'sourceRef': _clean_id(src), 'targetRef': _clean_id(tgt)
        })
        if condition:
            c = ET.SubElement(f, tag('conditionExpression'), {
                '{%s}type' % XSI_NS: 'bpmn:tFormalExpression'
            })
            c.text = condition
        return f

    # 节点
    for n in nodes:
        nid = _clean_id(n['id'])
        ntype = n['type']
        if ntype == 'start':
            ET.SubElement(proc, tag('startEvent'), {'id': nid, 'name': n.get('name') or '开始'})
        elif ntype == 'end':
            ET.SubElement(proc, tag('endEvent'), {'id': nid, 'name': n.get('name') or '结束'})
        elif ntype == 'approval':
            ET.SubElement(proc, tag('userTask'), {'id': nid, 'name': n.get('name') or '审批'})
        elif ntype == 'action':
            ET.SubElement(proc, tag('manualTask'), {'id': nid, 'name': n.get('name') or '平台动作'})
        elif ntype == 'exclusive':
            ET.SubElement(proc, tag('exclusiveGateway'), {'id': nid, 'name': n.get('name') or '条件分支'})
        elif ntype == 'parallel':
            ET.SubElement(proc, tag('parallelGateway'), {'id': nid, 'name': n.get('name') or '并行'})

    # 连线：显式 flows 优先；否则按 next 生成
    explicit = definition.get('flows')
    if isinstance(explicit, list) and explicit:
        for i, f in enumerate(explicit):
            add_flow(f.get('id') or 'flow_%s' % i, f.get('from'), f.get('to'), f.get('condition'))
    else:
        for n in nodes:
            nxt = n.get('next')
            if not nxt:
                continue
            if isinstance(nxt, str):
                add_flow('flow_%s_%s' % (n['id'], nxt), n['id'], nxt)
            elif isinstance(nxt, dict):
                # 审批/动作节点多出口：自动插入排他网关，用 decision 条件分流
                gw = _clean_id(n['id'] + '_gw')
                if gw not in [x.get('id') for x in nodes]:
                    ET.SubElement(proc, tag('exclusiveGateway'), {'id': gw, 'name': (n.get('name') or n['id']) + ' · 分支'})
                add_flow('flow_%s_%s' % (n['id'], gw), n['id'], gw)
                for decision, target in nxt.items():
                    if not target:
                        continue
                    cond = "decision == '%s'" % str(decision).replace("'", "\\'")
                    add_flow('flow_%s_%s_%s' % (n['id'], decision, target), gw, target, cond)
    xml = ET.tostring(root, encoding='utf-8', xml_declaration=True).decode('utf-8')
    return process_id, xml


# ============================================================
# 动作注册
# ============================================================
_ACTION_HANDLERS = {}
_ACTION_META = {}


def register_action(name, handler, label=None, plugin='platform'):
    """插件注册动作：handler(ctx) -> dict|None；ctx 含 db/instance/node/task/decision/context。"""
    if not name or not callable(handler):
        raise ValueError('动作名和 handler 必填')
    _ACTION_HANDLERS[name] = handler
    _ACTION_META[name] = {'label': label or name, 'plugin': plugin or 'platform'}


def registered_actions():
    return sorted(_ACTION_HANDLERS.keys())


def action_options():
    """供管理端/简易设计器下拉展示；元数据可被插件覆盖。"""
    return [
        {'key': key, 'label': _ACTION_META.get(key, {}).get('label') or key,
         'plugin': _ACTION_META.get(key, {}).get('plugin') or 'platform'}
        for key in sorted(_ACTION_HANDLERS.keys())
    ]


# ============================================================
# 状态变更节点注册（v13.3）
# 插件在启动时声明「哪些业务状态变化值得走审批」，平台据此生成节点目录，
# 管理员在流程管理里把节点绑定到流程模板，业务人员在工作台发起或由系统自动发起。
# ============================================================
_EVENT_META = {}

EVENT_MODES = {
    'confirm': '人工确认后发起',
    'auto': '状态变更时自动发起',
}

# 审批规则适用范围：一个状态变更点 × 一个范围 = 一条生效规则
SCOPE_TYPES = {
    'all': '全部（默认规则）',
    'product': '指定产品',
    'project_type': '指定项目类型',
}
SCOPE_CONTEXT_KEYS = {
    'product': ('product_code', 'product', 'product_name'),
    'project_type': ('project_type',),
}


def register_event(plugin_id, key, label, description='', icon='', record_type='',
                   context_fields=None, default_steps=None, plugin_name='',
                   write_back=None, on_reject=None, on_withdraw=None,
                   node_kind='', default_policy=''):
    """插件注册一个状态变更节点。

    plugin_id: 插件 ID，如 wbs
    key: 节点键，建议 `<plugin>.<对象>.<动作>`，如 wbs.project.created
    label: 业务人员看到的名字，如「项目创建」
    description: 一句话说明什么时候触发
    record_type/record_id: 触发时对应插件内的业务记录类型，便于回跳
    context_fields: 会带进流程上下文的字段说明，如 [{'key':'owner','label':'项目负责人'}]
    default_steps: 一键生成默认审批流程时使用的步骤
    write_back: v13.5 审批写回动作 {'key':..., 'label':..., 'plugin':...}；
                一键生成的默认流程会自动在「通过」分支挂上该动作。
                只有注册了写回动作的节点，才会被视为「可托管审批」的节点。
    on_reject: v13.5 审批驳回时的写回动作 {'key':..., 'label':..., 'plugin':...}；
               流程末端为「驳回」时由引擎调用，避免业务单据永远停在待审批。
    node_kind: v13.9 节点属性。'gate'=必须先审批再落地；'notify'=只做知会。
               不填时按是否有 write_back 推断：有写回=gate，无写回=notify。
    default_policy: v13.9 未配置规则时的默认策略。gate 默认 block（拦截并提示），
                    notify 默认 pass（直通并留痕）。管理员可在节点页单独覆盖。
    on_withdraw: v13.9 发起人撤回后调用的动作，用于把业务单据退回草稿/已撤回。
    """
    plugin_id = str(plugin_id or '').strip()
    key = str(key or '').strip()
    if not plugin_id or not key or not label:
        raise ValueError('插件、节点键、节点名称都不能为空')
    kind = str(node_kind or '').strip().lower()
    if kind not in ('gate', 'notify'):
        kind = 'gate' if isinstance(write_back, dict) and write_back.get('key') else 'notify'
    policy = str(default_policy or '').strip().lower()
    if policy not in ('block', 'pass'):
        policy = 'block' if kind == 'gate' else 'pass'
    _EVENT_META[key] = {
        'key': key,
        'plugin': plugin_id,
        'label': label,
        'description': description or '',
        'icon': icon or '◆',
        'record_type': record_type or '',
        'context_fields': list(context_fields or []),
        'default_steps': list(default_steps or []),
        'plugin_name': plugin_name or plugin_id,
        'write_back': dict(write_back) if isinstance(write_back, dict) else None,
        'on_reject': dict(on_reject) if isinstance(on_reject, dict) else None,
        'on_withdraw': dict(on_withdraw) if isinstance(on_withdraw, dict) else None,
        'node_kind': kind,
        'default_policy': policy,
    }


def registered_events():
    return sorted(_EVENT_META.keys())


def event_options():
    """扁平列表，供设计器下拉使用（保持插件注册顺序，贴合业务先后）。"""
    return [dict(_EVENT_META[k]) for k in _EVENT_META]


def _plugin_display_name(plugin_id, fallback=''):
    if fallback and fallback != plugin_id:
        return fallback
    try:
        import plugin_system
        man = plugin_system.plugin_manifest(plugin_id) or {}
        return man.get('name') or plugin_id
    except Exception:
        return plugin_id


def event_catalog(db=None):
    """按插件分组的节点目录：[{plugin_id, plugin_name, icon, events:[...]}]。"""
    groups = {}
    triggers = {}
    policies = {}
    if db is not None:
        try:
            for row in db.execute(
                    'SELECT t.*, d.name AS def_name, d.current_version AS def_version, '
                    'd.enabled AS def_enabled '
                    'FROM wf_triggers t LEFT JOIN wf_definitions d ON d.def_key=t.def_key').fetchall():
                _t = dict(row)
                # v16.0.2.0：列表页要能一眼看出这条规则卡的是什么条件
                try:
                    _conds = parse_conditions(_t.get('conditions_json'))
                except Exception:
                    _conds = []
                _t['conditions'] = _conds
                _t['condition_text'] = conditions_text(_conds)
                triggers.setdefault((row['plugin_id'], row['event_key']), []).append(_t)
        except Exception:
            triggers = {}
        try:
            for row in db.execute('SELECT * FROM wf_event_policies').fetchall():
                policies[(row['plugin_id'], row['event_key'])] = dict(row)
        except Exception:
            policies = {}
    for key in _EVENT_META:
        meta = _EVENT_META[key]
        pid = meta['plugin']
        g = groups.setdefault(pid, {
            'plugin_id': pid,
            'plugin_name': _plugin_display_name(pid, meta.get('plugin_name')),
            'icon': meta['icon'],
            'events': [],
        })
        ev = dict(meta)
        rules = triggers.get((pid, key)) or []
        trg = rules[0] if rules else None
        ev['trigger'] = trg
        ev['rules'] = rules
        ev['rule_count'] = len(rules)
        ev['managed'] = any(int(r.get('enabled') or 0) and int(r.get('def_enabled') or 0) for r in rules)
        wb = (meta.get('write_back') or {}).get('key') or ''
        ev['managed_ready'] = bool(ev['managed'] and wb)
        override = policies.get((pid, key)) or {}
        ev['policy'] = override.get('policy') or meta.get('default_policy') or ('block' if meta.get('node_kind') == 'gate' else 'pass')
        ev['policy_default'] = meta.get('default_policy') or ('block' if meta.get('node_kind') == 'gate' else 'pass')
        ev['policy_overridden'] = bool(override.get('policy'))
        ev['policy_label'] = '未配置则拦截' if ev['policy'] == 'block' else '未配置则直通'
        ev['kind_label'] = '门禁节点' if meta.get('node_kind') == 'gate' else '知会节点'
        g['events'].append(ev)
    return sorted(groups.values(), key=lambda x: x['plugin_id'])



def _policy_override(db, plugin_id, event_key):
    try:
        row = db.execute(
            'SELECT * FROM wf_event_policies WHERE plugin_id=? AND event_key=?',
            (str(plugin_id or ''), str(event_key or ''))).fetchone()
        return dict(row) if row else None
    except Exception:
        return None


def event_policy(db, plugin_id, event_key):
    """v13.9 节点未配置规则时的生效策略（block/pass）。"""
    meta = get_event(event_key)
    if not meta or meta.get('plugin') != plugin_id:
        return {'policy': 'block', 'default': 'block', 'source': 'missing'}
    default = meta.get('default_policy') or ('block' if meta.get('node_kind') == 'gate' else 'pass')
    override = _policy_override(db, plugin_id, event_key)
    return {
        'policy': (override or {}).get('policy') or default,
        'default': default,
        'source': 'manual' if override else 'default',
        'kind': meta.get('node_kind') or '',
    }


def set_event_policy(db, plugin_id, event_key, policy, actor=''):
    """管理员覆盖节点未配置策略；传空/auto 时删除覆盖，回到推荐默认。"""
    meta = get_event(event_key)
    if not meta or meta.get('plugin') != plugin_id:
        raise ValueError('状态变更节点不存在或与插件不匹配')
    policy = str(policy or '').strip().lower()
    if policy in ('', 'auto', 'default'):
        db.execute('DELETE FROM wf_event_policies WHERE plugin_id=? AND event_key=?',
                   (plugin_id, event_key))
        db.commit()
        return event_policy(db, plugin_id, event_key)
    if policy not in ('block', 'pass'):
        raise ValueError('策略只能是 block 或 pass')
    db.execute(
        "INSERT INTO wf_event_policies (plugin_id, event_key, policy, updated_by, updated_at) "
        "VALUES (?,?,?,?,datetime('now','localtime')) "
        "ON CONFLICT(plugin_id, event_key) DO UPDATE SET policy=excluded.policy, "
        "updated_by=excluded.updated_by, updated_at=datetime('now','localtime')",
        (plugin_id, event_key, policy, actor or ''))
    db.commit()
    return event_policy(db, plugin_id, event_key)


def get_setting(db, key, default=''):
    try:
        row = db.execute('SELECT value FROM wf_settings WHERE key=?', (str(key),)).fetchone()
        return row['value'] if row and row['value'] not in (None, '') else default
    except Exception:
        return default


def set_setting(db, key, value, actor=''):
    db.execute(
        "INSERT INTO wf_settings (key, value, updated_by, updated_at) "
        "VALUES (?,?,?,datetime('now','localtime')) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
        "updated_by=excluded.updated_by, updated_at=datetime('now','localtime')",
        (str(key), str(value), actor or ''))
    db.commit()
    return str(value)


def timeout_hours(db):
    try:
        return max(1, min(240, int(get_setting(db, 'timeout_hours', '24'))))
    except Exception:
        return 24


def retention_days(db):
    try:
        return max(7, min(3650, int(get_setting(db, 'retention_days', '180'))))
    except Exception:
        return 180



def register_manifest_events(plugin_id, manifest):
    """把 manifest['workflow']['events'] 中未在代码里注册的节点补登记。

    - 代码里已经 register_event 的节点优先，绝不用 manifest 的空壳覆盖真实元数据；
    - 支持字符串（只有 key）或字典（key/label/description/context_fields/default_steps 等）；
    - 外部服务型插件可以只声明 manifest，再通过 /workflow/api/plugin-events 上报事件。
    """
    workflow = (manifest or {}).get('workflow') or {}
    items = workflow.get('events') or []
    registered = 0
    for item in items:
        if isinstance(item, str):
            key = item.strip()
            meta = {}
        elif isinstance(item, dict):
            key = str(item.get('key') or '').strip()
            meta = item
        else:
            continue
        if not key or key in _EVENT_META:
            continue
        label = str(meta.get('label') or key.split('.')[-1] or key)
        register_event(
            plugin_id=plugin_id,
            key=key,
            label=label,
            description=meta.get('description') or '由插件 manifest 声明的业务状态节点',
            icon=meta.get('icon') or '◆',
            record_type=meta.get('record_type') or '',
            context_fields=meta.get('context_fields') or [],
            default_steps=meta.get('default_steps') or [],
            plugin_name=(manifest or {}).get('name') or plugin_id,
            write_back=meta.get('write_back'),
            on_reject=meta.get('on_reject'),
            on_withdraw=meta.get('on_withdraw'),
            node_kind=meta.get('node_kind') or meta.get('kind') or '',
            default_policy=meta.get('default_policy') or '',
        )
        registered += 1
    return registered


def plugin_event_token(plugin_id):
    """外部插件上报事件用的稳定令牌（由平台 SECRET_KEY 派生，不落库）。"""
    try:
        from flask import current_app
        secret = str(current_app.config.get('SECRET_KEY') or '')
    except Exception:
        secret = ''
    return hmac.new(secret.encode('utf-8'),
                    ('plugin-event:' + str(plugin_id or '').strip()).encode('utf-8'),
                    hashlib.sha256).hexdigest()


def verify_plugin_event_token(plugin_id, token):
    expected = plugin_event_token(plugin_id)
    return bool(token) and hmac.compare_digest(str(token), expected)

def get_event(event_key):
    return dict(_EVENT_META.get(str(event_key or '').strip()) or {})


def _scope_value_from_context(scope_type, context):
    for key in SCOPE_CONTEXT_KEYS.get(scope_type, ()):
        value = (context or {}).get(key)
        if value not in (None, ''):
            return str(value).strip()
    return ''


CONDITION_OPS = ('eq', 'ne', 'in', 'gt', 'gte', 'lt', 'lte', 'contains', 'exists')
CONDITION_OP_LABELS = {
    'eq': '等于', 'ne': '不等于', 'in': '属于', 'gt': '大于', 'gte': '大于等于',
    'lt': '小于', 'lte': '小于等于', 'contains': '包含', 'exists': '有值',
}
CONDITION_FIELD_HINTS = ('level', 'priority', 'order_type', 'amount', 'product', 'project_type', 'req_type')


def _dig(context, field):
    """按 a.b 路径取值；取不到返回 None（不抛异常，条件规则不能拖垮业务上报）。"""
    cur = context or {}
    for part in str(field or '').split('.'):
        if isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
    return cur


def _as_number(value):
    try:
        return float(str(value).strip())
    except Exception:
        return None


def condition_match(conditions, context):
    """条件列表全部命中才算命中（AND 语义）。空条件 = 恒真。"""
    if not conditions:
        return True
    ctx = dict(context or {})
    for cond in conditions:
        field = str((cond or {}).get('field') or '').strip()
        op = str((cond or {}).get('op') or 'eq').strip().lower()
        expect = (cond or {}).get('value')
        actual = _dig(ctx, field)
        if op not in CONDITION_OPS:
            return False
        if op == 'exists':
            ok = actual not in (None, '')
        elif op == 'eq':
            ok = str(actual if actual is not None else '') == str(expect if expect is not None else '')
        elif op == 'ne':
            ok = str(actual if actual is not None else '') != str(expect if expect is not None else '')
        elif op == 'in':
            options = expect if isinstance(expect, (list, tuple)) else \
                [x.strip() for x in str(expect or '').split(',') if x.strip()]
            ok = str(actual if actual is not None else '') in [str(x) for x in options]
        elif op == 'contains':
            ok = str(expect or '') in str(actual if actual is not None else '')
        else:  # gt / gte / lt / lte
            a, b = _as_number(actual), _as_number(expect)
            if a is None or b is None:
                ok = False
            else:
                ok = {'gt': a > b, 'gte': a >= b, 'lt': a < b, 'lte': a <= b}[op]
        if not ok:
            return False
    return True


def parse_conditions(raw):
    """把库里存的 JSON / 表单传来的列表统一成条件列表，脏数据一律当空条件。"""
    if raw in (None, '', '[]'):
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return []
    if not isinstance(raw, list):
        return []
    out = []
    for c in raw:
        if not isinstance(c, dict):
            continue
        field = str(c.get('field') or '').strip()
        if not field:
            continue
        op = str(c.get('op') or 'eq').strip().lower()
        out.append({'field': field, 'op': op if op in CONDITION_OPS else 'eq',
                    'value': c.get('value')})
    return out


def conditions_sig(conditions):
    """条件指纹：同范围多条规则靠它区分，唯一约束也用它兜底。"""
    if not conditions:
        return ''
    normalized = sorted(
        [(str(c.get('field') or ''), str(c.get('op') or 'eq'), str(c.get('value') or ''))
         for c in conditions])
    return hashlib.sha1(json.dumps(normalized, ensure_ascii=False).encode('utf-8')).hexdigest()[:16]


def conditions_text(conditions):
    """给页面/日志用的一句话摘要。"""
    if not conditions:
        return '全部单据'
    parts = []
    for c in conditions:
        parts.append('%s %s %s' % (c.get('field') or '',
                                   CONDITION_OP_LABELS.get(c.get('op') or 'eq', c.get('op')),
                                   c.get('value') if c.get('value') is not None else ''))
    return ' 且 '.join(parts)


def trigger_rows_for_event(db, plugin_id, event_key):
    """取该节点所有启用规则（v16 起同一节点可有条件不同的多条规则）。"""
    try:
        rows = db.execute(
            'SELECT * FROM wf_triggers WHERE plugin_id=? AND event_key=? AND enabled=1',
            (plugin_id, event_key)).fetchall()
    except Exception:
        return []
    return [dict(r) for r in rows]


def resolve_trigger(db, plugin_id, event_key, context=None):
    """按“范围优先、条件命中、优先级高先”选一条生效规则。

    v16.0.2.0 起从"一个范围一条规则"扩成"按事定条件"：
    - 条件全部命中才算候选（无条件规则视为恒真，作为兜底）；
    - 限定到具体产品/项目类型的规则优先于"全部"；
    - 同层级再按 priority 降序、更新时间降序取最新，保证多条规则时有确定答案；
    - 没有匹配规则返回 None，由调用方按"未配置直通/拦截"处理。
    """
    plugin_id = str(plugin_id or '').strip()
    event_key = str(event_key or '').strip()
    rows = trigger_rows_for_event(db, plugin_id, event_key)
    if not rows:
        return None
    context = dict(context or {})
    candidates = []
    for r in rows:
        conds = parse_conditions(r.get('conditions_json'))
        if not condition_match(conds, context):
            continue
        rank = 0
        st = (r.get('scope_type') or 'all')
        if st in ('product', 'project_type'):
            value = _scope_value_from_context(st, context)
            if value and str(r.get('scope_value') or '') == value:
                rank = 2
            else:
                continue
        elif st == 'all':
            rank = 1
        else:
            continue
        r['_scope_rank'] = rank
        r['_conditions'] = conds
        candidates.append(r)
    if not candidates:
        return None
    best = sorted(candidates, key=lambda r: (
        r.get('_scope_rank') or 0,
        int(r.get('priority') or 0),
        r.get('updated_at') or r.get('created_at') or '',
        r['id']), reverse=True)[0]
    best['conditions'] = best.pop('_conditions', [])
    best['condition_text'] = conditions_text(best['conditions'])
    best['rule_name'] = best.get('rule_name') or ''
    best.pop('_scope_rank', None)
    return best


def event_managed(db, plugin_id, event_key, context=None):
    """该业务节点的审批是否已由流程引擎托管（绑定存在且流程启用）。

    返回 None 或 {'trigger':..., 'definition':..., 'event':...}。
    插件用它决定：本地审批按钮是否停用、业务动作是立即执行还是发起流程等审批。
    """
    plugin_id = str(plugin_id or '').strip()
    event_key = str(event_key or '').strip()
    if not plugin_id or not event_key or not get_event(event_key):
        return None
    try:
        row = resolve_trigger(db, plugin_id, event_key, context)
        if row:
            d = db.execute('SELECT name, enabled FROM wf_definitions WHERE def_key=?',
                           (row['def_key'],)).fetchone()
            if d:
                row = dict(row)
                row['def_name'] = d['name']
                row['def_enabled'] = d['enabled']
            else:
                row = None
    except Exception:
        return None
    if not row or not int(row.get('def_enabled') or 0):
        return None
    event = get_event(event_key)
    write_back = (event.get('write_back') or {}).get('key') or ''
    has_write_back = bool(write_back) and write_back in definition_action_keys(db, row['def_key'])
    return {'trigger': dict(row), 'definition': {'def_key': row['def_key'],
                                                 'name': row['def_name'],
                                                 'enabled': row['def_enabled'],
                                                 'has_write_back': has_write_back,
                                                 'write_back': write_back},
            'event': event}


def is_event_managed(db, plugin_id, event_key, context=None):
    return bool(event_managed(db, plugin_id, event_key, context))


def event_gate(db, plugin_id, event_key, context=None):
    """v13.9 统一门禁判定，插件在写业务前置状态时调用。

    返回 {'mode': 'managed'|'blocked'|'pass', 'policy':..., 'managed':..., 'event':...}
    - managed：已绑定启用流程，必须置“待审批”并发起流程；
    - blocked：未绑定且节点策略为 block，拒绝业务动作；
    - pass：知会节点或策略为 pass，允许直接执行并留痕。
    """
    ev = get_event(event_key)
    if not ev or ev.get('plugin') != plugin_id:
        return {'mode': 'blocked', 'policy': 'block', 'managed': None,
                'message': '未注册的状态变更节点'}
    policy = event_policy(db, plugin_id, event_key)
    managed = event_managed(db, plugin_id, event_key, context)
    if ev.get('node_kind') == 'notify':
        # 知会节点只旁路通知，不改变业务状态，也不阻断业务
        return {'mode': 'pass', 'policy': 'pass', 'managed': managed, 'event': ev}
    has_wb = bool((managed or {}).get('definition', {}).get('has_write_back'))
    if managed and has_wb:
        return {'mode': 'managed', 'policy': policy['policy'], 'managed': managed, 'event': ev}
    if policy['policy'] == 'block':
        msg = '流程已绑定但缺少写回动作' if managed else '未配置可用审批流程'
        return {'mode': 'blocked', 'policy': 'block', 'managed': managed, 'event': ev, 'message': msg}
    return {'mode': 'pass', 'policy': 'pass', 'managed': managed, 'event': ev}


# ---------- 节点 ↔ 流程绑定 ----------

def bind_trigger(db, def_key, plugin_id, event_key, mode='confirm', actor='系统',
                 scope_type='all', scope_value='', replace=True, conditions=None,
                 rule_name='', priority=0):
    """绑定「状态变更点 → 流程」。

    v16.0.2.0：同一节点+同一范围可以配多条规则，靠 conditions 区分（按事定条件）。
    - conditions 为空 = 兜底规则，同一范围仍然只保留一条（老行为）；
    - conditions 非空 = 条件规则，不同条件可共存，同条件重复绑定则原地替换；
    - priority 越大越优先，条件相同的多条按更新时间兜底。
    """
    def_key = str(def_key or '').strip()
    plugin_id = str(plugin_id or '').strip()
    event_key = str(event_key or '').strip()
    scope_type = (scope_type or 'all').strip()
    scope_value = str(scope_value or '').strip()
    if not def_key or not plugin_id or not event_key:
        raise ValueError('流程、插件、状态变更节点都不能为空')
    if not get_event(event_key):
        raise ValueError('状态变更节点不存在：%s' % event_key)
    if get_event(event_key)['plugin'] != plugin_id:
        raise ValueError('状态变更节点与插件不匹配')
    if scope_type not in SCOPE_TYPES:
        raise ValueError('适用范围不合法')
    if scope_type == 'all':
        scope_value = ''
    elif not scope_value:
        raise ValueError('请选择要限定到哪个产品/项目类型')
    mode = mode if mode in EVENT_MODES else 'confirm'
    conds = parse_conditions(conditions)
    sig = conditions_sig(conds)
    cond_json = json.dumps(conds, ensure_ascii=False) if conds else ''
    name = str(rule_name or '').strip()[:60]
    prio = int(priority or 0)
    existing = db.execute('SELECT * FROM wf_triggers WHERE def_key=?', (def_key,)).fetchone()
    if not existing:
        dup = db.execute(
            'SELECT id FROM wf_triggers WHERE plugin_id=? AND event_key=? AND scope_type=? '
            'AND scope_value=? AND condition_sig=?',
            (plugin_id, event_key, scope_type, scope_value, sig)).fetchone()
        if dup:
            if not replace:
                raise ValueError('该范围+同条件已经有规则，请直接编辑原规则')
            db.execute('DELETE FROM wf_triggers WHERE id=?', (dup['id'],))
            db.commit()
        db.execute(
            'INSERT INTO wf_triggers (def_key, plugin_id, event_key, mode, enabled, scope_type, scope_value, '
            'rule_name, conditions_json, condition_sig, priority, created_by, created_at, updated_at) '
            "VALUES (?,?,?,?,1,?,?,?,?,?,?,?,datetime('now','localtime'),datetime('now','localtime'))",
            (def_key, plugin_id, event_key, mode, scope_type, scope_value, name, cond_json, sig, prio,
             actor or '系统'))
    else:
        db.execute(
            'UPDATE wf_triggers SET plugin_id=?, event_key=?, mode=?, enabled=1, scope_type=?, scope_value=?, '
            'rule_name=?, conditions_json=?, condition_sig=?, priority=?, '
            "updated_at=datetime('now','localtime') WHERE id=?",
            (plugin_id, event_key, mode, scope_type, scope_value, name, cond_json, sig, prio,
             existing['id']))
    db.commit()
    return get_trigger_for_def(db, def_key)


def get_trigger_for_def(db, def_key):
    row = db.execute('SELECT * FROM wf_triggers WHERE def_key=?', (def_key,)).fetchone()
    return dict(row) if row else None


def list_triggers(db):
    return db.execute(
        'SELECT t.*, d.name AS def_name, d.enabled AS def_enabled, d.current_version '
        'FROM wf_triggers t LEFT JOIN wf_definitions d ON d.def_key=t.def_key ORDER BY t.id'
    ).fetchall()


def unbind_trigger(db, trigger_id):
    db.execute('DELETE FROM wf_triggers WHERE id=?', (trigger_id,))
    db.commit()


def set_trigger_mode(db, trigger_id, mode):
    mode = mode if mode in EVENT_MODES else 'confirm'
    db.execute("UPDATE wf_triggers SET mode=?, updated_at=datetime('now','localtime') WHERE id=?",
               (mode, trigger_id))
    db.commit()


def set_trigger_enabled(db, trigger_id, enabled):
    db.execute("UPDATE wf_triggers SET enabled=?, updated_at=datetime('now','localtime') WHERE id=?",
               (1 if enabled else 0, trigger_id))
    db.commit()


def unbind_by_def(db, def_key):
    db.execute('DELETE FROM wf_triggers WHERE def_key=?', (def_key,))
    db.commit()


# ---------- 状态变更上报 ----------

def _current_actor():
    """取当前登录人；插件在请求内调用时可直接带上。"""
    if not has_request_context():
        return None, ''
    try:
        return session.get('user_id'), session.get('user_name') or session.get('username') or ''
    except Exception:
        return None, ''


def emit_state_change(db, plugin_id, event_key, business_key='', title='', context=None,
                      record_type='', record_id='', initiator_id=None, initiator_name='',
                      start_now=False, definition_key=None):
    """插件在业务状态变更后调用。

    - 绑定方式为 confirm：只生成一条「待发起」，由业务人员在工作台一键发起；
    - 绑定方式为 auto：直接创建流程实例；
    - start_now=True：无论绑定模式，立即创建实例（供「必须先审批才能落地」的门禁动作，
      例如版本发布、项目立项审批）；
    - 同一业务单号已有运行中实例时跳过，避免重复发起。
    返回 {'matched': bool, 'mode': str, 'instance_id': str, 'queue_id': int}
    """
    plugin_id = str(plugin_id or '').strip()
    event_key = str(event_key or '').strip()
    event = get_event(event_key)
    result = {'matched': False, 'mode': '', 'instance_id': '', 'queue_id': None}
    if not plugin_id or not event or event['plugin'] != plugin_id:
        return result
    # 先落事件流水：无论是否绑定流程，插件上报过的状态变化都可追溯
    log_id = db.execute(
        'INSERT INTO wf_event_log (plugin_id, event_key, business_key, title, context_json, matched, mode) '
        "VALUES (?,?,?,?,?,0,'unmatched')",
        (plugin_id, event_key, business_key, title or event['label'],
         json.dumps(dict(context or {}), ensure_ascii=False))).lastrowid
    db.commit()
    ctx = dict(context or {})
    trigger = resolve_trigger(db, plugin_id, event_key, ctx)
    policy = event_policy(db, plugin_id, event_key)
    result['policy'] = policy.get('policy') or 'block'
    if not trigger:
        # v13.9：门禁节点未配置规则时必须拦截（block），知会节点默认直通并留痕。
        if result['policy'] == 'block':
            result['mode'] = 'blocked'
            db.execute("UPDATE wf_event_log SET matched=0, mode='blocked' WHERE id=?", (log_id,))
            db.commit()
            return result
        result['mode'] = 'unmatched'
        return result
    result['matched'] = True
    result['mode'] = trigger['mode']
    result['scope_type'] = trigger.get('scope_type') or 'all'
    result['scope_value'] = trigger.get('scope_value') or ''
    actor_id, actor_name = _current_actor()
    if initiator_id is None:
        initiator_id = actor_id
    if not initiator_name:
        initiator_name = actor_name
    # 绑定流程已停用时，不发起，避免把业务卡在半路；门禁节点按策略拦截。
    # v13.9.1：归档等业务可在绑定的标准链基础上，按本单插入审批人，
    # 生成一次性流程定义后通过 definition_key 指定本次运行版本。
    run_def_key = str(definition_key or trigger['def_key'])
    definition = db.execute('SELECT * FROM wf_definitions WHERE def_key=?', (run_def_key,)).fetchone()
    if not definition or not int(definition['enabled'] or 0):
        result['mode'] = 'blocked' if result['policy'] == 'block' else 'skipped'
        db.execute("UPDATE wf_event_log SET matched=1, mode=? WHERE id=?", (result['mode'], log_id))
        db.commit()
        return result
    # 幂等：同一模板 + 业务单号已有运行中/异常实例，不再重复发起
    if business_key:
        open_inst = db.execute(
            "SELECT id FROM wf_instances WHERE def_key=? AND business_key=? "
            "AND status IN ('running','waiting','error') ORDER BY created_at DESC LIMIT 1",
            (run_def_key, business_key)).fetchone()
        if open_inst:
            result['instance_id'] = open_inst['id']
            result['mode'] = 'duplicate'
            db.execute("UPDATE wf_event_log SET matched=1, mode='duplicate', instance_id=? WHERE id=?",
                       (open_inst['id'], log_id))
            db.commit()
            return result
    if trigger['mode'] == 'auto' or start_now:
        try:
            inst = start_instance(
                db, run_def_key, plugin_id=plugin_id, record_type=record_type or event['record_type'],
                record_id=str(record_id or ''), business_key=business_key, title=title or event['label'],
                context=ctx, initiator_id=initiator_id, initiator_name=initiator_name,
                event_key=event_key, rule=trigger)
        except sqlite3.IntegrityError:
            # 并发窗口内另一请求已创建实例：按 duplicate 处理，不把业务报成失败
            open_inst = db.execute(
                "SELECT id FROM wf_instances WHERE def_key=? AND business_key=? "
                "AND status IN ('running','waiting','error') ORDER BY created_at DESC LIMIT 1",
                (trigger['def_key'], business_key)).fetchone()
            if not open_inst:
                raise
            result['instance_id'] = open_inst['id']
            result['mode'] = 'duplicate'
            db.execute("UPDATE wf_event_log SET matched=1, mode='duplicate', instance_id=? WHERE id=?",
                       (open_inst['id'], log_id))
            db.commit()
            return result
        result['instance_id'] = inst['id']
        result['mode'] = 'started'
        db.execute("UPDATE wf_event_log SET matched=1, mode='started', instance_id=? WHERE id=?",
                   (inst['id'], log_id))
        db.commit()
        return result
    cur = db.execute(
        "INSERT INTO wf_trigger_queue (trigger_id, def_key, plugin_id, event_key, record_type, record_id, "
        "business_key, title, context_json, initiator_id, initiator_name, status, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,'pending',datetime('now','localtime'))",
        (trigger['id'], run_def_key, plugin_id, event_key, record_type or event['record_type'],
         str(record_id or ''), business_key, title or event['label'],
         json.dumps(ctx, ensure_ascii=False), initiator_id, initiator_name))
    db.commit()
    result['queue_id'] = cur.lastrowid
    db.execute("UPDATE wf_event_log SET matched=1, mode='queue', queue_id=? WHERE id=?",
               (cur.lastrowid, log_id))
    db.commit()
    return result


def pending_starts(db, user_id=None, role='', limit=50):
    """待我发起：管理员看全部，其他人看自己触发的和未指定发起人的。"""
    sql = ('SELECT q.*, d.name AS def_name FROM wf_trigger_queue q '
           'LEFT JOIN wf_definitions d ON d.def_key=q.def_key '
           "WHERE q.status='pending' ")
    params = []
    if role not in ('platform_admin','admin'):
        sql += 'AND (q.initiator_id=? OR q.initiator_id IS NULL) '
        params.append(user_id)
    sql += 'ORDER BY q.id DESC LIMIT ?'
    params.append(limit)
    return db.execute(sql, params).fetchall()


def count_pending_starts(db, user_id=None, role=''):
    sql = "SELECT COUNT(*) c FROM wf_trigger_queue WHERE status='pending' "
    params = []
    if role not in ('platform_admin','admin'):
        sql += 'AND (initiator_id=? OR initiator_id IS NULL) '
        params.append(user_id)
    return db.execute(sql, params).fetchone()['c']


def get_queue_item(db, queue_id):
    return db.execute('SELECT * FROM wf_trigger_queue WHERE id=?', (queue_id,)).fetchone()


def start_from_queue(db, queue_id, user_id, user_name):
    """业务人员在工作台一键发起；发起后队列项转为 started。"""
    item = get_queue_item(db, queue_id)
    if not item:
        raise ValueError('待发起记录不存在')
    if item['status'] != 'pending':
        raise ValueError('该记录已处理')
    ctx = json.loads(item['context_json'] or '{}')
    _rule_row = db.execute('SELECT * FROM wf_triggers WHERE id=?', (item['trigger_id'],)).fetchone() \
        if item['trigger_id'] else None
    _rule = dict(_rule_row) if _rule_row else None
    if _rule:
        _rule['conditions'] = parse_conditions(_rule.get('conditions_json'))
    inst = start_instance(
        db, item['def_key'], plugin_id=item['plugin_id'], record_type=item['record_type'] or '',
        record_id=item['record_id'] or '', business_key=item['business_key'] or '',
        title=item['title'] or '', context=ctx,
        initiator_id=user_id, initiator_name=user_name,
        event_key=(item['event_key'] if 'event_key' in item.keys() else ''), rule=_rule)
    db.execute("UPDATE wf_trigger_queue SET status='started', instance_id=?, handled_by=?, "
               "handled_at=datetime('now','localtime') WHERE id=?", (inst['id'], user_name or '', queue_id))
    db.commit()
    return inst


def ignore_queue(db, queue_id, user_name=''):
    item = get_queue_item(db, queue_id)
    if not item:
        raise ValueError('待发起记录不存在')
    if item['status'] != 'pending':
        raise ValueError('该记录已处理')
    db.execute("UPDATE wf_trigger_queue SET status='ignored', handled_by=?, "
               "handled_at=datetime('now','localtime') WHERE id=?", (user_name or '', queue_id))
    db.commit()


def queue_rows(db, limit=200):
    return db.execute(
        'SELECT q.*, d.name AS def_name FROM wf_trigger_queue q '
        'LEFT JOIN wf_definitions d ON d.def_key=q.def_key ORDER BY q.id DESC LIMIT ?', (limit,)
    ).fetchall()


_ROLE_LABELS = {
    'platform_admin': '平台管理员（超管）',
    'admin': '管理员',
    'user': '普通用户',
}


def _clean_key(text):
    return re.sub(r'_+', '_', re.sub(r'[^a-z0-9_\-]+', '_', str(text or '').lower())).strip('_-')


def generate_def_key(db, name='', event_key='', custom=''):
    """自动生成流程 Key（v13.4）：管理员不需要理解 Key 是什么。

    优先用状态变更节点的键（如 wbs.task.completed → wbs_task_completed），
    没有绑定节点时用 flow_日期；重名自动加序号，保证唯一。
    """
    existing = set()
    try:
        existing = {(r['def_key'] if hasattr(r, 'keys') else r[0])
                for r in db.execute('SELECT def_key FROM wf_definitions').fetchall()}
    except Exception:
        existing = set()
    base = _clean_key(custom)
    if custom and (not base or not re.match(r'^[a-z][a-z0-9_\-]{1,60}$', base)):
        raise ValueError('自定义流程 Key 只能使用小写英文字母、数字、下划线或短横线，且以字母开头；不想填就取消勾选由系统生成')
    if base:
        if not re.match(r'^[a-z][a-z0-9_\-]{1,60}$', base):
            raise ValueError('流程 Key 只能使用小写字母、数字、下划线、短横线，且以字母开头')
    else:
        base = _clean_key(event_key)
        if not base:
            base = 'flow_' + datetime.now().strftime('%Y%m%d')
        if not re.match(r'^[a-z]', base):
            base = 'flow_' + base
    base = base[:58]
    if base not in existing:
        return base
    i = 2
    while True:
        candidate = '%s_%d' % (base, i)
        if candidate not in existing:
            return candidate
        i += 1


def actor_options(db, kind='user', q=''):
    """审批人选择数据源（v13.4）：直接读平台用户管理，支持按姓名/账号/部门搜索。"""
    kind = (kind or 'user').strip()
    q = str(q or '').strip()
    if kind == 'role':
        rows = []
        try:
            rows = db.execute('SELECT role, COUNT(*) AS c FROM users WHERE is_active=1 '
                              'AND COALESCE(deleted,0)=0 GROUP BY role').fetchall()
        except Exception:
            rows = []
        counts = {r['role']: int(r['c'] or 0) for r in rows}
        # 角色 admin 在审批人解析里会同时命中 admin 与 platform_admin，人数要合并显示
        counts['admin'] = counts.get('admin', 0) + counts.get('platform_admin', 0)
        items = []
        for role in sorted(set(list(_ROLE_LABELS.keys()) + list(counts.keys()))):
            label = _ROLE_LABELS.get(role, role)
            if q and q.lower() not in (role + label).lower():
                continue
            items.append({'value': role, 'label': label,
                          'sub': '%d 人' % counts.get(role, 0), 'kind': 'role'})
        return items
    sql = ("SELECT username, display_name, role, department FROM users "
           "WHERE is_active=1 AND COALESCE(deleted,0)=0")
    try:
        rows = db.execute(sql + ' ORDER BY id').fetchall()
    except Exception:
        rows = db.execute("SELECT username, display_name, role FROM users "
                          "WHERE is_active=1 ORDER BY id").fetchall()
    items = []
    for r in rows:
        u = dict(r)
        name = u.get('display_name') or u.get('username') or ''
        dept = u.get('department') or ''
        hay = ' '.join([str(name), str(u.get('username') or ''), str(dept)])
        if q and q.lower() not in hay.lower():
            continue
        items.append({
            'value': u.get('username') or '',
            'label': name,
            'sub': ' · '.join([x for x in [u.get('username'), dept,
                                           _ROLE_LABELS.get(u.get('role'), u.get('role'))] if x]),
            'kind': 'user',
        })
    return items[:50]


def build_default_definition_for_event(plugin_id, event_key, def_key=None, name=None, db=None):
    """一键生成该状态变更节点的默认审批流程（业务人员可直接用，也可再改）。"""
    event = get_event(event_key)
    if not event or event['plugin'] != plugin_id:
        raise ValueError('状态变更节点不存在')
    def_key = def_key or generate_def_key(db, event_key=event_key)
    label = (event['label'] or '').strip()
    # 节点名本身常以“审批/流程”结尾，避免生成“提交审批审批”
    name = name or (label if label.endswith(('审批', '流程')) else label + '审批')
    steps = event.get('default_steps') or [
        {'name': '负责人审批', 'assignee_type': 'initiator', 'assignee_value': '', 'mode': 'any'},
    ]
    return build_simple_definition(def_key, name, steps, event.get('write_back'), category='业务流程',
                                   description='由状态变更节点「%s」自动生成' % event['label'])


def trigger_summary(db, def_key):
    """给实例/详情页展示：这个流程由哪个状态变更节点触发。"""
    t = get_trigger_for_def(db, def_key)
    if not t:
        return None
    ev = get_event(t['event_key'])
    return {
        'plugin_id': t['plugin_id'],
        'event_key': t['event_key'],
        'label': ev.get('label') or t['event_key'],
        'mode': t['mode'],
        'mode_label': EVENT_MODES.get(t['mode'], t['mode']),
        'enabled': int(t['enabled'] or 0),
    }


def build_simple_definition(def_key, name, steps, action=None, category='通用', description=''):
    """把业务人员填写的线性审批步骤编译成平台流程定义。"""
    def_key = str(def_key or '').strip()
    name = str(name or '').strip()
    if not re.match(r'^[a-z0-9][a-z0-9_\-]{1,60}$', def_key):
        raise ValueError('流程 Key 只能使用小写字母、数字、下划线、短横线')
    if not name:
        raise ValueError('流程名称不能为空')
    if not isinstance(steps, list) or not steps:
        raise ValueError('至少需要一个审批节点')

    nodes = []
    approvals = []
    for i, step in enumerate(steps):
        nid = 'approve_%d' % (i + 1)
        rule_type = step.get('assignee_type') or 'role'
        rule_value = str(step.get('assignee_value') or '').strip()
        if rule_type not in ('initiator', 'user', 'role', 'record_field', 'project_participants'):
            raise ValueError('审批人类型不合法')
        if rule_type in ('user', 'role', 'record_field') and not rule_value:
            raise ValueError('请填写审批人/角色/字段')
        assignee = {'type': rule_type}
        if rule_type in ('user', 'role', 'record_field'):
            assignee['value'] = rule_value
        if rule_type == 'record_field':
            # v13.4：审批人解析读的是 field，这里同步写入，否则总是回落到 owner
            assignee['field'] = rule_value
        mode = step.get('mode') or 'any'
        if mode not in ('single', 'any', 'countersign', 'quota'):
            mode = 'any'
        node = {'id': nid, 'name': str(step.get('name') or '审批').strip(),
                'assignee': assignee, 'mode': mode}
        if mode == 'quota':
            try:
                node['required_count'] = max(1, int(step.get('required_count') or 1))
            except Exception:
                node['required_count'] = 1
        # v14 每步要求：意见 / 附件 / 检查项，审批时强制校验
        req = step.get('requirements') or {}
        if req.get('comment') or step.get('require_comment'):
            node['require_comment'] = 1
        if req.get('attachment') or step.get('require_attachment'):
            node['require_attachment'] = 1
        checklist = req.get('checklist') if isinstance(req, dict) else step.get('checklist')
        if isinstance(checklist, str):
            checklist = [x.strip() for x in checklist.splitlines() if x.strip()]
        if isinstance(checklist, list) and checklist:
            node['checklist'] = [str(x).strip() for x in checklist if str(x).strip()][:20]
        # v13.7：每步可配一个备份审批人；主审批人失效（离职/停用）时自动转备份人
        backup_type = str(step.get('backup_assignee_type') or '').strip()
        backup_value = str(step.get('backup_assignee_value') or '').strip()
        if backup_type in ('user', 'role', 'record_field') and backup_value:
            backup = {'type': backup_type, 'value': backup_value}
            if backup_type == 'record_field':
                backup['field'] = backup_value
            node['backup_assignee'] = backup
        approvals.append(node)

    action = action or {}
    action_key = str(action.get('key') or '').strip()
    action_node = None
    if action_key:
        action_node = {
            'id': 'apply', 'type': 'action',
            'name': str(action.get('label') or '执行动作').strip(),
            'plugin': str(action.get('plugin') or 'platform'),
            'action': action_key, 'next': 'end_approve'
        }

    for i, node in enumerate(approvals):
        last = i == len(approvals) - 1
        if last and action_node:
            approve_next = 'apply'
        elif last:
            approve_next = 'end_approve'
        else:
            approve_next = approvals[i + 1]['id']
        item = {'id': node['id'], 'type': 'approval', 'name': node['name'],
                'assignee': node['assignee'], 'mode': node['mode'],
                'next': {'approve': approve_next, 'reject': 'end_reject', 'return': 'end_return'}}
        if node.get('backup_assignee'):
            item['backup_assignee'] = node['backup_assignee']
        for _k in ('required_count', 'require_comment', 'require_attachment', 'checklist'):
            if node.get(_k):
                item[_k] = node[_k]
        nodes.append(item)
    if action_node:
        nodes.append(action_node)
    nodes.extend([
        {'id': 'end_approve', 'type': 'end', 'name': '已通过'},
        {'id': 'end_reject', 'type': 'end', 'name': '已驳回'},
        {'id': 'end_return', 'type': 'end', 'name': '已退回'},
    ])
    nodes.insert(0, {'id': 'start', 'type': 'start', 'name': '开始', 'next': approvals[0]['id']})
    return {'key': def_key, 'name': name, 'category': category, 'description': description, 'nodes': nodes}


def parse_simple_definition(definition):
    """从已有定义中提取线性审批步骤和动作，供简易设计器回显。"""
    approvals, action = [], None
    for node in (definition or {}).get('nodes', []):
        if node.get('type') == 'approval':
            rule = node.get('assignee') or {'type': 'initiator'}
            backup = node.get('backup_assignee') or {}
            approvals.append({
                'name': node.get('name') or '审批',
                'assignee_type': rule.get('type') or 'role',
                'assignee_value': rule.get('value') or rule.get('field') or '',
                'backup_assignee_type': backup.get('type') or '',
                'backup_assignee_value': backup.get('value') or backup.get('field') or '',
                'mode': node.get('mode') or 'any',
                'required_count': node.get('required_count') or 0,
                'require_comment': node.get('require_comment') or 0,
                'require_attachment': node.get('require_attachment') or 0,
                'checklist': node.get('checklist') or [],
            })
        elif node.get('type') == 'action':
            action = {'key': node.get('action') or '', 'label': node.get('name') or '',
                      'plugin': node.get('plugin') or 'platform'}
    return {'steps': approvals, 'action': action}


def _resolve_action_handler(action, plugin_id=''):
    handler = _ACTION_HANDLERS.get(action)
    if handler:
        return handler
    if not plugin_id:
        return None
    try:
        mod = importlib.import_module('plugins.%s.routes' % plugin_id)
    except Exception:
        return None
    fn = getattr(mod, 'workflow_action', None)
    if callable(fn):
        return fn
    short = str(action).split('.')[-1]
    fn = getattr(mod, short, None)
    return fn if callable(fn) else None


def _demo_record_decision(ctx):
    return {'ok': True, 'message': '审批结果已记录'}


def _wbs_project_apply(ctx):
    db = ctx['db']
    pid = int(ctx['instance'].get('record_id') or 0)
    status = '已通过' if ctx['decision'] == 'approve' else '已驳回'
    row = db.execute('SELECT id FROM wbs_projects WHERE id=?', (pid,)).fetchone()
    if not row:
        raise RuntimeError('WBS 项目不存在：%s' % pid)
    db.execute("UPDATE wbs_projects SET approval_status=?, approver=?, updated_at=datetime('now','localtime') WHERE id=?",
               (status, ctx.get('actor_name') or '平台流程', pid))
    db.commit()
    try:
        emit_state_change(db, 'wbs', 'wbs.project.approval', business_key='WBS-P%d' % pid,
                          title='项目「%s」审批%s' % (ctx['context'].get('name') or pid, status),
                          context={'name': ctx['context'].get('name') or '',
                                   'owner': ctx['context'].get('owner') or '',
                                   'approval_status': status, 'project_id': pid},
                          record_type='project', record_id=pid,
                          initiator_id=ctx['instance'].get('initiator_id'),
                          initiator_name=ctx.get('actor_name') or '')
    except Exception as e:
        print('[WBS] 项目审批结果上报失败：', e)
    return {'ok': True, 'status': status}


def _wbs_task_apply(ctx):
    db = ctx['db']
    tid = int(ctx['instance'].get('record_id') or 0)
    status = '已通过' if ctx['decision'] == 'approve' else '已驳回'
    row = db.execute('SELECT id FROM wbs_tasks WHERE id=?', (tid,)).fetchone()
    if not row:
        raise RuntimeError('WBS 任务不存在：%s' % tid)
    db.execute("UPDATE wbs_tasks SET approval_status=? WHERE id=?", (status, tid))
    db.commit()
    try:
        emit_state_change(db, 'wbs', 'wbs.task.approval', business_key='WBS-T%d' % tid,
                          title='任务「%s」审批%s' % (ctx['context'].get('task_name') or tid, status),
                          context={'task_name': ctx['context'].get('task_name') or '',
                                   'owner': ctx['context'].get('owner') or '',
                                   'project_name': ctx['context'].get('project_name') or '',
                                   'project_id': ctx['context'].get('project_id') or 0,
                                   'status': status},
                          record_type='task', record_id=tid,
                          initiator_id=ctx['instance'].get('initiator_id'),
                          initiator_name=ctx.get('actor_name') or '')
    except Exception as e:
        print('[WBS] 任务审批结果上报失败：', e)
    return {'ok': True, 'status': status}


register_action('demo.record_decision', _demo_record_decision, label='记录审批结果', plugin='platform')
register_action('wbs.project.set_approval', _wbs_project_apply, label='写回 WBS 项目审批状态', plugin='wbs')
register_action('wbs.task.set_approval', _wbs_task_apply, label='写回 WBS 任务审批状态', plugin='wbs')


def _wbs_withdraw_apply(ctx, kind):
    db = ctx['db']
    rid = int(ctx['instance'].get('record_id') or 0)
    if kind == 'project':
        row = db.execute('SELECT id FROM wbs_projects WHERE id=?', (rid,)).fetchone()
        if not row:
            raise RuntimeError('WBS 项目不存在：%s' % rid)
        db.execute("UPDATE wbs_projects SET approval_status='已撤回', updated_at=datetime('now','localtime') WHERE id=?",
                   (rid,))
    else:
        row = db.execute('SELECT id FROM wbs_tasks WHERE id=?', (rid,)).fetchone()
        if not row:
            raise RuntimeError('WBS 任务不存在：%s' % rid)
        db.execute("UPDATE wbs_tasks SET approval_status='已撤回' WHERE id=?", (rid,))
    db.commit()
    return {'ok': True, 'approval_status': '已撤回'}


register_action('wbs.project.withdraw_approval',
                lambda ctx: _wbs_withdraw_apply(ctx, 'project'),
                label='撤回后写回 WBS 项目审批状态', plugin='wbs')
register_action('wbs.task.withdraw_approval',
                lambda ctx: _wbs_withdraw_apply(ctx, 'task'),
                label='撤回后写回 WBS 任务审批状态', plugin='wbs')


# ============================================================
# 定义存取
# ============================================================

def _hash_graph(graph_json):
    return hashlib.sha256(graph_json.encode('utf-8')).hexdigest()


def get_current_version(db, def_key):
    row = db.execute(
        'SELECT * FROM wf_definitions WHERE def_key=? AND enabled=1', (def_key,)).fetchone()
    if not row:
        # v14.0.1.0：统一返回二元组，调用方按 row 为空判断（此前返回 None 会让调用方解包抛 TypeError → 500）
        return None, None
    ver = db.execute(
        'SELECT * FROM wf_definition_versions WHERE def_key=? AND version=?',
        (def_key, row['current_version'])).fetchone()
    return row, ver


def definition_action_keys(db, def_key):
    """当前版本流程里配置的动作节点 key 集合（用于校验「审批通过后会写回业务」）。"""
    try:
        pair = get_current_version(db, def_key)
        if not pair or not pair[0]:
            return set()
        ver = pair[1]
        definition = json.loads(ver['graph_json'] or '{}')
        return {str(n.get('action') or '') for n in definition.get('nodes', [])
                if n.get('type') == 'action'}
    except Exception:
        return set()


def save_definition(db, def_key, name, definition, actor='系统', category='通用', description=''):
    definition = copy.deepcopy(definition)
    definition['key'] = def_key
    definition['name'] = name
    validate_definition(definition)
    row = db.execute('SELECT * FROM wf_definitions WHERE def_key=?', (def_key,)).fetchone()
    next_ver = int(row['current_version'] or 0) + 1 if row else 1
    definition['version'] = next_ver
    process_id, xml = _build_bpmn(definition)
    graph_json = json.dumps(definition, ensure_ascii=False, sort_keys=True)
    checksum = _hash_graph(graph_json)
    db.execute(
        'INSERT INTO wf_definition_versions (def_key, version, name, graph_json, bpmn_xml, checksum, published_by) '
        'VALUES (?,?,?,?,?,?,?)',
        (def_key, next_ver, name, graph_json, xml, checksum, actor))
    if row:
        db.execute(
            'UPDATE wf_definitions SET name=?, category=?, description=?, current_version=?, enabled=1, updated_at=? WHERE def_key=?',
            (name, category, description, next_ver, _now(), def_key))
    else:
        db.execute(
            'INSERT INTO wf_definitions (def_key, name, category, description, current_version, created_by) '
            'VALUES (?,?,?,?,?,?)',
            (def_key, name, category, description, next_ver, actor))
    db.commit()
    return next_ver


def seed_defaults(db):
    # 默认流程只写定义，不执行 BPMN；不需要为了初始化而加载 SpiffWorkflow。
    existing = {(r['def_key'] if hasattr(r, 'keys') else r[0])
                for r in db.execute('SELECT def_key FROM wf_definitions').fetchall()}
    defaults = [
        ('generic_approval', '通用业务审批', '通用', '单节点审批，审批后由平台记录结果，适合验证审批入口', {
            'key': 'generic_approval', 'name': '通用业务审批',
            'nodes': [
                {'id': 'start', 'type': 'start', 'name': '开始', 'next': 'approve'},
                {'id': 'approve', 'type': 'approval', 'name': '负责人审批', 'assignee': {'type': 'role', 'value': 'admin'},
                 'mode': 'any', 'next': {'approve': 'apply', 'reject': 'end_reject', 'return': 'end_return'}},
                {'id': 'apply', 'type': 'action', 'name': '记录审批结果', 'plugin': 'platform', 'action': 'demo.record_decision', 'next': 'end_approve'},
                {'id': 'end_approve', 'type': 'end', 'name': '已通过'},
                {'id': 'end_reject', 'type': 'end', 'name': '已驳回'},
                {'id': 'end_return', 'type': 'end', 'name': '已退回'},
            ],
        }),
        ('wbs_project_approval', 'WBS 项目立项审批', 'WBS', '管理员会签/或签项目立项，通过后写回 WBS 项目审批状态', {
            'key': 'wbs_project_approval', 'name': 'WBS 项目立项审批',
            'nodes': [
                {'id': 'start', 'type': 'start', 'name': '开始', 'next': 'approve'},
                {'id': 'approve', 'type': 'approval', 'name': '项目审批', 'assignee': {'type': 'role', 'value': 'admin'},
                 'mode': 'any', 'next': {'approve': 'apply', 'reject': 'end_reject', 'return': 'end_return'}},
                {'id': 'apply', 'type': 'action', 'name': '写回项目审批状态', 'plugin': 'wbs', 'action': 'wbs.project.set_approval', 'next': 'end_approve'},
                {'id': 'end_approve', 'type': 'end', 'name': '已通过'},
                {'id': 'end_reject', 'type': 'end', 'name': '已驳回'},
                {'id': 'end_return', 'type': 'end', 'name': '已退回'},
            ],
        }),
        ('wbs_task_approval', 'WBS 任务审批', 'WBS', '任务负责人发起、管理员审批，通过后写回任务审批状态', {
            'key': 'wbs_task_approval', 'name': 'WBS 任务审批',
            'nodes': [
                {'id': 'start', 'type': 'start', 'name': '开始', 'next': 'approve'},
                {'id': 'approve', 'type': 'approval', 'name': '任务审批', 'assignee': {'type': 'role', 'value': 'admin'},
                 'mode': 'any', 'next': {'approve': 'apply', 'reject': 'end_reject', 'return': 'end_return'}},
                {'id': 'apply', 'type': 'action', 'name': '写回任务审批状态', 'plugin': 'wbs', 'action': 'wbs.task.set_approval', 'next': 'end_approve'},
                {'id': 'end_approve', 'type': 'end', 'name': '已通过'},
                {'id': 'end_reject', 'type': 'end', 'name': '已驳回'},
                {'id': 'end_return', 'type': 'end', 'name': '已退回'},
            ],
        }),
        ('demo_countersign', '演示 · 管理员会签', '演示', '两名管理员会签，全部通过后才执行动作', {
            'key': 'demo_countersign', 'name': '演示 · 管理员会签',
            'nodes': [
                {'id': 'start', 'type': 'start', 'name': '开始', 'next': 'countersign'},
                {'id': 'countersign', 'type': 'approval', 'name': '管理员会签', 'assignee': {'type': 'role', 'value': 'admin'},
                 'mode': 'countersign', 'next': {'approve': 'apply', 'reject': 'end_reject', 'return': 'end_return'}},
                {'id': 'apply', 'type': 'action', 'name': '记录会签结果', 'plugin': 'platform', 'action': 'demo.record_decision', 'next': 'end_approve'},
                {'id': 'end_approve', 'type': 'end', 'name': '会签通过'},
                {'id': 'end_reject', 'type': 'end', 'name': '会签驳回'},
                {'id': 'end_return', 'type': 'end', 'name': '已退回'},
            ],
        }),
    ]
    for key, name, category, desc, definition in defaults:
        if key in existing:
            continue
        try:
            save_definition(db, key, name, definition, actor='系统', category=category, description=desc)
        except Exception as e:
            print('[流程初始化] %s 失败：%s' % (key, e))
    _seed_gate_bindings(db)


def _auto_gate_def_key(event_key):
    s = re.sub(r'[^a-z0-9_\-]', '_', str(event_key or '').lower())
    return ('auto_' + s)[:61]


def _seed_gate_bindings(db):
    """v13.5：凡是注册了写回动作（= 必须先审批再落地）的节点，若从未绑定过流程，
    自动生成默认审批流程并绑定，保证升级后「冻结/解冻/发布」不会因为漏配而绕过审批。
    已被管理员绑定过（含停用）的节点一律尊重现状，不覆盖、不重新启用。"""
    for event_key, meta in list(_EVENT_META.items()):
        if not (meta.get('write_back') or {}).get('key'):
            continue
        pid = meta['plugin']
        try:
            if db.execute('SELECT 1 FROM wf_triggers WHERE plugin_id=? AND event_key=?',
                          (pid, event_key)).fetchone():
                continue
            def_key = _auto_gate_def_key(event_key)
            row = db.execute('SELECT * FROM wf_definitions WHERE def_key=?', (def_key,)).fetchone()
            need_build = True
            if row:
                wb = (meta.get('write_back') or {}).get('key') or ''
                need_build = wb not in definition_action_keys(db, def_key)
            if need_build:
                d = build_default_definition_for_event(pid, event_key, def_key=def_key, db=db)
                save_definition(db, def_key, d['name'], d, actor='系统', category='业务流程',
                                description='升级自动生成：%s' % meta.get('label', event_key))
            bind_trigger(db, def_key, pid, event_key, mode='confirm', actor='系统')
        except Exception as e:
            print('[流程初始化] 自动绑定 %s 失败：%s' % (event_key, e))


# ============================================================
# 实例与任务
# ============================================================

def _serializer():
    ensure_spiff()
    return BpmnWorkflowSerializer()


def _workflow_from_version(ver, context, instance_id):
    ensure_spiff()
    process_id, xml = _build_bpmn(json.loads(ver['graph_json']))
    parser = BpmnParser()
    parser.add_bpmn_str(xml.encode('utf-8'))
    spec = parser.get_spec(process_id)
    wf = BpmnWorkflow(spec)
    wf.data.update({
        'instance_id': instance_id,
        'business_key': context.get('business_key', ''),
        'context': context,
        'decision': '',
    })
    return wf


def _save_workflow(db, instance_id, wf):
    payload = _serializer().serialize_json(wf)
    db.execute('UPDATE wf_instances SET workflow_json=?, updated_at=? WHERE id=?',
               (payload, _now(), instance_id))


def _load_workflow(row):
    return _serializer().deserialize_json(row['workflow_json'])


def _event(db, instance_id, event_type, actor_id=None, actor_name='', detail=None):
    detail_json = json.dumps(detail or {}, ensure_ascii=False, sort_keys=True)
    prev = db.execute('SELECT hash FROM wf_events WHERE instance_id=? ORDER BY seq DESC LIMIT 1',
                      (instance_id,)).fetchone()
    prev_hash = prev['hash'] if prev and prev['hash'] else ''
    seq = (db.execute('SELECT COALESCE(MAX(seq),0)+1 AS s FROM wf_events WHERE instance_id=?',
                      (instance_id,)).fetchone()['s'])
    raw = '%s|%s|%s|%s|%s|%s' % (instance_id, seq, event_type, actor_id or '', detail_json, prev_hash)
    h = hashlib.sha256(raw.encode('utf-8')).hexdigest()
    db.execute(
        'INSERT INTO wf_events (instance_id, seq, event_type, actor_id, actor_name, detail_json, prev_hash, hash) '
        'VALUES (?,?,?,?,?,?,?,?)',
        (instance_id, seq, event_type, actor_id, actor_name, detail_json, prev_hash, h))
    return h


def _user_by_username_or_name(db, value):
    v = str(value or '').strip()
    if not v:
        return None
    return db.execute(
        "SELECT * FROM users WHERE (username=? OR display_name=?) AND is_active=1 AND COALESCE(deleted,0)=0 LIMIT 1",
        (v, v)).fetchone()


def _resolve_assignees(db, rule, context, initiator_id):
    rule = rule or {'type': 'initiator'}
    typ = rule.get('type')
    if typ == 'initiator':
        u = db.execute('SELECT * FROM users WHERE id=?', (initiator_id,)).fetchone()
        return [u] if u else []
    if typ == 'user':
        vals = rule.get('value')
        if isinstance(vals, str):
            vals = [vals]
        users = []
        for v in vals or []:
            u = _user_by_username_or_name(db, v)
            if u:
                users.append(u)
        return users
    if typ == 'role':
        role = str(rule.get('value') or 'admin')
        if role == 'admin':
            # 平台管理员是超管角色；按“管理员”配置时应同时命中 admin 与 platform_admin
            return db.execute(
                "SELECT * FROM users WHERE role IN ('admin','platform_admin') AND is_active=1 AND COALESCE(deleted,0)=0 ORDER BY id").fetchall()
        return db.execute(
            "SELECT * FROM users WHERE role=? AND is_active=1 AND COALESCE(deleted,0)=0 ORDER BY id",
            (role,)).fetchall()
    if typ == 'record_field':
        field = str(rule.get('field') or 'owner')
        raw = context.get(field) or ''
        if isinstance(raw, (list, tuple)):
            vals = [str(x) for x in raw]
        else:
            vals = re.split(r'[,，;；\s]+', str(raw))
        users = []
        for v in [x.strip() for x in vals if x and x.strip()]:
            u = _user_by_username_or_name(db, v)
            if u and u['id'] not in [x['id'] for x in users]:
                users.append(u)
        return users
    if typ == 'project_participants':
        field = str(rule.get('field') or 'participants')
        raw = context.get(field) or ''
        vals = raw if isinstance(raw, (list, tuple)) else re.split(r'[,，;；\s]+', str(raw))
        users = []
        for v in [str(x).strip() for x in vals if str(x).strip()]:
            u = _user_by_username_or_name(db, v)
            if u and u['id'] not in [x['id'] for x in users]:
                users.append(u)
        return users
    return []


def _fallback_admin(db):
    return db.execute(
        "SELECT * FROM users WHERE role IN ('platform_admin','admin') AND is_active=1 AND COALESCE(deleted,0)=0 ORDER BY role DESC, id LIMIT 1"
    ).fetchone()


def add_sign(db, task_id, user_id, user_name, role, target_user, position, note=''):
    """v13.9 加签：在当前待审节点临时插入一名审批人，仅允许一级。

    position='pre'  前加签：先由被加签人审，通过后回到原审批人；
    position='post' 后加签：原审批人先同意，再由被加签人审，通过后才推进流程。
    """
    init_tables(db)
    task = db.execute('SELECT * FROM wf_tasks WHERE id=?', (task_id,)).fetchone()
    if not task:
        raise RuntimeError('审批任务不存在')
    if task['status'] != 'pending':
        raise RuntimeError('只有待审批任务可以加签')
    if not _task_allowed(task, user_id, role):
        raise RuntimeError('无权对该任务加签')
    if int(task['is_sign'] or 0) or int(task['parent_task_id'] or 0):
        raise RuntimeError('加签任务不能再加签，只允许一级加签')
    position = str(position or '').strip().lower()
    if position not in ('pre', 'post'):
        raise RuntimeError('加签位置不合法')
    note = str(note or '').strip()[:500]
    target = _user_by_username_or_name(db, target_user)
    if not target:
        raise RuntimeError('被加签人不存在或已停用')
    if int(target['id']) == int(user_id):
        raise RuntimeError('不能给自己加签')
    pending = db.execute(
        "SELECT COUNT(*) c FROM wf_tasks WHERE instance_id=? AND spiff_task_id=? AND status='pending'",
        (task['instance_id'], task['spiff_task_id'])).fetchone()['c']
    if pending > 1:
        raise RuntimeError('该节点存在多人会签/或签任务，暂不支持加签')
    other = db.execute(
        "SELECT 1 FROM wf_tasks WHERE parent_task_id=? AND status IN ('pending','pending_sign')",
        (task_id,)).fetchone()
    if other:
        raise RuntimeError('该任务已有未完成的加签')
    inst = db.execute('SELECT * FROM wf_instances WHERE id=?', (task['instance_id'],)).fetchone()
    if not inst or inst['status'] not in ('running', 'waiting'):
        raise RuntimeError('流程不在审批中，不能加签')
    now = _now()
    # 加签是新增审批动作，按加签时刻重新给满超时窗口，不继承原任务可能已过期的 due_at
    due_at = (datetime.now() + timedelta(hours=timeout_hours(db))).strftime('%Y-%m-%d %H:%M:%S')
    if position == 'pre':
        db.execute("UPDATE wf_tasks SET status='pending_sign' WHERE id=? AND status='pending'", (task_id,))
        new_status = 'pending'
        sign_name = '%s（前加签）' % (task['name'] or '审批')
    else:
        # 后加签：原审批人先落“已同意”，等被加签人处理完再由引擎推进
        db.execute(
            "UPDATE wf_tasks SET status='approved', decision='approve', comment=?, completed_at=? "
            "WHERE id=? AND status='pending'",
            (note, now, task_id))
        new_status = 'pending'
        sign_name = '%s（后加签）' % (task['name'] or '审批')
    cur = db.execute(
        'INSERT INTO wf_tasks (instance_id, node_id, spiff_task_id, name, assignee_id, assignee_name, '
        'candidate_role, mode, status, due_at, parent_task_id, is_sign, sign_position, sign_note) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?,1,?,?)',
        (task['instance_id'], task['node_id'], task['spiff_task_id'], sign_name,
         target['id'], target['display_name'] or target['username'], '', 'single', new_status,
         due_at, task_id, position, note))
    new_id = cur.lastrowid
    _event(db, inst['id'], 'task_sign_added', user_id, user_name, {
        'task_id': task_id, 'sign_task_id': new_id, 'target': target['username'],
        'position': position, 'note': note,
    })
    try:
        notify_user(
            db, target['id'], '加签审批：%s' % (inst['title'] or inst['def_key']),
            body='%s 将「%s」加签给你（%s），请及时处理。' % (
                user_name or '同事', task['name'] or '审批',
                '先审后回到原审批人' if position == 'pre' else '原审批人已同意，待你确认'),
            plugin_id=inst['plugin_id'] or 'workflow',
            event_key='sign:%s:%s' % (inst['id'], new_id),
            url='/workflow/instance/%s' % inst['id'], instance_id=inst['id'],
            business_key=inst['business_key'] or '', commit=False)
    except Exception:
        pass
    db.commit()
    return new_id


def remind_overdue_tasks(db, hours=24, now=None, limit=200):
    """v13.9 超时提醒：待审批任务超过 N 小时未处理，向当前审批人提醒一次。

    同一任务只提醒一次；会签/加签任务各自计时。返回本次提醒条数。
    """
    now = now or datetime.now()
    cutoff = (now - timedelta(hours=max(1, int(hours)))).strftime('%Y-%m-%d %H:%M:%S')
    rows = db.execute(
        "SELECT t.*, i.title AS instance_title, i.business_key, i.plugin_id, i.initiator_name "
        "FROM wf_tasks t JOIN wf_instances i ON i.id=t.instance_id "
        "WHERE t.status='pending' AND i.status IN ('running','waiting') "
        "AND t.created_at<=? AND COALESCE(t.reminded_at,'')='' "
        "ORDER BY t.created_at LIMIT ?",
        (cutoff, int(limit))).fetchall()
    sent = 0
    for t in rows:
        if not t['assignee_id']:
            continue
        elapsed = max(1, int((now - datetime.strptime(t['created_at'], '%Y-%m-%d %H:%M:%S')).total_seconds() // 3600))
        try:
            notify_user(
                db, t['assignee_id'], '审批超时提醒：%s' % (t['instance_title'] or '待审批'),
                body='「%s」已等待 %d 小时，请尽快处理；如需他人先审可发起加签。' % (t['name'] or '审批', elapsed),
                plugin_id=t['plugin_id'] or 'workflow',
                event_key='timeout:%s' % t['id'],
                url='/workflow/instance/%s' % t['instance_id'], instance_id=t['instance_id'],
                business_key=t['business_key'] or '', commit=False)
            db.execute("UPDATE wf_tasks SET reminded_at=? WHERE id=?", (_now(), t['id']))
            sent += 1
        except Exception:
            continue
    db.commit()
    return sent


def _ensure_timeout_monitor(app):
    """进程内启动一个轻量守护线程，每小时扫描一次超时审批。"""
    if getattr(app, '_wf_timeout_monitor_started', False):
        return
    setattr(app, '_wf_timeout_monitor_started', True)
    # v17.9.49.0：多进程只让一个进程扫超时提醒，其余进程不再重复扫库
    try:
        import bg_leader
        if not bg_leader.acquire('wf_timeout_monitor'):
            return
    except Exception:
        pass

    def _loop():
        time.sleep(15)
        while True:
            try:
                with app.app_context():
                    con = _connect()
                    try:
                        remind_overdue_tasks(con, hours=timeout_hours(con))
                    finally:
                        con.close()
            except Exception as e:
                print('[workflow] 超时提醒扫描失败：%s' % e)
            time.sleep(3600)

    threading.Thread(target=_loop, name='wf-timeout-monitor', daemon=True).start()


def _upsert_approval_tasks(db, inst, node, spiff_task_id, context):
    existing = db.execute(
        'SELECT COUNT(*) c FROM wf_tasks WHERE instance_id=? AND spiff_task_id=? AND node_id=?',
        (inst['id'], spiff_task_id, node['id'])).fetchone()['c']
    if existing:
        return False
    users = _resolve_assignees(db, node.get('assignee'), context, inst['initiator_id'])
    task_name = node.get('name') or '审批'
    if not users and node.get('backup_assignee'):
        # v13.7：主审批人失效（离职/停用/找不到）→ 自动转备份人
        users = _resolve_assignees(db, node.get('backup_assignee'), context, inst['initiator_id'])
        if users:
            task_name = '%s（备份人）' % task_name
    if not users:
        fallback = _fallback_admin(db)
        users = [fallback] if fallback else []
        if users:
            task_name = '%s（平台管理员兜底）' % task_name
    mode = node.get('mode') or 'single'
    due_hours = int(node.get('due_hours') or timeout_hours(db))
    due_at = (datetime.now() + timedelta(hours=due_hours)).strftime('%Y-%m-%d %H:%M:%S')
    if mode == 'single':
        users = users[:1]
    if not users:
        raise RuntimeError('审批节点 %s 没有可用的审批人' % node.get('name'))
    for u in users:
        cur = db.execute(
            'INSERT INTO wf_tasks (instance_id, node_id, spiff_task_id, name, assignee_id, assignee_name, candidate_role, mode, due_at, require_comment, require_attachment, checklist_json, required_count) '
            'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (inst['id'], node['id'], spiff_task_id, task_name,
             u['id'], u['display_name'] or u['username'], node.get('candidate_role') or '', mode, due_at,
             1 if node.get('require_comment') else 0,
             1 if node.get('require_attachment') else 0,
             json.dumps(node.get('checklist') or [], ensure_ascii=False),
             int(node.get('required_count') or 0)))
        # v13.7：审批待办同步进工作台通知，点击直达流程实例
        try:
            trg = get_trigger_for_def(db, inst['def_key']) or {}
            notify_user(
                db, u['id'], '待审批：%s' % (inst['title'] or inst['def_key']),
                body='%s 提交的「%s」等待你处理。' % (inst['initiator_name'] or '同事', task_name),
                plugin_id=inst['plugin_id'] or 'workflow',
                event_key='task:%s:%s' % (inst['id'], spiff_task_id),
                url='/workflow/instance/%s' % inst['id'], instance_id=inst['id'],
                business_key=inst['business_key'] or '', commit=False)
        except Exception:
            pass
    return True


def _render_payload(payload, context, decision):
    if not isinstance(payload, dict):
        return payload or {}
    text = json.dumps(payload, ensure_ascii=False)
    text = text.replace('{{decision}}', str(decision))
    for k, v in (context or {}).items():
        text = text.replace('{{context.%s}}' % k, str(v))
    try:
        return json.loads(text)
    except Exception:
        return payload


def _execute_action(db, inst, node, wf_task, decision, context):
    action = node.get('action')
    handler = _resolve_action_handler(action, node.get('plugin') or '')
    if not handler:
        raise RuntimeError('动作未注册：%s（插件 %s 也未实现 workflow_action）' % (action, node.get('plugin') or '-'))
    ctx = {
        'db': db,
        'instance': dict(inst),
        'node': node,
        'task': wf_task,
        'decision': decision,
        'context': context,
        'actor_name': wf_task.data.get('last_actor') if wf_task is not None else '',
        'payload': _render_payload(node.get('payload'), context, decision),
    }
    # v14.1：所有插件的“审批通过后写回”动作统一过平台门禁——
    # 审批未全部完成不放行；放行后发一次性放行条，动作成功/失败都回写执行结果，门禁审计页可查。
    actor_name = ctx['actor_name'] or inst['initiator_name'] or ''
    gate = _gate_issue_for_instance(db, inst, str(action or ''), node.get('plugin') or '', actor_name)
    ctx['gate_token'] = gate['token']
    ctx['gate'] = gate
    try:
        result = handler(ctx)
    except Exception as e:
        try:
            gate_consume(db, gate['token'], 'failed', {'error': str(e)[:500]}, dict(inst).get('initiator_id'), actor_name)
        except Exception:
            pass
        raise
    result = result or {'ok': True}
    ok = result.get('ok') is not False if isinstance(result, dict) else True
    try:
        gate_consume(db, gate['token'], 'succeeded' if ok else 'failed',
                     {'message': str((result or {}).get('message') or '')[:300]}, dict(inst).get('initiator_id'), actor_name)
    except Exception as e:
        print('[门禁] 放行条回写失败 instance=%s action=%s：%s' % (inst['id'], action, e))
    return result


def _gate_issue_for_instance(db, inst, action_key, plugin_id, actor_name=''):
    """审批流程内动作执行前的门禁：本实例不得再有未处理审批任务，然后签发一次性放行条。

    与 gate_check() 的区别：gate_check 面向插件在流程外主动调用（按单据找实例、看状态）；
    本函数在流程引擎内部、审批刚通过但实例尚未置 completed 的瞬间调用，所以以“是否还有待审任务”为准，
    error 状态（上次动作失败后管理员重试）同样允许放行。"""
    init_tables(db)
    inst = dict(inst)
    pending = db.execute(
        "SELECT COUNT(*) c FROM wf_tasks WHERE instance_id=? AND status IN ('pending','pending_sign')",
        (inst['id'],)).fetchone()['c']
    if pending:
        raise RuntimeError('审批门禁拦截：本流程仍有 %d 个未处理审批任务，不能执行动作「%s」' % (pending, action_key))
    token = secrets.token_urlsafe(32)
    now = datetime.now()
    now_text = now.strftime('%Y-%m-%d %H:%M:%S')
    expires_at = (now + timedelta(minutes=30)).strftime('%Y-%m-%d %H:%M:%S')
    db.execute(
        'INSERT INTO wf_gate_tokens (token, plugin_id, action_key, event_key, record_type, record_id, '
        'business_key, instance_id, status, issued_to, issued_to_name, issued_at, expires_at) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (token, plugin_id or inst['plugin_id'] or 'platform', action_key, inst.get('event_key') or '',
         inst.get('record_type') or '', str(inst.get('record_id') or ''), inst.get('business_key') or '',
         inst['id'], 'issued', inst.get('initiator_id'), actor_name or '平台流程', now_text, expires_at))
    db.commit()
    return {'token': token, 'expires_at': expires_at, 'instance_id': inst['id']}


def _definition_node(definition, node_id):
    return _node_map(definition).get(node_id)


def _ready_tasks(wf):
    ensure_spiff()
    return [t for t in wf.get_tasks() if t.state == TaskState.READY]


def sync_runtime(db, inst, wf, definition):
    """推进引擎：执行就绪动作节点、创建审批任务；返回是否有状态变化。"""
    changed = True
    loops = 0
    while changed and loops < 100:
        loops += 1
        changed = False
        for t in _ready_tasks(wf):
            node = _definition_node(definition, t.task_spec.bpmn_id)
            if not node:
                continue
            if node['type'] == 'approval':
                if _upsert_approval_tasks(db, inst, node, str(t.id), json.loads(inst['context_json'] or '{}')):
                    changed = True
            elif node['type'] == 'action':
                # 先把“审批已完成、动作待执行”的状态落盘，动作失败后可从 error 重试
                _save_workflow(db, inst['id'], wf)
                result = _execute_action(db, inst, node, t, wf.data.get('decision', ''), json.loads(inst['context_json'] or '{}'))
                # v14.0.1.0：业务动作由“最后一位审批人”触发，事件 actor 记实际审批人而非发起人
                _event(db, inst['id'], 'action_executed', wf.data.get('last_actor_id') or inst['initiator_id'],
                       wf.data.get('last_actor') or inst['initiator_name'], {
                           'node': node['id'], 'action': node.get('action'), 'result': result
                       })
                t.complete()
                changed = True
        if changed:
            wf.do_engine_steps()
    wf.do_engine_steps()
    _save_workflow(db, inst['id'], wf)
    _sync_current_node(db, inst['id'], wf, definition)
    _finalize_if_complete(db, inst, wf)


def _sync_current_node(db, instance_id, wf, definition):
    ready = _ready_tasks(wf)
    names = []
    for t in ready:
        node = _definition_node(definition, t.task_spec.bpmn_id)
        if node:
            names.append(node.get('name') or node['id'])
    db.execute('UPDATE wf_instances SET current_node=?, updated_at=? WHERE id=?',
               (' / '.join(names), _now(), instance_id))


def _finalize_if_complete(db, inst, wf):
    if not wf.is_completed():
        return
    decision = wf.data.get('decision', '')
    status = 'returned' if decision == 'return' else ('rejected' if decision == 'reject' else 'completed')
    db.execute('UPDATE wf_instances SET status=?, decision=?, ended_at=?, updated_at=? WHERE id=?',
               (status, decision, _now(), _now(), inst['id']))
    _event(db, inst['id'], 'instance_completed', wf.data.get('last_actor_id') or inst['initiator_id'],
           wf.data.get('last_actor') or inst['initiator_name'],
           {'status': status, 'decision': decision, 'initiator': inst['initiator_name']})
    if status in ('rejected', 'returned'):
        # 审批未通过：立即作废该实例已发放但未使用的放行条，防止插件“先拿条后驳回”。
        revoke_gate_tokens(db, inst['id'], '审批结果：%s' % status)
    if status in ('completed', 'returned'):
        # v13.7：审批结果回写工作台通知（驳回由 _notify_instance_rejected 带审批意见发送）
        try:
            _notify_instance_finished(db, inst, status, commit=False)
        except Exception:
            pass
    _queue_event(db, inst['id'], 'workflow.%s' % status, {'instance_id': inst['id'], 'decision': decision})


def _queue_event(db, instance_id, event_type, payload):
    subs = db.execute('SELECT * FROM wf_subscriptions WHERE event_type=? AND enabled=1', (event_type,)).fetchall()
    event_id = db.execute('SELECT MAX(id) id FROM wf_events WHERE instance_id=?', (instance_id,)).fetchone()['id']
    for s in subs:
        db.execute(
            'INSERT INTO wf_outbox (instance_id, event_id, target_plugin, action, payload_json) VALUES (?,?,?,?,?)',
            (instance_id, event_id, s['plugin_id'], s['action'], json.dumps(payload, ensure_ascii=False)))


def start_instance(db, def_key, plugin_id='platform', record_type='', record_id='', business_key='',
                   title='', context=None, initiator_id=None, initiator_name='', version=None,
                   event_key='', rule=None):
    ensure_spiff()
    init_tables(db)
    seed_defaults(db)
    row, ver = get_current_version(db, def_key)
    if not row:
        raise RuntimeError('流程不存在：%s' % def_key)
    if version:
        ver = db.execute('SELECT * FROM wf_definition_versions WHERE def_key=? AND version=?',
                         (def_key, int(version))).fetchone()
    if not ver:
        raise RuntimeError('流程版本不存在：%s v%s' % (def_key, version))
    definition = json.loads(ver['graph_json'])
    context = context or {}
    context.setdefault('business_key', business_key)
    context.setdefault('title', title)
    if initiator_id is None and has_request_context():
        initiator_id = session.get('user_id')
        initiator_name = initiator_name or session.get('user_name', '')
    if not initiator_id and initiator_name:
        # v16.0.2.0：服务间上报（无登录会话）只带用户名，按用户名/账号反查发起人，
        # 否则外部插件上报会直接 500「缺少发起人」。
        try:
            _row = db.execute('SELECT id, display_name, username FROM users WHERE deleted=0 AND '
                              '(username=? OR display_name=?) ORDER BY id LIMIT 1',
                              (initiator_name, initiator_name)).fetchone()
            if _row:
                initiator_id = _row['id']
                initiator_name = _row['display_name'] or _row['username'] or initiator_name
        except Exception:
            pass
    if not initiator_id:
        raise RuntimeError('缺少发起人')
    instance_id = uuid.uuid4().hex
    _rule = rule or {}
    db.execute(
        'INSERT INTO wf_instances (id, def_key, def_version, plugin_id, event_key, record_type, record_id, business_key, title, '
        'initiator_id, initiator_name, status, context_json, rule_id, rule_name, rule_conditions) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (instance_id, def_key, ver['version'], plugin_id, str(event_key or ''), str(record_type or ''), str(record_id or ''),
         business_key or '', title or business_key or def_key, initiator_id, initiator_name, 'running',
         json.dumps(context, ensure_ascii=False), int(_rule.get('id') or 0),
         str(_rule.get('rule_name') or ''),
         json.dumps(_rule.get('conditions') or [], ensure_ascii=False)))
    inst = db.execute('SELECT * FROM wf_instances WHERE id=?', (instance_id,)).fetchone()
    _event(db, instance_id, 'instance_started', initiator_id, initiator_name, {
        'def_key': def_key, 'version': ver['version'], 'business_key': business_key
    })
    db.commit()
    try:
        wf = _workflow_from_version(ver, context, instance_id)
        wf.do_engine_steps()
        _save_workflow(db, instance_id, wf)
        sync_runtime(db, inst, wf, definition)
        db.commit()
    except Exception as e:
        db.execute("UPDATE wf_instances SET status='error', last_error=?, updated_at=? WHERE id=?",
                   (str(e)[:2000], _now(), instance_id))
        _event(db, instance_id, 'instance_error', initiator_id, initiator_name, {'error': str(e)})
        db.commit()
        raise
    return db.execute('SELECT * FROM wf_instances WHERE id=?', (instance_id,)).fetchone()


def _task_allowed(task, user_id, role):
    # 平台管理员是最终兜底审批人，可处理任意待审批任务（但仍不能重复处理已完成任务）
    if role in ('platform_admin','admin'):
        return True
    if task['assignee_id'] and int(task['assignee_id']) == int(user_id):
        return True
    if task['candidate_role'] and task['candidate_role'] == role:
        return True
    return False


def transfer_task(db, task_id, target_user, operator_id=None, operator_name='', role=''):
    """v14 转办：把待审批任务转给另一个在职用户，原审批人不再处理。"""
    init_tables(db)
    task = db.execute('SELECT * FROM wf_tasks WHERE id=?', (task_id,)).fetchone()
    if not task:
        raise RuntimeError('审批任务不存在')
    if task['status'] != 'pending':
        raise RuntimeError('只能转办待审批任务')
    # v14.0.0.1 安全修复：转办原先不校验操作人，任何登录用户都能把别人的待审任务
    # 转给自己再通过（实测外部人员借此通过了“管理员审批”）。只允许当前审批人或平台管理员转办。
    operator_allowed = (role in ('platform_admin','admin')
                        or (operator_id is not None and task['assignee_id']
                            and int(task['assignee_id']) == int(operator_id)))
    if not operator_allowed:
        raise RuntimeError('只有当前审批人或平台管理员可以转办该任务')
    target = _user_by_username_or_name(db, target_user)
    if not target:
        raise RuntimeError('转办对象不存在或已停用')
    if int(target['id']) == int(task['assignee_id'] or 0):
        raise RuntimeError('不能转办给当前审批人自己')
    db.execute('UPDATE wf_tasks SET assignee_id=?, assignee_name=? WHERE id=? AND status=?',
               (target['id'], target['display_name'] or target['username'], task_id, 'pending'))
    _event(db, task['instance_id'], 'task_transferred', operator_id, operator_name, {
        'task_id': task_id, 'from': task['assignee_name'], 'to': target['display_name'] or target['username'],
    })
    inst = db.execute('SELECT * FROM wf_instances WHERE id=?', (task['instance_id'],)).fetchone()
    try:
        notify_user(db, target['id'], '转办待审批：%s' % (inst['title'] or inst['def_key']),
                    body='%s 把「%s」转给你处理。' % (operator_name or task['assignee_name'], task['name']),
                    plugin_id=inst['plugin_id'] or 'workflow', event_key='transfer:%s:%s' % (inst['id'], task_id),
                    url='/workflow/instance/%s' % inst['id'], instance_id=inst['id'], commit=False)
    except Exception:
        pass
    db.commit()
    return True


def urge_instance(db, instance_id, operator_id=None, operator_name=''):
    """v14 催办：只给当前待办人发通知，不改变审批状态。"""
    init_tables(db)
    inst = db.execute('SELECT * FROM wf_instances WHERE id=?', (instance_id,)).fetchone()
    if not inst:
        raise RuntimeError('流程实例不存在')
    tasks = [t for t in get_tasks(db, instance_id) if t['status'] in ('pending', 'pending_sign')]
    if not tasks:
        raise RuntimeError('当前没有待处理任务')
    for t in tasks:
        if not t['assignee_id']:
            continue
        try:
            notify_user(db, t['assignee_id'], '催办：%s' % (inst['title'] or inst['def_key']),
                        body='%s 催你处理「%s」。' % (operator_name or '同事', t['name']),
                        plugin_id=inst['plugin_id'] or 'workflow',
                        event_key='urge:%s:%s:%s' % (instance_id, t['id'], _now()),
                        url='/workflow/instance/%s' % instance_id, instance_id=instance_id, commit=False)
        except Exception:
            pass
    _event(db, instance_id, 'urged', operator_id, operator_name, {'tasks': len(tasks)})
    db.commit()
    return len(tasks)


def approve_task(db, task_id, user_id, user_name, role, decision, comment='', attachment='', checklist=''):
    init_tables(db)
    task = db.execute('SELECT * FROM wf_tasks WHERE id=?', (task_id,)).fetchone()
    if not task:
        raise RuntimeError('审批任务不存在')
    if task['status'] != 'pending':
        raise RuntimeError('该任务已处理：%s' % task['status'])
    if not _task_allowed(task, user_id, role):
        raise RuntimeError('无权处理该审批任务')
    if decision not in ('approve', 'reject', 'return'):
        raise RuntimeError('不支持的审批动作')
    if decision == 'approve':
        if int(task['require_comment'] or 0) and not str(comment or '').strip():
            raise RuntimeError('该步骤要求填写审批意见')
        if int(task['require_attachment'] or 0) and not str(attachment or '').strip():
            raise RuntimeError('该步骤要求上传附件')
        try:
            need = json.loads(task['checklist_json'] or '[]')
        except Exception:
            need = []
        if need:
            try:
                got = json.loads(checklist or '[]')
            except Exception:
                got = []
            if isinstance(got, dict):
                got = [k for k, v in got.items() if v]
            missing = [x for x in need if x not in got]
            if missing:
                raise RuntimeError('请逐项确认检查项：%s' % '、'.join(missing))
    inst = db.execute('SELECT * FROM wf_instances WHERE id=?', (task['instance_id'],)).fetchone()
    if not inst or inst['status'] in ('completed', 'rejected', 'cancelled'):
        raise RuntimeError('流程已结束，不能继续审批')
    ver = db.execute('SELECT * FROM wf_definition_versions WHERE def_key=? AND version=?',
                     (inst['def_key'], inst['def_version'])).fetchone()
    definition = json.loads(ver['graph_json'])
    node = _definition_node(definition, task['node_id'])
    wf = _load_workflow(inst)

    # v13.5：原子抢占任务，防止两人并发审批同一节点导致动作重复执行。
    # 依赖 wf_tasks.status='pending' 条件更新；后到者 rowcount=0 直接失败。
    _checked = checklist if str(checklist or '').strip() else (task['checklist_json'] or '[]')
    cur = db.execute('UPDATE wf_tasks SET status=?, decision=?, comment=?, completed_at=?, attachment_path=?, checklist_json=? '
                     "WHERE id=? AND status='pending'",
                     ({'approve': 'approved', 'reject': 'rejected', 'return': 'returned'}[decision], decision,
                      comment or '', _now(), attachment or '', _checked, task_id))
    if cur.rowcount != 1:
        raise RuntimeError('该任务已被其他人处理，请刷新后查看')
    _event(db, inst['id'], 'task_decided', user_id, user_name, {
        'task_id': task_id, 'node': task['node_id'], 'decision': decision, 'comment': comment or '',
        'is_sign': bool(task['is_sign']), 'sign_position': task['sign_position'] or '',
    })

    # 前加签：被加签人先审。同意后不推进引擎，把原审批任务恢复为待审；
    # 驳回/退回则取消原任务，走正常结束分支。
    if int(task['is_sign'] or 0) and (task['sign_position'] or '') == 'pre':
        parent = db.execute('SELECT * FROM wf_tasks WHERE id=?', (task['parent_task_id'],)).fetchone()
        if not parent:
            raise RuntimeError('前加签的原审批任务不存在')
        if decision == 'approve':
            if parent['status'] != 'pending_sign':
                raise RuntimeError('原审批任务状态已变化，请刷新后查看')
            db.execute(
                "UPDATE wf_tasks SET status='pending', decision='', comment='', completed_at=NULL WHERE id=?",
                (parent['id'],))
            _event(db, inst['id'], 'task_sign_returned', user_id, user_name, {
                'sign_task_id': task_id, 'parent_task_id': parent['id'], 'decision': 'approve',
            })
            try:
                if parent['assignee_id']:
                    notify_user(
                        db, parent['assignee_id'], '加签已通过：%s' % (inst['title'] or inst['def_key']),
                        body='你加签的「%s」已由 %s 先行同意，现回到你处理。' % (
                            task['name'] or '审批', user_name or '被加签人'),
                        plugin_id=inst['plugin_id'] or 'workflow',
                        event_key='signback:%s:%s' % (inst['id'], task_id),
                        url='/workflow/instance/%s' % inst['id'], instance_id=inst['id'],
                        business_key=inst['business_key'] or '', commit=False)
            except Exception:
                pass
            db.commit()
            return db.execute('SELECT * FROM wf_instances WHERE id=?', (inst['id'],)).fetchone()
        db.execute("UPDATE wf_tasks SET status='cancelled', decision=?, comment=?, completed_at=? WHERE id=?",
                   (decision, comment or '', _now(), parent['id']))

    spiff_task = next((t for t in wf.get_tasks() if str(t.id) == task['spiff_task_id']), None)
    if not spiff_task:
        # 有可能已经被其它会签任务完成
        db.commit()
        return inst

    mode = task['mode'] or 'single'
    complete_it = True
    if mode == 'countersign' and decision == 'approve':
        siblings = db.execute(
            'SELECT * FROM wf_tasks WHERE instance_id=? AND spiff_task_id=? AND id<>?',
            (inst['id'], task['spiff_task_id'], task_id)).fetchall()
        complete_it = all(s['status'] == 'approved' for s in siblings)
    if mode == 'quota' and decision == 'approve':
        required = int(task['required_count'] or 1)
        siblings = db.execute(
            'SELECT * FROM wf_tasks WHERE instance_id=? AND spiff_task_id=? AND id<>?',
            (inst['id'], task['spiff_task_id'], task_id)).fetchall()
        approved = 1 + sum(1 for x in siblings if x['status'] == 'approved')
        complete_it = approved >= max(1, required)
        if complete_it:
            db.execute("UPDATE wf_tasks SET status='cancelled', completed_at=? WHERE instance_id=? AND spiff_task_id=? AND status='pending'",
                       (_now(), inst['id'], task['spiff_task_id']))
    if mode == 'quota' and decision != 'approve':
        db.execute("UPDATE wf_tasks SET status='cancelled', completed_at=? WHERE instance_id=? AND spiff_task_id=? AND status='pending'",
                   (_now(), inst['id'], task['spiff_task_id']))
    if mode == 'countersign' and decision == 'reject':
        db.execute("UPDATE wf_tasks SET status='cancelled', completed_at=? WHERE instance_id=? AND spiff_task_id=? AND status='pending'",
                   (_now(), inst['id'], task['spiff_task_id']))
    if mode == 'any':
        db.execute("UPDATE wf_tasks SET status='cancelled', completed_at=? WHERE instance_id=? AND spiff_task_id=? AND status='pending' AND id<>?",
                   (_now(), inst['id'], task['spiff_task_id'], task_id))
    if complete_it:
        choice = 'approve' if decision == 'approve' else ('reject' if decision == 'reject' else 'return')
        wf.data['decision'] = choice
        wf.data['last_actor'] = user_name
        wf.data['last_actor_id'] = user_id
        spiff_task.data['decision'] = choice
        spiff_task.data['last_actor'] = user_name
        spiff_task.complete()
        try:
            wf.do_engine_steps()
            _save_workflow(db, inst['id'], wf)
            sync_runtime(db, inst, wf, definition)
            _run_reject_writeback(db, inst, task, definition, user_name, comment)
        except Exception as e:
            db.execute("UPDATE wf_instances SET status='error', last_error=?, updated_at=? WHERE id=?",
                       (str(e)[:2000], _now(), inst['id']))
            _event(db, inst['id'], 'instance_error', user_id, user_name, {'error': str(e)})
            db.commit()
            raise
    _save_workflow(db, inst['id'], wf)
    db.commit()
    return db.execute('SELECT * FROM wf_instances WHERE id=?', (inst['id'],)).fetchone()


def _run_reject_writeback(db, inst, wf_task, definition, actor_name='', comment=''):
    """流程以「驳回」结束时，调用插件注册的驳回写回动作（只执行一次）。"""
    cur = db.execute('SELECT status FROM wf_instances WHERE id=?', (inst['id'],)).fetchone()
    if not cur or cur['status'] != 'rejected':
        return
    # 优先用实例创建时记录的事件键，避免同一模板绑定多个事件时取错 on_withdraw 钩子
    ev_key = (inst['event_key'] if 'event_key' in inst.keys() else '') or ''
    trg = None
    if ev_key:
        event = get_event(ev_key)
    else:
        trg = get_trigger_for_def(db, inst['def_key'])
        event = get_event(trg['event_key']) if trg else None
    hook = (event or {}).get('on_reject') or {}
    # v13.6：无论插件是否配置驳回写回，都向发起人写一条工作台通知。
    # 通知按「实例 + 事件」幂等，可安全重试；写回失败时先不通知，避免用户
    # 看到“已驳回”但业务实际停在 error。
    if not hook.get('key'):
        _notify_instance_rejected(db, inst, wf_task, definition, actor_name, comment)
        return
    done = db.execute("SELECT 1 FROM wf_events WHERE instance_id=? AND event_type='reject_writeback'",
                      (inst['id'],)).fetchone()
    if done:
        _notify_instance_rejected(db, inst, wf_task, definition, actor_name, comment)
        return
    handler = _resolve_action_handler(hook['key'], hook.get('plugin') or (event or {}).get('plugin') or '')
    if not handler:
        raise RuntimeError('驳回写回动作未注册：%s' % hook['key'])
    # wf_task 是审批前读出的行，comment 此时还没写回；重新取一次，供插件审计留痕
    fresh_task = db.execute('SELECT * FROM wf_tasks WHERE id=?', (wf_task['id'],)).fetchone()
    ctx = {
        'db': db,
        'instance': dict(inst),
        'node': {'id': 'reject_writeback', 'type': 'action', 'action': hook['key'],
                 'plugin': hook.get('plugin') or ''},
        'task': fresh_task or wf_task,
        'decision': 'reject',
        'comment': comment or '',
        'context': json.loads(inst['context_json'] or '{}'),
        'actor_name': actor_name,
        'payload': {},
    }
    result = handler(ctx)
    _event(db, inst['id'], 'reject_writeback', inst['initiator_id'], actor_name,
           {'action': hook['key'], 'result': result or {}})
    _notify_instance_rejected(db, inst, wf_task, definition, actor_name, comment)
    db.commit()


def cancel_instance(db, instance_id, actor_id, actor_name, reason=''):
    inst = db.execute('SELECT * FROM wf_instances WHERE id=?', (instance_id,)).fetchone()
    if not inst:
        raise RuntimeError('流程不存在')
    if inst['status'] in ('completed', 'rejected', 'cancelled', 'withdrawn'):
        return inst
    db.execute("UPDATE wf_instances SET status='cancelled', ended_at=?, updated_at=? WHERE id=?",
               (_now(), _now(), instance_id))
    db.execute("UPDATE wf_tasks SET status='cancelled', completed_at=? WHERE instance_id=? AND status IN ('pending','pending_sign')",
               (_now(), instance_id))
    _event(db, instance_id, 'instance_cancelled', actor_id, actor_name, {'reason': reason})
    revoke_gate_tokens(db, instance_id, '流程已取消：%s' % (reason or ''))
    db.commit()
    return db.execute('SELECT * FROM wf_instances WHERE id=?', (instance_id,)).fetchone()


def withdraw_instance(db, instance_id, actor_id, actor_name, role='', reason=''):
    """v13.9 发起人撤回：审批未完成且业务动作尚未落地时，允许发起人撤回后重新发起。

    - 只允许发起人本人或平台管理员；
    - 已经执行过业务动作（action_executed）不允许撤回，避免“审批已生效又回滚”；
    - 撤回不删除历史实例，单号唯一索引只约束 running/waiting/error，可重新发起。
    """
    inst = db.execute('SELECT * FROM wf_instances WHERE id=?', (instance_id,)).fetchone()
    if not inst:
        raise RuntimeError('流程不存在')
    if role not in ('platform_admin','admin') and int(inst['initiator_id'] or 0) != int(actor_id or 0):
        raise RuntimeError('只有发起人本人或平台管理员可以撤回')
    if inst['status'] not in ('running', 'waiting'):
        raise RuntimeError('当前流程状态为「%s」，不能撤回' % inst['status'])
    if not str(reason or '').strip():
        raise RuntimeError('撤回必须填写原因')
    acted = db.execute(
        "SELECT 1 FROM wf_events WHERE instance_id=? AND event_type='action_executed' LIMIT 1",
        (instance_id,)).fetchone()
    if acted:
        raise RuntimeError('业务动作已经落地，不能撤回；如需变更请走更正/重新发起流程')
    now = _now()
    pending = db.execute(
        "SELECT * FROM wf_tasks WHERE instance_id=? AND status IN ('pending','pending_sign')",
        (instance_id,)).fetchall()
    for t in pending:
        try:
            if t['assignee_id']:
                notify_user(
                    db, t['assignee_id'], '审批已撤回：%s' % (inst['title'] or inst['def_key']),
                    body='%s 撤回了该审批，无需继续处理。原因：%s' % (
                        actor_name or '发起人', str(reason)[:200]),
                    plugin_id=inst['plugin_id'] or 'workflow',
                    event_key='withdraw:%s:%s' % (instance_id, t['id']),
                    url='/workflow/instance/%s' % instance_id, instance_id=instance_id,
                    business_key=inst['business_key'] or '', commit=False)
        except Exception:
            pass
    db.execute(
        "UPDATE wf_tasks SET status='cancelled', comment=?, completed_at=? "
        "WHERE instance_id=? AND status IN ('pending','pending_sign')",
        (('流程撤回：' + str(reason))[:500], now, instance_id))
    db.execute(
        "UPDATE wf_instances SET status='withdrawn', decision='withdraw', ended_at=?, updated_at=? WHERE id=?",
        (now, now, instance_id))
    _event(db, instance_id, 'instance_withdrawn', actor_id, actor_name, {'reason': str(reason)[:500]})
    revoke_gate_tokens(db, instance_id, '发起人撤回：%s' % str(reason)[:200])
    # 插件撤回钩子：把“待审批”业务态退回草稿/已撤回，不吞掉原单据
    trg = get_trigger_for_def(db, inst['def_key'])
    event = get_event(trg['event_key']) if trg else None
    hook = (event or {}).get('on_withdraw') or {}
    if hook.get('key'):
        handler = _resolve_action_handler(hook['key'], hook.get('plugin') or (event or {}).get('plugin') or '')
        if handler:
            try:
                result = handler({
                    'db': db, 'instance': dict(inst),
                    'node': {'id': 'withdraw', 'type': 'action', 'action': hook['key'],
                             'plugin': hook.get('plugin') or ''},
                    'task': pending[0] if pending else None, 'decision': 'withdraw',
                    'context': dict(json.loads(inst['context_json'] or '{}'), reason=str(reason)),
                    'actor_name': actor_name, 'payload': {},
                })
                _event(db, instance_id, 'withdraw_writeback', inst['initiator_id'], actor_name,
                       {'action': hook['key'], 'result': result or {}})
            except Exception as e:
                db.execute("UPDATE wf_instances SET last_error=? WHERE id=?",
                           ('撤回写回失败：%s' % str(e)[:1500], instance_id))
                _event(db, instance_id, 'withdraw_writeback_error', actor_id, actor_name,
                       {'error': str(e)})
    db.commit()
    try:
        notify_user(
            db, inst['initiator_id'], '审批已撤回：%s' % (inst['title'] or inst['def_key']),
            body='流程已撤回，业务单据已退回可编辑状态。原因：%s' % str(reason)[:200],
            plugin_id=inst['plugin_id'] or 'workflow',
            event_key='withdraw_ack:%s' % instance_id,
            url='/workflow/instance/%s' % instance_id, instance_id=instance_id,
            business_key=inst['business_key'] or '', commit=False)
        db.commit()
    except Exception:
        pass
    return db.execute('SELECT * FROM wf_instances WHERE id=?', (instance_id,)).fetchone()


def retry_instance(db, instance_id, actor_id, actor_name):
    inst = db.execute('SELECT * FROM wf_instances WHERE id=?', (instance_id,)).fetchone()
    if not inst:
        raise RuntimeError('流程不存在')
    if inst['status'] != 'error':
        raise RuntimeError('只有 error 状态可以重试')
    ver = db.execute('SELECT * FROM wf_definition_versions WHERE def_key=? AND version=?',
                     (inst['def_key'], inst['def_version'])).fetchone()
    definition = json.loads(ver['graph_json'])
    wf = _load_workflow(inst)
    db.execute("UPDATE wf_instances SET status='running', last_error='', updated_at=? WHERE id=?",
               (_now(), instance_id))
    _event(db, instance_id, 'instance_retry', actor_id, actor_name, {})
    db.commit()
    try:
        sync_runtime(db, inst, wf, definition)
        db.commit()
    except Exception as e:
        db.execute("UPDATE wf_instances SET status='error', last_error=?, updated_at=? WHERE id=?",
                   (str(e)[:2000], _now(), instance_id))
        db.commit()
        raise
    return db.execute('SELECT * FROM wf_instances WHERE id=?', (instance_id,)).fetchone()


# ============================================================
# 查询 / 待办
# ============================================================

def list_definitions(db):
    return db.execute(
        'SELECT d.*, (SELECT COUNT(*) FROM wf_instances i WHERE i.def_key=d.def_key) AS instance_count '
        'FROM wf_definitions d ORDER BY d.updated_at DESC').fetchall()


def list_versions(db, def_key):
    return db.execute(
        'SELECT version, name, checksum, published_by, published_at FROM wf_definition_versions '
        'WHERE def_key=? ORDER BY version DESC', (def_key,)).fetchall()


def list_instances(db, status='', plugin_id='', limit=100):
    sql = 'SELECT * FROM wf_instances WHERE 1=1'
    params = []
    if status:
        sql += ' AND status=?'
        params.append(status)
    if plugin_id:
        sql += ' AND plugin_id=?'
        params.append(plugin_id)
    sql += ' ORDER BY created_at DESC LIMIT ?'
    params.append(int(limit))
    return db.execute(sql, params).fetchall()


def my_instances(db, user_id, status='', limit=20):
    sql = 'SELECT * FROM wf_instances WHERE initiator_id=?'
    params = [user_id]
    if status:
        sql += ' AND status=?'
        params.append(status)
    sql += ' ORDER BY created_at DESC LIMIT ?'
    params.append(int(limit))
    return db.execute(sql, params).fetchall()


def open_instances(db, limit=20):
    return db.execute(
        "SELECT * FROM wf_instances WHERE status IN ('running','waiting','error') "
        "ORDER BY CASE status WHEN 'error' THEN 0 ELSE 1 END, created_at DESC LIMIT ?",
        (limit,)).fetchall()


def get_instance(db, instance_id):
    return db.execute('SELECT * FROM wf_instances WHERE id=?', (instance_id,)).fetchone()


def get_tasks(db, instance_id):
    return db.execute('SELECT * FROM wf_tasks WHERE instance_id=? ORDER BY id', (instance_id,)).fetchall()


def business_entry_url(inst):
    """审批/通知的入口 URL：业务单挂的审批回到业务页，其余回审批详情。

    v17.11.5.0：转测研发会签不再把人扔到独立审批页——待办、我的审批、站内通知
    统一落到转测单页的审批卡（#wf-approval），审批人能看到整张单子；
    独立审批页仍留在业务页的「查看完整审批流」里，需要加签/转办/催办时再去。
    """
    iid = ''
    try:
        iid = (inst['id'] if not isinstance(inst, dict) else inst.get('id')) or ''
        record_type = inst['record_type'] if not isinstance(inst, dict) else inst.get('record_type')
        raw = inst['context_json'] if not isinstance(inst, dict) else inst.get('context_json')
        if (record_type or '') == 'qt_transfer':
            ctx = json.loads(raw or '{}')
            cid = int(ctx.get('campaign_id') or 0)
            round_id = int(ctx.get('round_id') or 0)
            if cid:
                from flask import url_for
                url = url_for('dept_testing.task_detail', cid=cid, tab='transfer')
                if round_id:
                    url += '&rid=%d' % round_id
                return url + '#wf-approval'
    except Exception:
        pass
    return '/workflow/instance/%s' % iid


def get_events(db, instance_id):
    return db.execute('SELECT * FROM wf_events WHERE instance_id=? ORDER BY seq', (instance_id,)).fetchall()


def my_tasks(db, user_id, role):
    return db.execute(
        "SELECT t.*, i.def_key, i.title AS instance_title, i.business_key, i.plugin_id, i.initiator_name, i.status AS instance_status "
        "FROM wf_tasks t JOIN wf_instances i ON i.id=t.instance_id "
        "WHERE t.status='pending' AND i.status IN ('running','waiting') "
        "AND ((t.assignee_id IS NOT NULL AND t.assignee_id=?) OR (t.candidate_role<>'' AND t.candidate_role=?)) "
        "ORDER BY CASE WHEN t.due_at='' THEN 1 ELSE 0 END, t.due_at, t.id", (user_id, role)).fetchall()


def _user_for_name(db, username):
    return db.execute(
        "SELECT * FROM users WHERE (username=? OR display_name=?) AND is_active=1 AND COALESCE(deleted,0)=0 LIMIT 1",
        (username, username)).fetchone()


def _plugin_label(db, plugin_id):
    """插件展示名/图标；流程本身作为独立模块展示。"""
    if plugin_id == 'workflow':
        return '流程与审批', '🔄'
    try:
        row = db.execute('SELECT name, icon FROM plugin_registry WHERE id=?', (plugin_id,)).fetchone()
        if row:
            return row['name'] or plugin_id, row['icon'] or '🔌'
    except Exception:
        pass
    return plugin_id or '平台', '🔌'


def _notification_user(db, user_id=None, user_name=''):
    if user_id:
        row = db.execute(
            'SELECT * FROM users WHERE id=? AND is_active=1 AND COALESCE(deleted,0)=0', (user_id,)).fetchone()
        if row:
            return row
    if user_name:
        return _user_for_name(db, user_name)
    return None


def notify_user(db, user_id, title, body='', plugin_id='workflow', event_key='',
                url='', instance_id='', business_key='', user_name='', commit=True):
    """向用户管理中的具体人员写一条工作台通知（同一实例同一事件只写一次）。"""
    u = _notification_user(db, user_id, user_name)
    if not u:
        return None
    instance_id = str(instance_id or '')[:100]
    event_key = str(event_key or '')[:100]
    plugin_id = str(plugin_id or 'workflow')[:50]
    title = str(title or '')[:200]
    body = str(body or '')[:2000]
    business_key = str(business_key or '')[:200]
    url = str(url or '').strip()[:500]
    # 通知只允许站内单斜杠路径，避免存储 javascript:/协议相对地址。
    if (not url.startswith('/') or url.startswith('//')
            or '\\' in url or '\r' in url or '\n' in url):
        url = ''
    if instance_id and event_key:
        dup = db.execute(
            'SELECT * FROM wf_notifications WHERE instance_id=? AND user_id=? AND event_key=? '
            'ORDER BY id DESC LIMIT 1', (instance_id, u['id'], event_key)).fetchone()
        if dup:
            return dup
    try:
        cur = db.execute(
            'INSERT INTO wf_notifications '
            '(user_id, username, display_name, plugin_id, event_key, title, body, url, instance_id, business_key) '
            'VALUES (?,?,?,?,?,?,?,?,?,?)',
            (u['id'], u['username'] or '', u['display_name'] or u['username'] or '',
             plugin_id, event_key, title, body, url, instance_id, business_key))
        new_id = cur.lastrowid
    except sqlite3.IntegrityError:
        # 并发同实例同事件：唯一索引兜底，返回已存在的那条
        if instance_id and event_key:
            return db.execute(
                'SELECT * FROM wf_notifications WHERE instance_id=? AND user_id=? AND event_key=? '
                'ORDER BY id DESC LIMIT 1',
                (instance_id, u['id'], event_key)).fetchone()
        raise
    if commit:
        db.commit()
    return db.execute('SELECT * FROM wf_notifications WHERE id=?', (new_id,)).fetchone()


def _notify_instance_rejected(db, inst, wf_task, definition, actor_name='', comment=''):
    """流程最终被驳回后，通知发起人；与插件是否注册驳回写回无关。"""
    u = _notification_user(db, inst['initiator_id'], inst['initiator_name'])
    if not u:
        return None
    trg = get_trigger_for_def(db, inst['def_key'])
    event_key = (trg['event_key'] if trg else '') or ''
    try:
        node = _definition_node(definition, wf_task['node_id']) if wf_task else {}
    except Exception:
        node = {}
    node_name = node.get('name') or node.get('label') or (wf_task['name'] if wf_task else '审批节点')
    comment = (comment or (wf_task['comment'] if wf_task and 'comment' in wf_task.keys() else '') or '未填写意见')
    body = '审批节点「%s」由 %s 驳回：%s' % (node_name, actor_name or '审批人', comment)
    return notify_user(
        db, u['id'], '审批驳回：%s' % (inst['title'] or inst['def_key']),
        body=body, plugin_id=inst['plugin_id'] or 'workflow', event_key=event_key,
        url='/workflow/instance/%s' % inst['id'], instance_id=inst['id'],
        business_key=inst['business_key'] or '', commit=False)


def _notify_instance_finished(db, inst, status, commit=False):
    """审批通过/退回后通知发起人；与工作台审批进度贯通。"""
    u = _notification_user(db, inst['initiator_id'], inst['initiator_name'])
    if not u:
        return None
    trg = get_trigger_for_def(db, inst['def_key'])
    event_key = (trg['event_key'] if trg else '') or ''
    title = '审批通过：%s' % (inst['title'] or inst['def_key']) if status == 'completed' else \
            '审批退回：%s' % (inst['title'] or inst['def_key'])
    body = '流程已完成，业务状态已写回。' if status == 'completed' else '流程已退回发起人，请修改后重新提交。'
    return notify_user(
        db, u['id'], title, body=body, plugin_id=inst['plugin_id'] or 'workflow',
        event_key='%s:%s' % (event_key, status),
        url='/workflow/instance/%s' % inst['id'], instance_id=inst['id'],
        business_key=inst['business_key'] or '', commit=commit)


def notifications_for_user(db, user_id, limit=50):
    if not user_id:
        return []
    return db.execute(
        "SELECT * FROM wf_notifications WHERE user_id=? ORDER BY "
        "CASE WHEN read_at='' THEN 0 ELSE 1 END, id DESC LIMIT ?",
        (user_id, int(limit))).fetchall()


def collect_notification_groups(db, user_id, limit=50):
    """工作台按插件分组的通知列表。"""
    rows = notifications_for_user(db, user_id, limit=limit)
    groups = []
    idx = {}
    for r in rows:
        pid = r['plugin_id'] or 'workflow'
        if pid not in idx:
            name, icon = _plugin_label(db, pid)
            idx[pid] = len(groups)
            groups.append({'plugin_id': pid, 'plugin_name': name, 'icon': icon,
                           'kind': 'notice', 'items': []})
        groups[idx[pid]]['items'].append(r)
    return groups


def unread_notification_count(db, user_id):
    if not user_id:
        return 0
    row = db.execute("SELECT COUNT(*) c FROM wf_notifications WHERE user_id=? AND read_at=''",
                     (user_id,)).fetchone()
    return row['c'] if row else 0


def mark_notification_read(db, notification_id, user_id):
    row = db.execute('SELECT * FROM wf_notifications WHERE id=? AND user_id=?',
                     (notification_id, user_id)).fetchone()
    if not row:
        return None
    if not row['read_at']:
        db.execute('UPDATE wf_notifications SET read_at=? WHERE id=?', (_now(), notification_id))
        db.commit()
        row = db.execute('SELECT * FROM wf_notifications WHERE id=?', (notification_id,)).fetchone()
    return row


def mark_all_notifications_read(db, user_id):
    cur = db.execute(
        "UPDATE wf_notifications SET read_at=? WHERE user_id=? AND read_at=''", (_now(), user_id))
    db.commit()
    return max(0, cur.rowcount or 0)


def workbench_modules(db, user):
    """流程待办作为一个插件模块返回，供工作台统一按插件渲染。"""
    username = user.get('username') if isinstance(user, dict) else str(user or '')
    items = collect_my_todos(db, username)
    if not items:
        return []
    return [{'plugin_id': 'workflow', 'plugin_name': '流程与审批', 'icon': '🔄',
             'kind': 'todo', 'items': items}]


def _parse_dt(text):
    try:
        return datetime.strptime(str(text or '').replace('T', ' ')[:19], '%Y-%m-%d %H:%M:%S')
    except Exception:
        return None


def _gate_row_to_dict(row):
    if not row:
        return {}
    d = dict(row)
    d['allowed'] = d.get('status') == 'issued' and d.get('execution_status') == 'pending'
    return d


def _find_gate_instance(db, plugin_id, event_key='', record_type='', record_id='', business_key=''):
    """找这条业务单据最近一次审批实例；优先 event_key，其次单据键。

    这里刻意不按 action_key 猜模板：action_key 是插件动作，审批实例由 event_key 绑定。
    外部插件调用时必须带 event_key，避免同一单据有多种审批时拿错。
    """
    sql = 'SELECT * FROM wf_instances WHERE plugin_id=?'
    params = [plugin_id]
    if event_key:
        sql += ' AND event_key=?'
        params.append(event_key)
    if record_type and record_id not in (None, ''):
        sql += ' AND record_type=? AND record_id=?'
        params += [str(record_type), str(record_id)]
    elif business_key:
        sql += ' AND business_key=?'
        params.append(str(business_key))
    else:
        return None
    sql += ' ORDER BY created_at DESC, id DESC LIMIT 1'
    return db.execute(sql, params).fetchone()


def _gate_reason(inst):
    if not inst:
        return 'no_instance', '未找到该业务的审批记录，请先提交审批'
    st = (inst['status'] or '').strip()
    if st == 'completed':
        pending = inst['_pending_tasks'] if '_pending_tasks' in inst.keys() else 0
        if pending:
            return 'tasks_pending', '审批状态为已完成，但仍有未处理任务，请刷新审批记录'
        return 'allowed', '审批已通过'
    if st in ('running', 'waiting'):
        return 'pending', '审批未完成，当前卡在：%s' % (inst['current_node'] or '审批中')
    if st == 'error':
        return 'error', '审批通过但业务动作执行失败，需在审批中心重试后放行'
    if st == 'rejected':
        return 'rejected', '审批已驳回，需修改后重新提交'
    if st == 'returned':
        return 'returned', '审批已退回，需修改后重新提交'
    if st == 'cancelled':
        return 'cancelled', '审批已取消，需重新发起'
    if st == 'withdrawn':
        return 'withdrawn', '审批已撤回，需重新发起'
    return 'unknown', '审批状态异常：%s' % st


def gate_check(db, plugin_id, action_key, event_key='', record_type='', record_id='',
               business_key='', issue=True, ttl_minutes=30, issued_by=None, issued_by_name=''):
    """平台审批门禁：检查某业务动作是否已完成审批；通过则发一张一次性放行条。

    返回结构固定，插件/页面可以直接按 allowed 决定按钮是否可点：
      {allowed, code, reason, instance_id, instance_status, current_node, token, expires_at}

    注意：
    - 审批状态与执行状态分开；本函数只判断“审批是否完成”，不判断业务动作是否成功；
    - 同一业务/动作在有效期内复用未使用的放行条，避免重复点击生成大量令牌；
    - 审批驳回/撤回/取消时，平台会自动 revoke 未使用的放行条。
    """
    init_tables(db)
    plugin_id = str(plugin_id or '').strip()
    action_key = str(action_key or '').strip()
    if not plugin_id or not action_key:
        raise ValueError('plugin_id 和 action_key 不能为空')
    inst = _find_gate_instance(db, plugin_id, event_key, record_type, record_id, business_key)
    if inst:
        pending = db.execute(
            "SELECT COUNT(*) c FROM wf_tasks WHERE instance_id=? AND status IN ('pending','pending_sign')",
            (inst['id'],)).fetchone()['c']
        if pending:
            inst = dict(inst)
            inst['_pending_tasks'] = pending
    code, reason = _gate_reason(inst)
    result = {
        'allowed': code == 'allowed',
        'code': code,
        'reason': reason,
        'instance_id': (inst['id'] if inst else ''),
        'instance_status': (inst['status'] if inst else ''),
        'current_node': (inst['current_node'] if inst else ''),
        'token': '',
        'expires_at': '',
    }
    if code != 'allowed' or not issue:
        return result

    # 复用有效期内未使用的放行条
    now = datetime.now()
    now_text = now.strftime('%Y-%m-%d %H:%M:%S')
    row = db.execute(
        "SELECT * FROM wf_gate_tokens WHERE plugin_id=? AND action_key=? AND instance_id=? "
        "AND status='issued' AND execution_status='pending' AND (expires_at='' OR expires_at>?) "
        "ORDER BY id DESC LIMIT 1",
        (plugin_id, action_key, inst['id'], now_text)).fetchone()
    if row:
        result['token'] = row['token']
        result['expires_at'] = row['expires_at']
        return result

    token = secrets.token_urlsafe(32)
    expires_at = (now + timedelta(minutes=max(1, int(ttl_minutes or 30)))).strftime('%Y-%m-%d %H:%M:%S')
    db.execute(
        'INSERT INTO wf_gate_tokens (token, plugin_id, action_key, event_key, record_type, record_id, '
        'business_key, instance_id, status, issued_to, issued_to_name, issued_at, expires_at) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (token, plugin_id, action_key, str(event_key or ''), str(record_type or ''), str(record_id or ''),
         str(business_key or ''), inst['id'], 'issued', issued_by, issued_by_name or '插件',
         now_text, expires_at))
    db.commit()
    result['token'] = token
    result['expires_at'] = expires_at
    return result


def gate_consume(db, token, result='succeeded', detail=None, operator_id=None, operator_name=''):
    """插件凭放行条执行动作后回写执行结果。

    - 成功：execution_status=succeeded，令牌作废，业务侧可展示“审批通过、执行成功”；
    - 失败：execution_status=failed，令牌作废，业务侧必须展示“审批通过、执行失败”，
      并保留审批实例，运营可在审批中心重试或重新发起；
    - 重复回写：同一结果幂等返回；不同结果拒绝，避免把失败改成功。
    """
    init_tables(db)
    row = db.execute('SELECT * FROM wf_gate_tokens WHERE token=?', (str(token or '').strip(),)).fetchone()
    if not row:
        raise RuntimeError('放行条不存在')
    if row['status'] == 'revoked':
        raise RuntimeError('放行条已作废：%s' % (row['revoke_reason'] or '审批状态变化'))
    if row['status'] == 'expired':
        raise RuntimeError('放行条已过期，请重新检查审批状态')
    if row['status'] == 'used':
        if (row['execution_status'] or '') == result and (row['result_json'] or '{}') == json.dumps(detail or {}, ensure_ascii=False):
            return {'ok': True, 'idempotent': True, 'execution_status': row['execution_status']}
        raise RuntimeError('放行条已使用，不能改写执行结果')
    expires = _parse_dt(row['expires_at'])
    if expires and datetime.now() > expires:
        db.execute("UPDATE wf_gate_tokens SET status='expired', updated_at=? WHERE id=?", (_now(), row['id']))
        db.commit()
        raise RuntimeError('放行条已过期，请重新检查审批状态')
    if result not in ('succeeded', 'failed'):
        raise RuntimeError('执行结果只能是 succeeded / failed')
    detail_json = json.dumps(detail or {}, ensure_ascii=False)
    db.execute(
        "UPDATE wf_gate_tokens SET status='used', used_at=?, used_by=?, used_by_name=?, "
        "execution_status=?, result_json=?, updated_at=? WHERE id=? AND status='issued'",
        (_now(), operator_id, operator_name or '', result, detail_json, _now(), row['id']))
    db.commit()
    return {'ok': True, 'execution_status': result, 'instance_id': row['instance_id']}


def revoke_gate_tokens(db, instance_id, reason=''):
    """作废某审批实例下所有未使用的放行条（驳回/撤回/取消时自动调用）。"""
    if not instance_id:
        return 0
    cur = db.execute(
        "UPDATE wf_gate_tokens SET status='revoked', revoke_reason=?, updated_at=? "
        "WHERE instance_id=? AND status='issued'",
        (str(reason or '')[:500], _now(), str(instance_id)))
    return cur.rowcount


def gate_void(db, token, reason=''):
    """手工作废单张放行条（管理员/插件变更时使用）。"""
    row = db.execute('SELECT * FROM wf_gate_tokens WHERE token=?', (str(token or '').strip(),)).fetchone()
    if not row:
        raise RuntimeError('放行条不存在')
    if row['status'] == 'used':
        raise RuntimeError('已使用的放行条不能作废')
    db.execute("UPDATE wf_gate_tokens SET status='revoked', revoke_reason=?, updated_at=? WHERE id=?",
               (str(reason or '')[:500], _now(), row['id']))
    db.commit()
    return {'ok': True}


def gate_list(db, plugin_id='', status='', limit=100):
    sql = 'SELECT * FROM wf_gate_tokens WHERE 1=1'
    params = []
    if plugin_id:
        sql += ' AND plugin_id=?'
        params.append(plugin_id)
    if status:
        sql += ' AND status=?'
        params.append(status)
    sql += ' ORDER BY id DESC LIMIT ?'
    params.append(max(1, min(int(limit or 100), 500)))
    return [_gate_row_to_dict(r) for r in db.execute(sql, params).fetchall()]


def gate_audit_csv(db, limit=500):
    """导出放行条审计（只读，给审计员/管理员排查“审批过了但业务没执行”）。"""
    import csv
    import io
    rows = gate_list(db, limit=limit)
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(['放行条', '插件', '动作', '单据类型', '单据ID', '审批实例', '状态',
                     '执行状态', '发放时间', '过期时间', '使用时间', '使用人', '执行结果'])
    for r in rows:
        writer.writerow([r.get('token'), r.get('plugin_id'), r.get('action_key'),
                         r.get('record_type'), r.get('record_id'), r.get('instance_id'),
                         r.get('status'), r.get('execution_status'), r.get('issued_at'),
                         r.get('expires_at'), r.get('used_at'), r.get('used_by_name'),
                         r.get('result_json')])
    return out.getvalue()


def collect_my_todos(db, username):
    """供工作台 collect_my_todos 聚合使用，返回与 WBS 一致的待办结构。"""
    u = _user_for_name(db, username)
    if not u:
        return []
    rows = my_tasks(db, u['id'], u['role'])
    items = []
    for r in rows:
        due = (r['due_at'] or '')[:10]
        days = None
        if due:
            try:
                days = (datetime.strptime(due, '%Y-%m-%d').date() - datetime.now().date()).days
            except Exception:
                days = None
        if days is None:
            level = 'none'
        elif days < 0:
            level = 'overdue'
        elif days <= 1:
            level = 'soon'
        elif days <= 3:
            level = 'near'
        else:
            level = 'later'
        items.append({
            'title': '%s：%s' % (r['instance_title'] or r['def_key'], r['name']),
            'url': '/workflow/instance/%s' % r['instance_id'],
            'due': due,
            'days_left': days if days is not None else 9999,
            'level': level,
            'status': '待审批',
            'wbs_code': '',
            'project': r['instance_title'] or r['def_key'],
            'plugin_id': r['plugin_id'] or 'platform',
            'instance_id': r['instance_id'],
        })
    return items


def list_subscriptions(db):
    return db.execute('SELECT * FROM wf_subscriptions ORDER BY id DESC').fetchall()


def add_subscription(db, plugin_id, event_type, action):
    plugin_id = (plugin_id or '').strip()
    event_type = (event_type or '').strip()
    action = (action or '').strip()
    if not plugin_id or not event_type or not action:
        raise ValueError('插件、事件、动作都不能为空')
    if not re.match(r'^[a-z0-9][a-z0-9_\-]*$', plugin_id):
        raise ValueError('插件 ID 只能使用小写字母、数字、下划线、短横线')
    db.execute(
        'INSERT INTO wf_subscriptions (plugin_id, event_type, action) VALUES (?,?,?) '
        'ON CONFLICT(plugin_id,event_type,action) DO UPDATE SET enabled=1',
        (plugin_id, event_type, action))
    db.commit()


def delete_subscription(db, sub_id):
    db.execute('DELETE FROM wf_subscriptions WHERE id=?', (int(sub_id),))
    db.commit()


def outbox_rows(db, status=''):
    sql = 'SELECT * FROM wf_outbox WHERE 1=1'
    params = []
    if status:
        sql += ' AND status=?'
        params.append(status)
    sql += ' ORDER BY id DESC LIMIT 200'
    return db.execute(sql, params).fetchall()


def dispatch_outbox(db, limit=20):
    rows = db.execute(
        "SELECT * FROM wf_outbox WHERE status IN ('pending','failed') AND (next_retry_at='' OR next_retry_at<=?) "
        "ORDER BY id LIMIT ?", (_now(), int(limit))).fetchall()
    done = 0
    for r in rows:
        handler = _resolve_action_handler(r['action'], r['target_plugin'] or '')
        if not handler:
            db.execute("UPDATE wf_outbox SET status='dead', last_error=?, updated_at=? WHERE id=?",
                       ('动作未注册：%s' % r['action'], _now(), r['id']))
            continue
        try:
            db.execute("UPDATE wf_outbox SET status='processing', updated_at=? WHERE id=?", (_now(), r['id']))
            db.commit()
            inst = get_instance(db, r['instance_id'])
            handler({'db': db, 'instance': dict(inst) if inst else {}, 'node': {},
                     'task': None, 'decision': (inst['decision'] if inst else ''), 'context': {},
                     'payload': json.loads(r['payload_json'] or '{}')})
            db.execute("UPDATE wf_outbox SET status='success', updated_at=? WHERE id=?", (_now(), r['id']))
            done += 1
        except Exception as e:
            retry = int(r['retry_count'] or 0) + 1
            status = 'dead' if retry >= 5 else 'failed'
            next_at = (datetime.now() + timedelta(minutes=min(60, 2 ** retry))).strftime('%Y-%m-%d %H:%M:%S')
            db.execute('UPDATE wf_outbox SET status=?, retry_count=?, next_retry_at=?, last_error=?, updated_at=? WHERE id=?',
                       (status, retry, next_at, str(e)[:1000], _now(), r['id']))
    db.commit()
    return done


def stats(db):
    return {
        'definitions': db.execute('SELECT COUNT(*) c FROM wf_definitions').fetchone()['c'],
        'running': db.execute("SELECT COUNT(*) c FROM wf_instances WHERE status IN ('running','waiting')").fetchone()['c'],
        'error': db.execute("SELECT COUNT(*) c FROM wf_instances WHERE status='error'").fetchone()['c'],
        'pending_tasks': db.execute("SELECT COUNT(*) c FROM wf_tasks WHERE status='pending'").fetchone()['c'],
        'dead_outbox': db.execute("SELECT COUNT(*) c FROM wf_outbox WHERE status='dead'").fetchone()['c'],
        'pending_starts': db.execute("SELECT COUNT(*) c FROM wf_trigger_queue WHERE status='pending'").fetchone()['c'],
        'events': len(_EVENT_META),
    }
