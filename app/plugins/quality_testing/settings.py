# -*- coding: utf-8 -*-
"""质量测试套壳插件的配置存取。

配置落在插件自己的库（data/quality_testing.db）里的 qt_settings 表，
单行键值，平台管理员可在插件内改，不必再改源码重启。

优先级：插件库里保存的值 > 环境变量 > 代码默认值。
环境变量给运维用（容器化/临时联调不想进后台改），默认值给首次安装用。
"""
import os

DEFAULT_BASE_URL = os.environ.get('QT_BASE_URL', 'http://127.0.0.1:8010')
DEFAULT_SSO_KEY = os.environ.get('QT_SSO_KEY', 'qt-platform-sso-2026')
DEFAULT_TIMEOUT = int(os.environ.get('QT_TIMEOUT', '5'))


def ensure_table(db):
    db.execute(
        "CREATE TABLE IF NOT EXISTS qt_settings ("
        "  id INTEGER PRIMARY KEY,"
        "  base_url TEXT NOT NULL DEFAULT '',"
        "  sso_key TEXT NOT NULL DEFAULT '',"
        "  timeout_sec INTEGER NOT NULL DEFAULT 5,"
        "  updated_at TEXT,"
        "  updated_by TEXT"
        ")")
    db.execute("INSERT OR IGNORE INTO qt_settings (id, base_url, sso_key, timeout_sec) VALUES (1, '', '', 5)")


def load(db):
    """读配置：库里没填的项回退到环境变量/默认值。"""
    ensure_table(db)
    row = db.execute("SELECT * FROM qt_settings WHERE id=1").fetchone()
    base = (row['base_url'] if row and row['base_url'] else '').strip() or DEFAULT_BASE_URL
    key = (row['sso_key'] if row and row['sso_key'] else '').strip() or DEFAULT_SSO_KEY
    timeout = (row['timeout_sec'] if row and row['timeout_sec'] else 0) or DEFAULT_TIMEOUT
    return {
        'base_url': base.rstrip('/'),
        'sso_key': key,
        'timeout': int(timeout),
        'saved': bool(row and row['base_url']),
        'updated_at': (row['updated_at'] or '') if row else '',
        'updated_by': (row['updated_by'] or '') if row else '',
    }


def save(db, base_url, sso_key, timeout, actor=''):
    ensure_table(db)
    db.execute(
        "UPDATE qt_settings SET base_url=?, sso_key=?, timeout_sec=?, updated_at=datetime('now','localtime'),"
        " updated_by=? WHERE id=1",
        ((base_url or '').strip().rstrip('/'), (sso_key or '').strip(), int(timeout or 5), actor))
    db.commit()


def sso_endpoint(base_url):
    return base_url.rstrip('/') + '/api/auth/platform-sso'
