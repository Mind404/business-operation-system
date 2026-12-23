# -*- coding: utf-8 -*-
"""资料中心（file_center）数据层。

只负责本插件自己的库：
  app/data/file_center.db
  app/plugins/file_center/uploads/releases

旧插件的库一律只读，见 sources.py。
"""
import json
import os
import sqlite3
from datetime import datetime

from flask import current_app, has_app_context

PLUGIN_ID = 'file_center'
PLUGIN_NAME = '资料中心'


def now():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def app_root():
    if has_app_context():
        return os.path.dirname(os.path.abspath(current_app.config['DATABASE']))
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def data_dir():
    p = os.path.join(app_root(), 'data')
    os.makedirs(p, exist_ok=True)
    return p


def db_path():
    return os.path.join(data_dir(), 'file_center.db')


def release_root():
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'uploads', 'releases')
    os.makedirs(p, exist_ok=True)
    return p


# v17.9.49.0 性能：切 journal_mode 每次都要取独占锁，多进程多线程并发时是主要卡顿源。
# 库已是 WAL 后不再重复执行，进程内只需确认一次。
_WAL_READY = False
_SCHEMA_READY = False


def connect():
    global _WAL_READY
    con = sqlite3.connect(db_path(), timeout=15)
    con.row_factory = sqlite3.Row
    if not _WAL_READY:
        try:
            if (con.execute('PRAGMA journal_mode').fetchone() or [''])[0].lower() != 'wal':
                con.execute('PRAGMA journal_mode=WAL')
        except Exception:
            pass
        _WAL_READY = True
    con.execute('PRAGMA foreign_keys=ON')
    return con


def rel(path):
    if not path:
        return ''
    try:
        return os.path.relpath(os.path.abspath(path), app_root()).replace('\\', '/')
    except Exception:
        return path or ''


def abspath(path):
    if not path:
        return ''
    if os.path.isabs(path):
        return path
    return os.path.join(app_root(), path.replace('/', os.sep))


def safe_json(value):
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return value or '{}'


def json_load(value, default=None):
    try:
        return json.loads(value or '{}')
    except Exception:
        return default if default is not None else {}


SCHEMA = [
    '''CREATE TABLE IF NOT EXISTS fc_files (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_key TEXT NOT NULL UNIQUE,
        sha256 TEXT DEFAULT '',
        size INTEGER DEFAULT 0,
        ext TEXT DEFAULT '',
        original_name TEXT DEFAULT '',
        stored_path TEXT DEFAULT '',
        source_plugin TEXT DEFAULT '',
        source_type TEXT DEFAULT '',
        source_id TEXT DEFAULT '',
        source_url TEXT DEFAULT '',
        page_url TEXT DEFAULT '',
        category TEXT DEFAULT '',
        title TEXT DEFAULT '',
        business_no TEXT DEFAULT '',
        product_code TEXT DEFAULT '',
        version_no TEXT DEFAULT '',
        owner TEXT DEFAULT '',
        participants TEXT DEFAULT '',
        uploader TEXT DEFAULT '',
        source_time TEXT DEFAULT '',
        first_seen TEXT DEFAULT '',
        last_seen TEXT DEFAULT '',
        status TEXT DEFAULT 'active',
        context_json TEXT DEFAULT '{}',
        note TEXT DEFAULT '',
        created_at TEXT DEFAULT '',
        updated_at TEXT DEFAULT ''
    )''',
    '''CREATE TABLE IF NOT EXISTS fc_links (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        file_id INTEGER NOT NULL,
        plugin TEXT DEFAULT '',
        entity_type TEXT DEFAULT '',
        entity_id TEXT DEFAULT '',
        business_no TEXT DEFAULT '',
        product_code TEXT DEFAULT '',
        version_no TEXT DEFAULT '',
        relation TEXT DEFAULT '',
        page_url TEXT DEFAULT '',
        confidence TEXT DEFAULT 'original',
        detail_json TEXT DEFAULT '{}',
        created_at TEXT DEFAULT ''
    )''',
    '''CREATE TABLE IF NOT EXISTS fc_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        file_id INTEGER DEFAULT 0,
        bundle_id INTEGER DEFAULT 0,
        event_type TEXT DEFAULT '',
        actor TEXT DEFAULT '',
        at TEXT DEFAULT '',
        detail_json TEXT DEFAULT '{}'
    )''',
    '''CREATE TABLE IF NOT EXISTS fc_bundles (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        bundle_key TEXT NOT NULL UNIQUE,
        bundle_no TEXT DEFAULT '',
        product_code TEXT DEFAULT '',
        version_no TEXT DEFAULT '',
        phase TEXT DEFAULT 'review',
        status TEXT DEFAULT 'building',
        review_status TEXT DEFAULT '',
        review_submitted_by TEXT DEFAULT '',
        review_submitted_at TEXT DEFAULT '',
        review_note TEXT DEFAULT '',
        released_at TEXT DEFAULT '',
        zip_path TEXT DEFAULT '',
        manifest_path TEXT DEFAULT '',
        report_html_path TEXT DEFAULT '',
        report_docx_path TEXT DEFAULT '',
        notes_html_path TEXT DEFAULT '',
        notes_docx_path TEXT DEFAULT '',
        sha256 TEXT DEFAULT '',
        size INTEGER DEFAULT 0,
        missing_json TEXT DEFAULT '[]',
        error TEXT DEFAULT '',
        generated_at TEXT DEFAULT '',
        frozen_at TEXT DEFAULT '',
        created_at TEXT DEFAULT '',
        updated_at TEXT DEFAULT ''
    )''',
    '''CREATE TABLE IF NOT EXISTS fc_bundle_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        bundle_id INTEGER NOT NULL,
        file_id INTEGER DEFAULT 0,
        role TEXT DEFAULT '',
        rel_path TEXT DEFAULT '',
        sha256 TEXT DEFAULT '',
        size INTEGER DEFAULT 0,
        status TEXT DEFAULT 'ok',
        note TEXT DEFAULT '',
        created_at TEXT DEFAULT ''
    )''',
    '''CREATE TABLE IF NOT EXISTS fc_traces (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        trace_key TEXT NOT NULL UNIQUE,
        trace_no TEXT DEFAULT '',
        kind TEXT DEFAULT 'version',
        product_code TEXT DEFAULT '',
        version_no TEXT DEFAULT '',
        demand_no TEXT DEFAULT '',
        order_id INTEGER DEFAULT 0,
        source TEXT DEFAULT 'release',
        snapshot_json TEXT DEFAULT '{}',
        html_path TEXT DEFAULT '',
        sha256 TEXT DEFAULT '',
        generated_at TEXT DEFAULT '',
        frozen_at TEXT DEFAULT '',
        created_by TEXT DEFAULT '',
        created_at TEXT DEFAULT '',
        updated_at TEXT DEFAULT ''
    )''',
    '''CREATE TABLE IF NOT EXISTS fc_scan_state (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source TEXT NOT NULL UNIQUE,
        status TEXT DEFAULT '',
        detail TEXT DEFAULT '',
        scanned_at TEXT DEFAULT '',
        updated_at TEXT DEFAULT ''
    )''',
    '''CREATE TABLE IF NOT EXISTS fc_checks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        object_type TEXT NOT NULL,
        object_id INTEGER NOT NULL,
        object_key TEXT DEFAULT '',
        path TEXT DEFAULT '',
        expected_sha TEXT DEFAULT '',
        actual_sha TEXT DEFAULT '',
        expected_size INTEGER DEFAULT 0,
        actual_size INTEGER DEFAULT 0,
        status TEXT DEFAULT '',
        detail TEXT DEFAULT '',
        checked_at TEXT DEFAULT '',
        UNIQUE(object_type, object_id)
    )''',
    'CREATE INDEX IF NOT EXISTS idx_fc_files_plugin ON fc_files(source_plugin, category)',
    'CREATE INDEX IF NOT EXISTS idx_fc_files_plugin_status ON fc_files(source_plugin, status)',
    'CREATE INDEX IF NOT EXISTS idx_fc_files_version ON fc_files(product_code, version_no)',
    'CREATE INDEX IF NOT EXISTS idx_fc_files_status ON fc_files(status)',
    'CREATE INDEX IF NOT EXISTS idx_fc_links_file ON fc_links(file_id)',
    'CREATE INDEX IF NOT EXISTS idx_fc_events_file ON fc_events(file_id)',
    'CREATE INDEX IF NOT EXISTS idx_fc_bundle_version ON fc_bundles(product_code, version_no, phase)',
    'CREATE INDEX IF NOT EXISTS idx_fc_traces_version ON fc_traces(product_code, version_no, kind)',
    'CREATE INDEX IF NOT EXISTS idx_fc_traces_demand ON fc_traces(demand_no)',
    'CREATE INDEX IF NOT EXISTS idx_fc_checks_status ON fc_checks(status)',
    'CREATE INDEX IF NOT EXISTS idx_fc_checks_time ON fc_checks(checked_at)',
]


def ensure_schema():
    """建表/建索引进程内只做一次（旧实现每次 connect 后都跑一遍 DDL，反复取写锁）。"""
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return
    con = connect()
    try:
        for sql in SCHEMA:
            con.execute(sql)
        con.commit()
        _SCHEMA_READY = True
    finally:
        con.close()


def upsert_scan_state(source, status, detail=''):
    con = connect()
    try:
        row = con.execute('SELECT id FROM fc_scan_state WHERE source=?', (source,)).fetchone()
        if row:
            con.execute('UPDATE fc_scan_state SET status=?,detail=?,scanned_at=?,updated_at=? WHERE id=?',
                        (status, detail[:500], now(), now(), row['id']))
        else:
            con.execute('INSERT INTO fc_scan_state(source,status,detail,scanned_at,updated_at) VALUES (?,?,?,?,?)',
                        (source, status, detail[:500], now(), now()))
        con.commit()
    finally:
        con.close()


def event(file_id=None, bundle_id=None, event_type='', actor='', detail=None):
    con = connect()
    try:
        con.execute('INSERT INTO fc_events(file_id,bundle_id,event_type,actor,at,detail_json) VALUES (?,?,?,?,?,?)',
                    (int(file_id or 0), int(bundle_id or 0), event_type, actor or '',
                     now(), safe_json(detail or {})))
        con.commit()
    finally:
        con.close()
