# -*- coding: utf-8 -*-
"""
业务高效运转系统 - Flask Web应用
适用于内网Windows部署，SQLite轻量数据库
"""
import os
import sys
# 便携版兼容：确保脚本所在目录（app\）在模块搜索路径中。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sqlite3
import json
import re
import secrets
import random
import io
import gzip
import importlib
from datetime import datetime, date, timedelta
import time
import threading

# v13.0.0 恢复闸门：整库恢复时若其它线程仍在读写同一库，SQLite 在线 backup 会与活动事务冲突，
# 抛 disk I/O error 并把后续请求打成 500（用户侧表现为"点恢复没反应、系统坏掉"）。
# 恢复期间短暂拦住新请求，完成后必定放行。
_RESTORE_GATE = threading.Event()
_RESTORE_LOCK = threading.Lock()

from flask import Flask, render_template, request, redirect, url_for, jsonify, g, session, flash, send_file, send_from_directory, current_app, Response, has_app_context
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash
import perms

# v17.9.8.0：SQLite 连接请求级兜底回收。
# 历史代码里有大量 sqlite3.connect(...) 直接取数、调用方未 close 的地方；单请求看不出问题，
# 但 20 人同时刷新时文件句柄会一路涨到 1024，waitress 的 select() 直接崩。
# 这里统一登记“请求内新建的连接”，请求结束关闭；已经手动 close 的连接重复 close 也不会报错。
_ORIG_SQLITE_CONNECT = sqlite3.connect

def _tracked_sqlite_connect(*args, **kwargs):
    conn = _ORIG_SQLITE_CONNECT(*args, **kwargs)
    try:
        if has_app_context():
            conns = getattr(g, '_all_db_conns', None)
            if conns is None:
                conns = []
                setattr(g, '_all_db_conns', conns)
            conns.append(conn)
    except Exception:
        pass
    return conn

sqlite3.connect = _tracked_sqlite_connect

app = Flask(__name__)

# v17.9.48.0：模板字节码落盘缓存。
# 每个进程第一次渲染某个模板都要现场编译（单个复杂模板 0.3~0.4s，Windows 更慢），
# 4 个工作进程 × 每个用户第一次点某页 = 一次明显卡顿。开启字节码缓存后只有首次编译，
# 之后直接读缓存；auto_reload 关闭，避免每次渲染都去 stat 模板文件。
try:
    from jinja2 import FileSystemBytecodeCache as _FSBC
    _JINJA_CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', '.jinja_cache')
    os.makedirs(_JINJA_CACHE, exist_ok=True)
    app.jinja_env.bytecode_cache = _FSBC(_JINJA_CACHE)
    app.jinja_env.auto_reload = False
except Exception as _e:
    print('[模板缓存] 初始化跳过: %s' % _e, flush=True)

try:
    from config import (APP_VERSION, BACKUP_DB_KEEP, BACKUP_FILES_KEEP,
                        BACKUP_MANUAL_FILES_KEEP, HEAVY_BACKUP_INTERVAL_HOURS,
                        STORAGE_C_FREE_MIN_GB, STORAGE_DATA_USED_MAX_PCT)
except Exception:
    APP_VERSION = '13.0.0.11'
    BACKUP_DB_KEEP = 7
    BACKUP_FILES_KEEP = 2
    BACKUP_MANUAL_FILES_KEEP = 7
    HEAVY_BACKUP_INTERVAL_HOURS = 168
    STORAGE_C_FREE_MIN_GB = 20
    STORAGE_DATA_USED_MAX_PCT = 80

import lock_service  # v17.8.28.0：锁定变更审批（需求方案/测试方案/版本范围）
import email_service  # v17.9.13.0：工作台新待办的一次性邮件入口提醒

# v12.7.2 性能优化：WSGI 层 gzip 压缩中间件（静态文件也能压缩，15MB manifest→~4MB）
class GzipMiddleware:
    """轻量 gzip 中间件：对文本类型响应自动压缩，减少局域网传输时间。"""
    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        accept_encoding = environ.get('HTTP_ACCEPT_ENCODING', '')
        if 'gzip' not in accept_encoding.lower():
            return self.wsgi_app(environ, start_response)

        # v12.7.5 修复：gzip 决策必须为「每次请求独立」的局部状态。
        # 原实现用 self._do_gzip（实例属性）跨请求共享，waitress 多线程下并发请求会互相污染：
        # 大响应（>1KB 置 True）与小响应（保存接口约 57 字节）同时进入时，小响应被误压缩
        # 但响应头未更新（Content-Length 未移除、无 Content-Encoding），
        # 导致 waitress 报 "application-written content exceeded ... Content-Length header" 并截断响应体，
        # 前端解析保存结果失败 → 数据看似丢失。改为 __call__ 内局部容器，每请求独立。
        state = {'do_gzip': False}
        def custom_start_response(status, headers, exc_info=None):
            headers_list = list(headers)
            headers_dict = dict(headers_list)
            content_type = headers_dict.get('Content-Type', '')
            content_length = int(headers_dict.get('Content-Length', 0) or 0)
            compressible = (content_type.startswith('text/') or
                            'application/json' in content_type or
                            'application/javascript' in content_type or
                            'application/xml' in content_type)
            if compressible and content_length > 1024:
                state['do_gzip'] = True
                # 移除 Content-Length（压缩后大小变了），加 gzip 头
                headers_list = [(k, v) for k, v in headers_list if k.lower() != 'content-length']
                headers_list.append(('Content-Encoding', 'gzip'))
                headers_list.append(('Vary', 'Accept-Encoding'))
            return start_response(status, headers_list, exc_info)

        result = self.wsgi_app(environ, custom_start_response)
        if state['do_gzip']:
            data = b''.join(result)
            compressed = gzip.compress(data, compresslevel=4)  # v17.9.49.0：6→4，体积多 0.7%，CPU 省 35%
            return [compressed]
        return result

app.wsgi_app = GzipMiddleware(app.wsgi_app)
# v12.2.0 安全加固：SECRET_KEY 自动生成并持久化（首次启动生成 secret.key，后续读取）
_SECRET_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'secret.key')
def _load_or_create_secret(path):
    try:
        if os.path.exists(path):
            with open(path, 'r', encoding='utf-8') as f:
                key = f.read().strip()
            if key:
                try:
                    os.chmod(path, 0o600)
                except Exception:
                    pass
                return key
        key = os.urandom(32).hex()
        with open(path, 'w', encoding='utf-8') as f:
            f.write(key)
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass
        return key
    except Exception as e:
        # 写文件失败时也不能退回固定字符串：固定密钥等于所有实例共享会话签名。
        print(f'[警告] secret.key 生成失败，使用本次进程随机密钥（{e}）；重启后会话会失效')
        return os.urandom(32).hex()
app.config['SECRET_KEY'] = _load_or_create_secret(_SECRET_PATH)
app.config['DATABASE'] = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'business.db')
# v12.2.0 会话安全：登录会话 12 小时过期
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(hours=12)
# v12.5.28 安全加固：
# ① 请求体大小上限 512MB：部门测试单个被测产物上限 200MB，新建任务可一次带多个文件；
#    64MB 的旧上限会让 70MB 的包直接 413，和页面“单个 200MB”口径冲突。512MB 仍给
#    多文件 + 表单留余量，同时保留总请求上限，避免无界请求耗尽内存/磁盘。
# ② Session cookie 显式加固：HttpOnly（防 JS 窃取）+ SameSite=Lax（缓解跨站请求伪造 CSRF）
app.config['MAX_CONTENT_LENGTH'] = 512 * 1024 * 1024
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'

# ============================================================
# v12.2.0 登录失败限流：同账号 5 次失败锁定 5 分钟（进程内计数，重启清零）
# ============================================================
_LOGIN_FAILS = {}
_LOGIN_MAX_FAILS = 5
_LOGIN_LOCK_SECONDS = 300


def _check_login_locked(username):
    """返回剩余锁定秒数；未锁定返回 None"""
    rec = _LOGIN_FAILS.get(username)
    if not rec:
        return None
    if rec['locked_until'] and time.time() < rec['locked_until']:
        return int(rec['locked_until'] - time.time()) + 1
    return None


def _record_login_fail(username):
    rec = _LOGIN_FAILS.setdefault(username, {'fails': 0, 'locked_until': 0})
    rec['fails'] += 1
    if rec['fails'] >= _LOGIN_MAX_FAILS:
        rec['locked_until'] = time.time() + _LOGIN_LOCK_SECONDS
        rec['fails'] = 0


def _record_login_success(username):
    _LOGIN_FAILS.pop(username, None)


def _is_hashed(pwd):
    """判断密码是否为哈希存储（werkzeug 生成的哈希以算法: 前缀开头）"""
    return bool(pwd) and (pwd.startswith(('scrypt:', 'pbkdf2:', 'sha256$', 'md5$')) or '$' in pwd)


def migrate_plain_passwords():
    """v12.2.0 密码哈希化迁移：存量明文密码原地升级为哈希（幂等，可安全重复执行）"""
    try:
        conn = sqlite3.connect(app.config['DATABASE'], timeout=5.0)
        rows = conn.execute('SELECT id, password FROM users').fetchall()
        changed = 0
        for uid, pwd in rows:
            if pwd and not _is_hashed(pwd):
                conn.execute('UPDATE users SET password=? WHERE id=?', (generate_password_hash(pwd), uid))
                changed += 1
        conn.commit()
        conn.close()
        if changed:
            print(f'[安全加固] 已升级 {changed} 个账号的明文密码为哈希存储')
    except Exception as e:
        print(f'[警告] 密码迁移失败（不影响启动）: {e}')

# 自定义tojson过滤器（兼容旧版Werkzeug的ensure_ascii参数）
import json
@app.template_filter('tojson')
def tojson_filter(value, indent=None, ensure_ascii=False):
    """自定义JSON序列化过滤器，支持ensure_ascii参数"""
    return json.dumps(value, indent=indent, ensure_ascii=ensure_ascii, default=str)


ROLE_LABELS_CN = {
    'platform_admin': '平台管理员', 'admin': '管理员', 'user': '普通用户',
    'manager': '部门负责人', 'product_owner': '产品负责人', 'qa': '测试',
    'planner': '计划', 'developer': '研发', 'guest': '访客',
}


@app.template_filter('role_cn')
def role_cn_filter(value):
    """v17.8.22：角色字段在页面上原本直接显示 user / platform_admin 这类英文码。"""
    raw = (value or '').strip() if value else ''
    if not raw:
        return ''
    return ROLE_LABELS_CN.get(raw, raw)


@app.template_filter('disp')
def disp_filter(value):
    """把登录名渲染成姓名（支持逗号分隔多人）；未知值原样返回。

    v17.8.22：确认人/审批人/创建人在页面上原本直接显示 zhou.plan 这类登录名，
    统一用这个过滤器按 users 表的 display_name 转换。
    """
    import re as _re
    from flask import g
    if value is None:
        return ''
    raw = str(value).strip()
    if not raw:
        return ''
    cache = getattr(g, '_disp_map', None)
    if cache is None:
        cache = {}
        try:
            for r in get_db().execute(
                    "SELECT username, display_name FROM users WHERE COALESCE(deleted,0)=0"):
                cache[r['username'] or ''] = (r['display_name'] or r['username'] or '')
        except Exception:
            cache = {}
        try:
            g._disp_map = cache
        except Exception:
            pass

    def one(name):
        name = name.strip()
        return cache.get(name) or name
    return '、'.join(one(x) for x in _re.split(r'[,，、;；]', raw) if x.strip())


@app.template_filter('from_json')
def from_json_filter(value):
    """JSON字符串转对象"""
    if not value:
        return []
    try:
        return json.loads(value)
    except Exception:
        return []

# 注册扩展模块路由蓝图
from ext_routes import ext_bp
app.register_blueprint(ext_bp)

# v17.9.40.0：文本框粘贴图片（上传 / 读取 / 按记录绑定 / [图N] 渲染）
import paste_images
from paste_images import render as _paste_render, tokens_for as _paste_tokens, tokens_of as _paste_tokens_of
app.register_blueprint(paste_images.bp)
app.add_template_filter(_paste_render, 'paste_render')
app.add_template_global(_paste_tokens, 'paste_tokens')
app.add_template_global(_paste_tokens_of, 'paste_tokens_of')

# v12.4.1 平台管理员 AI 智能助手（配置 + 数据分析，仅 platform_admin）
from ai_routes import ai_bp
app.register_blueprint(ai_bp)

# v10.4.0 插件包化：自动加载 plugins/ 下的独立插件包
from plugins import load_plugins
load_plugins(app)

# 插件化基底：建表 + 注册插件 + 路由守卫
# 注意：init_plugin_tables()（含增量迁移 v6 角色升级）必须在 init_db() 之后执行，
# 否则全新库时迁移早于 schema.sql 建表/种子，admin 角色不会升级为 platform_admin。
import plugin_system
from plugin_system import log_operation
plugin_system.register_plugin_guard(app)

# v16.0.0.0：移植 v15.1 审批引擎（统一审批设计器 / 状态事件 / 门禁 / 站内待办）
# 引擎与路由自包含（仅依赖 plugin_system 的取库函数），表由引擎首次调用时自建。
from workflow_routes import workflow_bp
app.register_blueprint(workflow_bp)

# v17.8.23.0：五个业务插件的只读数据开放接口（AI 分析/报表读取）
from open_api import bp as open_api_bp
app.register_blueprint(open_api_bp)

# ============================================================
# 用户认证
# ============================================================
# v17.9.48.0：记录最近一次有请求的时间，后台重活（备份/打包）只在没人使用时才做。
# 以前是启动后固定 18 秒就开跑，用户一进系统正好撞上完整备份（复制 5 个库 + 1129 个附件打包），
# 表现为登录 900ms、切页 700~1200ms、资料中心版本页 7 秒。
_LAST_ACTIVITY = {'t': 0.0}


def _mark_activity():
    _LAST_ACTIVITY['t'] = time.time()


def _idle_seconds():
    return time.time() - (_LAST_ACTIVITY['t'] or 0)


@app.before_request
def _limit_body_size():
    """v12.5.28 安全修复：请求体大小上限（Flask 的 MAX_CONTENT_LENGTH 仅对 form/multipart 生效，
    纯 JSON/原始字节接口不受限，故在此对任意请求显式检查）"""
    try:
        _mark_activity()
    except Exception:
        pass
    cl = request.content_length
    if cl is not None and cl > app.config.get('MAX_CONTENT_LENGTH', 0):
        return jsonify({'ok': False, 'msg': '请求体过大（超过 64MB 上限）'}), 413


# ============================================================
# v12.7.10.10 单账号单设备登录（挤下线）
#   一个账号在库里只保留一个有效令牌；新设备登录只覆盖令牌，
#   旧设备的令牌立即不匹配，下一次请求就被登出并提示"已在另一处登录"。
# ============================================================
# ============================================================
# v13.0.0.27 会话世代（恢复整库后强制全员重新登录）
# ============================================================
def _session_epoch_file():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', '.session_epoch')


def _session_epoch():
    """当前会话世代号。存在 data/.session_epoch 里而不是库里：
    整库恢复会把库覆盖回旧状态，放在库里的话世代号自己也被退回，等于没起作用。"""
    try:
        with open(_session_epoch_file(), 'r', encoding='utf-8') as f:
            return int((f.read() or '0').strip() or 0)
    except Exception:
        return 0


def _bump_session_epoch():
    """会话世代 +1：所有旧 cookie 的世代号对不上，下一次请求即被要求重新登录。"""
    try:
        p = _session_epoch_file()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        n = _session_epoch() + 1
        with open(p, 'w', encoding='utf-8') as f:
            f.write(str(n))
        return n
    except Exception:
        return _session_epoch()


DEVICE_COOKIE = 'sys_dev_id'
_SESSION_DEV_DDL = (
    'CREATE TABLE IF NOT EXISTS user_sessions_dev ('
    'user_id INTEGER NOT NULL, device_id TEXT NOT NULL, token TEXT NOT NULL, '
    'ip TEXT, user_agent TEXT, login_at TEXT, last_seen TEXT, '
    'PRIMARY KEY (user_id, device_id))')
_SESSION_DEV_READY = {'done': False}


def _ensure_session_dev_table(db=None):
    """v17.9.43.0：按设备存会话的表，旧库启动后第一次登录时自动补齐。"""
    if _SESSION_DEV_READY['done']:
        return
    try:
        conn = db or get_db()
        conn.execute(_SESSION_DEV_DDL)
        conn.commit()
        _SESSION_DEV_READY['done'] = True
    except Exception as e:
        print('=== user_sessions_dev init error ===', e)


def _dev_cookie():
    """浏览器设备号（32 位十六进制）。同一浏览器所有标签页共享，不同电脑/浏览器各自一份。"""
    try:
        v = (request.cookies.get(DEVICE_COOKIE) or '').strip().lower()
    except Exception:
        return ''
    if len(v) == 32 and all(c in '0123456789abcdef' for c in v):
        return v
    return ''


@app.after_request
def _issue_device_cookie(resp):
    """第一次访问就发设备号，老用户升级上来也不会被当成新设备互踢一次。"""
    try:
        if not _dev_cookie() and not request.path.startswith('/static') and resp.status_code < 400:
            resp.set_cookie(DEVICE_COOKIE, secrets.token_hex(16), max_age=63072000,
                            httponly=True, samesite='Lax')
    except Exception:
        pass
    return resp


def _bind_login_session(user_id):
    """登录成功时按设备绑定会话。

    v17.9.43.0：同一设备（同一浏览器的多个标签页）复用同一个令牌，互不影响；
    只有另一个设备登录时才把这个账号的其他设备记录清掉（= 旧设备被挤下线）。
    """
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    ip = (request.headers.get('X-Forwarded-For') or request.remote_addr or '')[:64]
    ua = (request.headers.get('User-Agent') or '')[:120]
    dev = _dev_cookie() or session.get('sess_dev') or secrets.token_hex(16)
    try:
        db = get_db()
        _ensure_session_dev_table(db)
        row = db.execute('SELECT token FROM user_sessions_dev WHERE user_id=? AND device_id=?',
                         (user_id, dev)).fetchone()
        if row:
            token = row['token']
            db.execute('UPDATE user_sessions_dev SET ip=?, user_agent=?, last_seen=? '
                       'WHERE user_id=? AND device_id=?', (ip, ua, now, user_id, dev))
        else:
            token = secrets.token_hex(16)
            db.execute('INSERT INTO user_sessions_dev (user_id, device_id, token, ip, user_agent, '
                       'login_at, last_seen) VALUES (?,?,?,?,?,?,?)',
                       (user_id, dev, token, ip, ua, now, now))
        # 异设备登录：把该账号在其他设备上的会话记录清掉，那边下一次请求即失效
        db.execute('DELETE FROM user_sessions_dev WHERE user_id=? AND device_id<>?', (user_id, dev))
        db.commit()
    except Exception as e:
        # 会话表异常不能让登录不可用：退化为不校验（记日志）
        print('=== _bind_login_session error ===', e)
        token = session.get('sess_token') or secrets.token_hex(16)
    session['sess_token'] = token
    session['sess_epoch'] = _session_epoch()
    session['sess_dev'] = dev
    return token


def _clear_login_session(user_id):
    try:
        db = get_db()
        _ensure_session_dev_table(db)
        dev = session.get('sess_dev') or _dev_cookie()
        if dev:
            db.execute('DELETE FROM user_sessions_dev WHERE user_id=? AND device_id=?', (user_id, dev))
        else:
            db.execute('DELETE FROM user_sessions_dev WHERE user_id=?', (user_id,))
        try:
            db.execute('DELETE FROM user_sessions WHERE user_id=?', (user_id,))
        except Exception:
            pass
        db.commit()
    except Exception:
        pass


def _session_is_current():
    """当前会话令牌是否仍是该账号在这台设备上的有效令牌（False = 已被其他设备挤掉）。"""
    uid = session.get('user_id')
    if not uid:
        return False
    # v13.0.0.27：整库恢复会把会话表和身份数据一起换掉，世代号一变，全部旧会话作废
    if session.get('sess_epoch', 0) != _session_epoch():
        return False
    token = session.get('sess_token')
    dev = session.get('sess_dev') or _dev_cookie()
    if not token or not dev:
        # 升级前建立的老会话：认领为当前令牌/设备，升级后不打断在线用户
        _bind_login_session(uid)
        return True
    try:
        db = get_db()
        _ensure_session_dev_table(db)
        row = db.execute('SELECT token FROM user_sessions_dev WHERE user_id=? AND device_id=?',
                         (uid, dev)).fetchone()
    except Exception:
        return True
    if not row:
        # 该设备已被别的设备挤下线；如果是刚清过会话表/表缺失，认领一次即可恢复
        return False
    return row['token'] == token


# ============================================================
# v12.7.10.10 导航排序（平台管理员拖拽后保存，所有用户生效）
# ============================================================
NAV_ADMIN_ITEMS = [
    {'id': 'admin_users',    'name': '用户管理',     'icon': '👥', 'endpoint': 'admin_users',    'nav_path': '/admin/users'},
    {'id': 'admin_email',    'name': '邮件服务',     'icon': '✉️', 'endpoint': 'admin_email',    'nav_path': '/admin/email'},
    {'id': 'admin_plugins',  'name': '插件管理',     'icon': '🧩', 'endpoint': 'admin_plugins',  'nav_path': '/admin/plugins'},
    {'id': 'admin_backup',   'name': '数据备份',     'icon': '💾', 'endpoint': 'admin_backup',   'nav_path': '/admin/backup'},
    {'id': 'admin_ai',       'name': 'AI 智能分析',  'icon': '🤖', 'endpoint': 'ai_admin.index', 'nav_path': '/admin/ai'},
]

# v17.8.5.0：左侧导航默认顺序显式固定，不再依赖插件目录扫描/压缩包解压顺序。
# 未保存过 nav_order 或管理员重置导航时，都按这一份顺序渲染；未知新插件排在已知项之后。
# 导航默认布局的版本标记。旧版本保存过 nav_order 但没有这个标记的，视为旧布局，
# 升级到 v17.8.5.0 后一次性回落到新的默认顺序；用户在本版重新拖拽保存后才会继续优先。
NAV_ORDER_REV = '2026-12-07-nav-v2'
NAV_DEFAULT_ORDER = [
    'workbench',
    'wbs',
    'demand_order',
    'dept_testing',
    'univer_sheet',
    'version_plan',
    'admin_users',
    'admin_email',
    'admin_plugins',
    'admin_backup',
    'admin_ai',
    'workflow',
]
_NAV_KEY_RE = re.compile(r'^[a-z0-9_-]{1,40}$')


def _nav_order():
    try:
        db = get_db()
        rows = db.execute("SELECT k, v FROM ui_prefs WHERE k IN ('nav_order','nav_order_rev')").fetchall()
        prefs = {r['k']: r['v'] for r in rows}
        # 旧版本保存的顺序没有 rev 标记，升级后忽略一次，避免盖住新默认布局。
        # v17.8.5.0：rev 再升一版，清理 17.8.4.1 中可能保存过的旧布局。
        if prefs.get('nav_order') and prefs.get('nav_order_rev') == NAV_ORDER_REV:
            data = json.loads(prefs['nav_order'])
            return [k for k in data if isinstance(k, str) and _NAV_KEY_RE.match(k)]
    except Exception:
        pass
    return []


def _apply_nav_order(items, order):
    """按保存的顺序重排；未记录的项排在后面，保持原有相对顺序。"""
    if not order:
        return items
    idx = {k: i for i, k in enumerate(order)}
    return sorted(items, key=lambda it: idx.get(it.get('id'), len(order) + 1))


@app.route('/plugin-shell/<pid>')
def plugin_shell(pid):
    """v12.7.10.10 外来插件外壳页：顶部固定"返回平台"，内容区 iframe 嵌入插件首页。

    外来插件（上传安装 / 目录发现）通常不继承平台 base.html，直接进页面后没有导航，
    用户无法回到平台；统一走这里就能保证任何外来插件都有明确的返回入口。
    """
    man = plugin_system.plugin_manifest(pid)
    if not man:
        flash('插件不存在或不是外部插件', 'error')
        return redirect(url_for('index'))
    home = plugin_system.plugin_home_url(pid)
    # v13.0.0.7：目录型插件自带平台导航，不再套外壳页，避免"外壳 + 平台导航"双层结构；
    # 旧链接（/plugin-shell/<dir插件>）直接转跳到插件首页，行为等价且更轻。
    if home.startswith('/plugin-shell'):
        home = man.get('url_prefix') or ('/' + pid)
    if not plugin_system.plugin_is_external(pid):
        return redirect(home)
    return render_template('plugin_shell.html', pid=pid,
                           plugin_name=man.get('name', pid), plugin_icon=man.get('icon', '🧩'),
                           home_url=home)


@app.route('/admin/nav/order', methods=['POST'])
def admin_nav_order():
    """保存导航项顺序（仅平台管理员）。"""
    if session.get('user_role') != 'platform_admin':
        return jsonify({'ok': False, 'msg': '仅平台管理员可调整导航顺序'}), 403
    keys = (request.get_json(silent=True) or {}).get('keys') or []
    keys = [k for k in keys if isinstance(k, str) and _NAV_KEY_RE.match(k)][:60]
    try:
        db = get_db()
        _ensure_ui_prefs(db)
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        db.execute("INSERT INTO ui_prefs (k, v, updated_at) VALUES ('nav_order', ?, ?) "
                   "ON CONFLICT(k) DO UPDATE SET v=excluded.v, updated_at=excluded.updated_at",
                   (json.dumps(keys), now))
        db.execute("INSERT INTO ui_prefs (k, v, updated_at) VALUES ('nav_order_rev', ?, ?) "
                   "ON CONFLICT(k) DO UPDATE SET v=excluded.v, updated_at=excluded.updated_at",
                   (NAV_ORDER_REV, now))
        db.commit()
        return jsonify({'ok': True, 'keys': keys})
    except Exception as e:
        return jsonify({'ok': False, 'msg': '保存失败：%s' % e})


@app.route('/admin/nav/order/reset', methods=['POST'])
def admin_nav_order_reset():
    if session.get('user_role') != 'platform_admin':
        return jsonify({'ok': False, 'msg': '无权限'}), 403
    try:
        db = get_db()
        _ensure_ui_prefs(db)
        db.execute("DELETE FROM ui_prefs WHERE k IN ('nav_order', 'nav_order_rev')")
        db.commit()
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'msg': '重置失败：%s' % e})


# v12.7.10.22：补一个轻量健康检查端点（部署监控/脚本探活都在找它，此前缺失返回 404）
@app.route('/healthz')
def healthz():
    from flask import jsonify as _jsonify
    try:
        from config import APP_VERSION
    except Exception:
        APP_VERSION = '13.0.0.11'
    ok = True
    try:
        get_db().execute('SELECT 1').fetchone()
    except Exception:
        ok = False
    return _jsonify({'ok': ok, 'db': ok, 'version': APP_VERSION}), (200 if ok else 503)


# v12.7.10.23：405 兜底 —— 停用插件的"只接受提交"路由用浏览器直接打开时，
# Flask 在方法匹配阶段就返回 405（before_request 还没跑），用户会看到英文错误页。
# 这里识别插件归属：插件已停用 → 中文提示并回工作台；其余情况给中文说明页。
@app.errorhandler(405)
def _handle_405(e):
    pid = None
    try:
        pid = plugin_system._plugin_id_for_path(request.path) \
            or plugin_system._manifest_prefix_plugin(request.path)
    except Exception:
        pid = None
    pname = pid or ''
    if pid:
        try:
            row = get_db().execute('SELECT name, enabled FROM plugin_registry WHERE id=?', (pid,)).fetchone()
            if row is not None:
                pname = row['name'] or pid
                if not row['enabled']:
                    flash('插件「%s」当前已停用，该操作不可用。可在「插件管理」里启用后再试。' % pname, 'warning')
                    return redirect(url_for('index'))
        except Exception:
            pass
    from flask import jsonify as _j
    if request.path.startswith('/api/') or request.path.endswith('/__openapi/rows'):
        return _j({'ok': False, 'msg': '该地址不支持当前请求方式'}), 405
    return ('<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
            '<title>操作方式不支持</title>'
            '<div style="font:15px/1.8 system-ui;padding:40px;max-width:640px;margin:0 auto">'
            '<h2 style="margin:0 0 12px">这个地址不支持直接打开</h2>'
            '<p style="color:#555">当前请求方式（GET）在该地址上不可用，通常说明它需要从页面里点按钮提交。</p>'
            '<p style="color:#555">建议回到对应页面操作；如果刚才点的是插件入口，可能该插件已停用。</p>'
            '<p><a href="/">← 返回工作台</a></p></div></html>'), 405


@app.errorhandler(404)
def _handle_404(e):
    """v12.7.10.24：地址不存在时给中文说明页，避免非技术用户看到英文 404（插件被卸载/改名后最常见）"""
    from flask import jsonify as _j
    if request.path.startswith('/api/') or request.path.endswith('/__openapi/rows'):
        return _j({'ok': False, 'msg': '接口不存在'}), 404
    return ('<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
            '<title>页面不存在</title>'
            '<div style="font:15px/1.8 system-ui;padding:40px;max-width:640px;margin:0 auto">'
            '<h2 style="margin:0 0 12px">这个页面不存在</h2>'
            '<p style="color:#555">地址可能已经变更；如果它原来属于某个插件，也可能是该插件已被停用或卸载。</p>'
            '<p style="color:#555">可以从下面回到工作台，再从导航里重新选择功能。</p>'
            '<p><a href="/">← 返回工作台</a></p></div></html>'), 404


@app.errorhandler(403)
def _handle_403(e):
    """越权访问给中文说明页；按当前模块说清“为什么不能看、下一步找谁”。"""
    if request.path.startswith('/api/') or request.path.endswith('/__openapi/rows'):
        return jsonify({'ok': False, 'msg': '没有权限访问该接口'}), 403
    path = request.path or ''
    if '/wbs' in path:
        title = '这个 WBS 项目或任务你暂时不能操作'
        reason = ('WBS 按“项目成员 + 任务负责人/协作人”控制：项目详情只对成员开放，'
                  '修改任务还需项目负责人或任务负责人权限。')
        action = '需要跟进的话，请让项目负责人把你加为项目成员，或把你设为该任务的协作人。'
        links = '<a href="/wbs">← 返回 WBS 项目列表</a> · <a href="/">工作台</a>'
    elif '/version_plan' in path:
        title = '这个版本你暂时不能操作'
        reason = '版本详情对参与人开放；冻结、发布评审、纳入/移出需求等写操作按产品负责人收口。'
        action = '看进度可以回版本列表；要改版本，请联系该产品负责人，或让管理员调整产品负责人。'
        links = '<a href="/version_plan/versions">← 返回版本列表</a> · <a href="/">工作台</a>'
    elif '/dept_testing' in path or '/quality_testing' in path:
        title = '这个测试任务你暂时不能查看'
        reason = '测试任务按任务负责人、协作人和产品负责人控制；缺陷与用例还受所属任务范围限制。'
        action = '请让该测试任务的负责人把你加为协作人，或从测试任务列表进入你有权限的任务。'
        links = '<a href="/dept_testing/tasks">← 返回测试任务列表</a> · <a href="/">工作台</a>'
    else:
        title = '这条内容你暂时没有查看权限'
        reason = ('需求工单按“关系人 + 产品负责人”控制可见范围：只有提出人、登记人、需求确认人、'
                  '方案负责人/参与人、测试方案确认人、开发负责人及对应产品负责人能打开详情。')
        action = '如果确实需要跟进这条需求，请让需求确认人把你加为参与人，或让产品负责人给你开权限。'
        links = '<a href="/">← 返回工作台</a> · <a href="/demand_orders">需求列表（只看摘要）</a>'
    return ('<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
            '<title>没有操作权限</title>'
            '<div style="font:15px/1.8 system-ui;padding:40px;max-width:680px;margin:0 auto">'
            '<h2 style="margin:0 0 12px">%s</h2>'
            '<p style="color:#555">%s</p><p style="color:#555">%s</p>'
            '<p>%s</p></div></html>') % (title, reason, action, links), 403


def _request_wants_json():
    """AJAX/JSON 请求在登录失效时必须返回 401 JSON，而不是 302 到登录页。

    背景：会话被同账号的另一台设备挤掉、或管理员恢复数据后世代号变化时，
    原先统一 redirect('/login')。浏览器 fetch 会自动跟随 302，拿到登录页 HTML，
    前端 response.json() 解析失败，用户看到的就是“按钮点了没反应”。
    """
    path = (request.path or '')
    if path.startswith(('/api/', '/workflow/api/')):
        return True
    if (request.headers.get('X-Requested-With') or '').lower() == 'xmlhttprequest':
        return True
    if request.is_json:
        return True
    accept = (request.headers.get('Accept') or '').lower()
    return 'application/json' in accept and 'text/html' not in accept


def _login_required_response(message='登录已失效，请重新登录'):
    if _request_wants_json():
        return jsonify(ok=False, success=False, need_login=True,
                       code='NEED_LOGIN', error=message, msg=message), 401
    return None


@app.before_request
def require_login():
    """所有页面需要登录，除了登录页和静态资源（含插件静态资源）"""
    g._req_t0 = time.perf_counter()
    ep = request.endpoint or ''
    # v16.0.0.0：审批引擎的服务端接口用插件令牌鉴权，不依赖浏览器会话
    if ep == 'workflow.plugin_events' or request.path.startswith('/workflow/api/gate/'):
        return None
    # v17.8.23.0：开放接口走 API Key 或会话自校验，不能把机器调用重定向到登录页
    if request.path.startswith('/api/open/v1/'):
        return None
    if ep in ('login', 'register', 'static', 'healthz') or ep.endswith('.static'):
        return None
    if 'user_id' not in session:
        _j = _login_required_response()
        if _j is not None:
            return _j
        return redirect(url_for('login', next=request.path))
    # v12.7.10.10 单账号单设备：令牌不一致 = 该账号已在别处登录，本会话作废
    if not _session_is_current():
        _epoch_out = session.get('sess_epoch', 0) != _session_epoch()
        session.clear()
        if _epoch_out:
            _j = _login_required_response('系统数据已被管理员恢复，登录状态已失效，请重新登录')
            if _j is not None:
                return _j
            flash('系统数据已被管理员恢复，所有登录状态已统一失效，请重新登录。', 'warning')
            return redirect(url_for('login'))
        _j = _login_required_response('该账号已在其他设备登录，当前会话已失效，请重新登录')
        if _j is not None:
            return _j
        return redirect(url_for('login', kicked=1))
    # v12.7.10.18 安全修复：账号被停用/删除后，已登录的会话必须立即失效（原来只校验令牌）
    try:
        _u = get_db().execute("SELECT is_active, COALESCE(deleted,0) AS d FROM users WHERE id=?",
                              (session.get('user_id'),)).fetchone()
    except Exception:
        _u = 'skip'
    if _u != 'skip':
        if _u is None:
            session.clear()
            _j = _login_required_response('登录信息已失效（账号不存在），请重新登录')
            if _j is not None:
                return _j
            flash('登录信息已失效（账号不存在），请重新登录', 'error')
            return redirect(url_for('login'))
        if not _u['is_active'] or _u['d']:
            session.clear()
            _j = _login_required_response('该账号已被停用，请联系平台管理员')
            if _j is not None:
                return _j
            flash('该账号已被停用，请联系平台管理员', 'error')
            return redirect(url_for('login', disabled=1))
    # 权限校验：检查当前角色是否有权限访问该模块
    endpoint = request.endpoint or ''
    # 工作台和登录相关页面所有角色都可以访问
    if endpoint in ('index', 'logout'):
        return None
    # 【权限放开】v8.5.0 起取消全部模块权限与只读限制，所有登录用户均可访问与编辑
    # 保留登录校验；gantt/模块权限/只读拦截全部放行
    return None

@app.after_request
def _force_static_mime(resp):
    """v12.6.6：Windows 内嵌 Python 的 mimetypes 注册表可能把 .js 识别成 text/plain，
    导致 ESM 模块被浏览器严格 MIME 检查拒绝。这里对 .js/.mjs/.css 响应强制设置正确 Content-Type。"""
    p = request.path or ''
    if p.endswith('.js') or p.endswith('.mjs'):
        resp.headers['Content-Type'] = 'text/javascript; charset=utf-8'
    elif p.endswith('.css'):
        resp.headers['Content-Type'] = 'text/css; charset=utf-8'
    elif p.endswith('.json'):
        resp.headers['Content-Type'] = 'application/json; charset=utf-8'
    # v12667：表格静态资源全部带 ?v= 版本号引用，可安全长缓存一年。
    # v12.7.2：所有静态资源（CSS/JS/JSON/图片）统一长缓存一年，二次打开秒开。
    is_static = (p.startswith('/univer/static/') or
                 p.startswith('/static/') or
                 p.endswith('.js') or p.endswith('.css') or
                 p.endswith('.json') or p.endswith('.png') or
                 p.endswith('.jpg') or p.endswith('.svg') or
                 p.endswith('.woff2') or p.endswith('.woff'))
    if is_static:
        resp.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
    elif (resp.mimetype or '').startswith('text/html'):
        # v17.9.54.2：业务页面一律不缓存。台账/列表这类「提交后回同一 URL」的页面
        # 一旦被浏览器或局部换页脚本拿旧快照，就会出现“库变了、屏没变，非得 F5”。
        resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate'
    # v17.11.6.0：慢请求日志上移，覆盖业务 HTML 页面。原来这段只在“非 HTML、非静态”分支里，
    # 480ms 的转测单页在日志中完全隐形，现场只能凭感觉说“有点慢”。
    if not is_static:
        t0 = getattr(g, '_req_t0', None)
        if t0 is not None:
            cost = (time.perf_counter() - t0) * 1000
            if cost >= 300:
                try:
                    user = session.get('username') or '-'
                    try:
                        _conns = len(getattr(g, '_all_db_conns', None) or [])
                    except Exception:
                        _conns = 0
                    print('[慢请求] %.0fms %s %s user=%s status=%s bytes=%s 开库=%d' %
                          (cost, request.method, request.full_path.rstrip('?'),
                           user, resp.status_code, resp.calculate_content_length() or '-', _conns), flush=True)
                except Exception:
                    pass
    return resp


def _role_nav_rank():
    """按部门给出“我的工作”默认聚焦顺序；不改权限，只改导航顺序。
    参考类插件统一沉底，避免每个角色首屏都看到“参考”入口。
    """
    dept = (session.get('department') or '').strip()
    orders = {
        '产品部': ['demand_order', 'version_plan', 'wbs', 'dept_testing', 'univer_sheet'],
        '质量部': ['dept_testing', 'demand_order', 'wbs', 'version_plan', 'univer_sheet'],
        '研发一部': ['wbs', 'demand_order', 'dept_testing', 'version_plan', 'univer_sheet'],
        '计划部': ['wbs', 'version_plan', 'demand_order', 'dept_testing', 'univer_sheet'],
    }
    base = orders.get(dept, ['wbs', 'demand_order', 'dept_testing', 'version_plan', 'univer_sheet'])
    rank = {pid: i for i, pid in enumerate(base)}
    return rank


@app.context_processor
def inject_user():
    """所有模板可访问当前用户 + 插件导航上下文"""
    ctx = {'current_user': session.get('user_name'), 'current_role': session.get('user_role'),
           'app_version': APP_VERSION}
    try:
        nav = plugin_system.inject_nav_context()
        # v12.7.10.10：导航按平台管理员保存的顺序渲染（所有用户生效）
        # v17.8.4.0：没有保存顺序时使用显式默认顺序，避免不同机器/解压顺序导致导航乱序
        saved_order = _nav_order()
        order = saved_order or list(NAV_DEFAULT_ORDER)
        for key in ('nav_core', 'nav_biz', 'nav_ext'):
            if nav.get(key):
                nav[key] = _apply_nav_order(nav[key], order)
        # v17.8.28.3：按部门聚焦“我的工作”。只在管理员从未保存过全局顺序时生效；
        # 一旦管理员拖拽保存，所有角色都跟随全局顺序，不能被部门默认顺序覆盖。
        if nav.get('nav_biz') and session.get('user_role') != 'platform_admin' and not saved_order:
            rank = _role_nav_rank()
            nav['nav_biz'] = [p for _, p in sorted(
                enumerate(nav['nav_biz']),
                key=lambda it: (rank.get((it[1] or {}).get('id'), 50), it[0]))]
        ctx.update(nav)
        ctx['nav_admin'] = [] if session.get('user_role') == 'guest' else _apply_nav_order(list(NAV_ADMIN_ITEMS), order)
        ctx['nav_order'] = order
    except Exception as e:
        import traceback
        print('=== inject_nav_context error ===')
        traceback.print_exc()
        ctx.update({'nav_core': [], 'nav_biz': [], 'nav_ext': [], 'nav_all_plugins': [], 'user_subscribed': set(),
                    'nav_admin': list(NAV_ADMIN_ITEMS), 'nav_order': []})
    return ctx

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        next_url = request.form.get('next', '/')
        # v12.5.28 安全修复：防开放重定向——next 仅允许站内相对路径
        # （外部 URL / 协议相对 // 或反斜杠 \ 一律回落到首页）
        if not next_url or not next_url.startswith('/') or next_url.startswith(('//', '/\\', '\\')):
            next_url = '/'
        # v12.2.0 登录限流：锁定期间拒绝
        lock_left = _check_login_locked(username)
        if lock_left:
            return render_template('login.html', error=f'账号已锁定（多次登录失败），请 {lock_left} 秒后再试', next=next_url)
        db = get_db()
        user = db.execute('SELECT * FROM users WHERE username=? AND is_active=1 AND COALESCE(deleted,0)=0',
                         (username,)).fetchone()
        # v12.2.0 密码哈希校验（兼容存量明文迁移后的哈希）
        if user and (check_password_hash(user['password'], password) if _is_hashed(user['password']) else user['password'] == password):
            session.permanent = True  # 12 小时后过期
            session['user_id'] = user['id']
            session['user_name'] = user['display_name'] or user['username']
            session['user_role'] = user['role']
            session['username'] = user['username']
            session['department'] = (user['department'] if 'department' in user.keys() else '') or ''
            # v12.7.10.10：绑定本次登录令牌，同账号在其他设备的旧会话随即失效
            _bind_login_session(user['id'])
            _record_login_success(username)
            log_operation('系统', '登录', f'{user["username"]} 登录系统', user['username'])
            # v17.8.29.3 访客权限：访客登录后直接进共享信息列表，不经过内部工作台
            if (user['role'] or '') == 'guest':
                return redirect(next_url if next_url.startswith('/univer') else '/univer/')
            return redirect(next_url if next_url else '/')
        else:
            _record_login_fail(username)
            error = '用户名或密码错误'
            return render_template('login.html', error=error, next=next_url)
    kicked_msg = '该账号已在其他设备登录，当前设备已下线。如非本人操作，请立即修改密码。' \
        if request.args.get('kicked') else None
    return render_template('login.html', next=request.args.get('next', '/'), error=kicked_msg)

@app.route('/register', methods=['GET', 'POST'])
def register():
    """公开注册：只提交申请，不直接建账号；系统管理员审批通过后才写入 users。"""
    if session.get('user_id'):
        flash('当前已登录，无需重复注册', 'info')
        return redirect(url_for('index'))
    form = {'username': '', 'display_name': '', 'email': ''}
    error = None
    if request.method == 'POST':
        username = (request.form.get('username') or '').strip()
        display_name = (request.form.get('display_name') or '').strip()
        password = request.form.get('password') or ''
        email = (request.form.get('email') or '').strip()
        form = {'username': username, 'display_name': display_name, 'email': email}
        if (request.form.get('company') or '').strip():
            error = '提交失败，请重试'
        elif not re.match(r'^[A-Za-z0-9._-]{3,32}$', username):
            error = '登录账号需为 3–32 位字母、数字、点、下划线或短横线'
        elif not display_name or len(display_name) > 30:
            error = '姓名必填，且不超过 30 个字'
        elif len(password) < 6 or len(password) > 64:
            error = '密码需为 6–64 位'
        elif email and not email_service.EMAIL_RE.match(email):
            error = '内网邮箱格式不正确，可留空，后续在用户管理里补'
        if not error:
            db = get_db()
            exists = db.execute('SELECT id FROM users WHERE username=? COLLATE NOCASE',
                                (username,)).fetchone()
            pending = db.execute("SELECT id FROM user_registrations "
                                 "WHERE username=? COLLATE NOCASE AND status='待审批'",
                                 (username,)).fetchone()
            if exists:
                error = '该登录账号已被使用，请换一个；忘记密码请联系系统管理员重置'
            elif pending:
                error = '该账号已有注册申请在等待审批，请勿重复提交'
            else:
                now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                try:
                    db.execute('INSERT INTO user_registrations '
                               '(username, display_name, password_hash, status, created_at, email) '
                               'VALUES (?,?,?,?,?,?)',
                               (username, display_name, generate_password_hash(password),
                                '待审批', now, email))
                    db.commit()
                    log_operation('用户注册', '提交申请',
                                  f'注册申请 {username}（{display_name}）等待系统管理员审批', username)
                    flash('注册申请已提交，等待系统管理员审批。审批通过后即可用该账号登录。', 'success')
                    return redirect(url_for('login'))
                except sqlite3.IntegrityError:
                    db.rollback()
                    error = '该账号已有注册申请在等待审批，请勿重复提交'
    return render_template('register.html', error=error, form=form)


@app.route('/logout')
def logout():
    username = session.get('username', 'unknown')
    log_operation('系统', '登出', f'{username} 退出系统', username)
    _clear_login_session(session.get('user_id'))
    session.clear()
    return redirect(url_for('login'))

# ============================================================
# v12.1.0 三级权限：平台管理员 / 管理员 / 普通用户
# ============================================================
ROLE_PERMISSIONS = {
    'platform_admin': {'name': '平台管理员', 'desc': '系统管理（用户管理/插件管理/日志）+ 全部业务'},
    'admin':          {'name': '管理员',     'desc': '业务管理（插件内管理操作/审批）'},
    'user':           {'name': '普通用户',   'desc': '业务查看与提交（按插件规范）'},
    'guest':          {'name': '访客',       'desc': '仅共享信息列表（按表格授权只读/可编辑）'},
}


# v17.11.2.0：角色判定收敛到 app/perms.py（原来这里定义了两遍 is_admin，
# 后一个只用 get_current_role()=='admin'，把平台管理员判成非管理员，页面权限对不上）。
def is_platform_admin():
    return perms.is_platform_admin()


def is_admin():
    return perms.is_admin()


def _require_admin():
    """系统管理校验：仅平台管理员可访问"""
    return is_platform_admin()

@app.route('/admin/email', methods=['GET', 'POST'])
def admin_email():
    """系统管理 → 邮件服务：只做工作台新待办的一次性入口提醒。"""
    if not _require_admin():
        flash('无权限访问邮件服务配置', 'error')
        return redirect(url_for('index'))
    if request.method == 'POST':
        email_service.save_settings({
            'enabled': 1 if request.form.get('enabled') == '1' else 0,
            'smtp_host': request.form.get('smtp_host', ''),
            'smtp_port': request.form.get('smtp_port', 25),
            'security': request.form.get('security', 'none'),
            'smtp_user': request.form.get('smtp_user', ''),
            'smtp_password': request.form.get('smtp_password', ''),
            'sender_name': request.form.get('sender_name', ''),
            'sender_email': request.form.get('sender_email', ''),
            'reply_to': request.form.get('reply_to', ''),
            'base_url': request.form.get('base_url', ''),
            'max_per_minute': request.form.get('max_per_minute', 5),
            'max_per_day': request.form.get('max_per_day', 100),
            'max_per_user_per_day': request.form.get('max_per_user_per_day', 1),
            'merge_minutes': request.form.get('merge_minutes', 10),
            'test_mode': 1 if request.form.get('test_mode') == '1' else 0,
            'test_recipient': request.form.get('test_recipient', ''),
        })
        log_operation('系统管理', '邮件配置', '保存邮件提醒配置', session.get('username'))
        flash('邮件配置已保存。建议先发一封测试邮件，确认内网 SMTP 链路。', 'success')
        return redirect(url_for('admin_email'))
    settings = email_service.get_settings()
    stats = email_service.queue_stats()
    return render_template('admin_email.html', settings=settings, stats=stats,
                           app_version=APP_VERSION)


@app.route('/admin/email/test', methods=['POST'])
def admin_email_test():
    if not _require_admin():
        flash('无权限', 'error')
        return redirect(url_for('index'))
    to_email = (request.form.get('test_recipient') or '').strip()
    ok, err = email_service.send_test(to_email)
    if ok:
        flash('测试邮件已发送，请到收件箱确认。', 'success')
        log_operation('系统管理', '邮件测试', '发送测试邮件成功', session.get('username'))
    else:
        flash('测试邮件发送失败：%s' % (err or '未知错误'), 'error')
    return redirect(url_for('admin_email'))


@app.route('/admin/email/scan', methods=['POST'])
def admin_email_scan():
    if not _require_admin():
        flash('无权限', 'error')
        return redirect(url_for('index'))
    db = get_db()
    scan = email_service.scan_and_enqueue(db=db, force=True)
    send = email_service.process_queue(db=db)
    parts = ['扫描 %d 个有邮箱账号' % scan.get('users', 0),
             '新入队 %d 项待办' % scan.get('enqueued', 0),
             '发送 %d 封' % send.get('sent', 0)]
    if scan.get('skipped'):
        parts.append(scan['skipped'])
    flash('；'.join(parts), 'success' if not scan.get('skipped') else 'error')
    return redirect(url_for('admin_email'))


@app.route('/admin/email/retry', methods=['POST'])
def admin_email_retry():
    if not _require_admin():
        flash('无权限', 'error')
        return redirect(url_for('index'))
    db = get_db()
    db.execute("UPDATE email_outbox SET status='pending', attempts=0, due_at=?, next_at=? "
               "WHERE status='failed' AND is_test=0", (datetime.now().strftime('%Y-%m-%d %H:%M:%S'),) * 2)
    db.execute("UPDATE email_sent_todos SET status='queued' WHERE outbox_id IN "
               "(SELECT id FROM email_outbox WHERE status='pending' AND is_test=0)")
    db.commit()
    flash('失败的队列已重新排队，下一轮发送会重试。', 'success')
    return redirect(url_for('admin_email'))


@app.route('/admin/users')
def admin_users():
    """用户管理：用户列表（仅平台管理员）"""
    if not _require_admin():
        flash('无权限访问用户管理', 'error')
        return redirect(url_for('index'))
    db = get_db()
    users = db.execute('SELECT * FROM users WHERE COALESCE(deleted,0)=0 ORDER BY id').fetchall()
    pending_regs = db.execute(
        "SELECT * FROM user_registrations WHERE status='待审批' ORDER BY id").fetchall()
    recent_regs = db.execute(
        "SELECT * FROM user_registrations WHERE status<>'待审批' "
        "ORDER BY reviewed_at DESC, id DESC LIMIT 10").fetchall()
    return render_template('user_manage.html', users=users, current_username=session.get('username'),
                           pending_regs=pending_regs, recent_regs=recent_regs)

@app.route('/admin/users/export')
def admin_users_export():
    """v12.7.10.10 批量导出人员信息（CSV，Excel 双击可开，UTF-8 BOM 防中文乱码）。"""
    if not _require_admin():
        flash('无权限导出人员信息', 'error')
        return redirect(url_for('index'))
    db = get_db()
    rows = db.execute(
        "SELECT username, display_name, role, is_active, department, created_at, "
        "COALESCE(email,'') AS email FROM users WHERE COALESCE(deleted,0)=0 ORDER BY id").fetchall()
    role_cn = {'platform_admin': '平台管理员', 'admin': '管理员', 'user': '普通用户', 'guest': '访客'}
    import csv
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(['登录账号', '显示名称', '角色', '状态', '部门', '创建时间', '内网邮箱'])
    for r in rows:
        w.writerow([
            r['username'], r['display_name'] or '', role_cn.get(r['role'], r['role'] or ''),
            '启用' if r['is_active'] else '停用', r['department'] or '', r['created_at'] or '',
            r['email'] or '',
        ])
    data = ('\ufeff' + buf.getvalue()).encode('utf-8')
    fname = '人员信息_%s.csv' % datetime.now().strftime('%Y%m%d_%H%M')
    log_operation('系统', '导出', '导出人员信息 %d 条' % len(rows), session.get('username', ''))
    return send_file(io.BytesIO(data), mimetype='text/csv; charset=utf-8',
                     as_attachment=True, download_name=fname)


def _review_registration(rid, result, reason=''):
    """系统管理员审批注册申请；通过时把申请里的密码哈希直接迁到 users。"""
    if not _require_admin():
        flash('无权限审批注册申请', 'error')
        return redirect(url_for('index'))
    db = get_db()
    reg = db.execute('SELECT * FROM user_registrations WHERE id=?', (rid,)).fetchone()
    if not reg:
        flash('注册申请不存在或已被处理', 'error')
        return redirect(url_for('admin_users'))
    if reg['status'] != '待审批':
        flash('该注册申请已处理，不能重复审批', 'error')
        return redirect(url_for('admin_users'))
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    if result == 'approve':
        exists = db.execute('SELECT id FROM users WHERE username=? COLLATE NOCASE',
                            (reg['username'],)).fetchone()
        if exists:
            db.execute("UPDATE user_registrations SET status='已驳回', reject_reason=?, "
                       "password_hash='', reviewed_by=?, reviewed_at=? WHERE id=?",
                       ('登录账号已被占用，未创建账号；如需恢复历史账号请用「创建新用户」', session.get('username'), now, rid))
            db.commit()
            flash('账号 %s 已被占用，已自动驳回该申请' % reg['username'], 'error')
            return redirect(url_for('admin_users'))
        try:
            db.execute('INSERT INTO users (username, password, display_name, role, is_active, '
                       'created_at, department, email) VALUES (?,?,?,?,1,?,?,?)',
                       (reg['username'], reg['password_hash'], reg['display_name'], 'user', now, '',
                        (reg['email'] if 'email' in reg.keys() else '') or ''))
        except sqlite3.IntegrityError:
            db.rollback()
            flash('创建账号失败：登录账号已存在', 'error')
            return redirect(url_for('admin_users'))
        db.execute("UPDATE user_registrations SET status='已通过', reject_reason='', password_hash='', "
                   "reviewed_by=?, reviewed_at=? WHERE id=?",
                   (session.get('username'), now, rid))
        db.commit()
        log_operation('用户管理', '注册审批', f'通过注册 {reg["username"]}（{reg["display_name"]}）并创建普通用户',
                      session.get('username'))
        flash(f'已通过 {reg["display_name"]}（{reg["username"]}）的注册申请，账号已进入用户管理', 'success')
        return redirect(url_for('admin_users'))
    reason = (reason or '').strip()[:100]
    db.execute("UPDATE user_registrations SET status='已驳回', reject_reason=?, password_hash='', "
               "reviewed_by=?, reviewed_at=? WHERE id=?",
               (reason, session.get('username'), now, rid))
    db.commit()
    log_operation('用户管理', '注册审批',
                  f'驳回注册 {reg["username"]}（{reg["display_name"]}）：{reason or "未填写原因"}',
                  session.get('username'))
    flash(f'已驳回 {reg["display_name"]}（{reg["username"]}）的注册申请', 'success')
    return redirect(url_for('admin_users'))


@app.route('/admin/users/registrations/<int:rid>/approve', methods=['POST'])
def admin_registration_approve(rid):
    return _review_registration(rid, 'approve')


@app.route('/admin/users/registrations/<int:rid>/reject', methods=['POST'])
def admin_registration_reject(rid):
    return _review_registration(rid, 'reject', request.form.get('reason') or '')


@app.route('/admin/users/create', methods=['POST'])
def admin_user_create():
    """创建用户（仅平台管理员）"""
    if not _require_admin():
        flash('无权限', 'error')
        return redirect(url_for('index'))
    username = request.form.get('username', '').strip()
    password = request.form.get('password', '').strip()
    display_name = request.form.get('display_name', '').strip() or username
    role = request.form.get('role', 'user')
    department = request.form.get('department', '').strip()
    email = (request.form.get('email') or '').strip()
    if not username or not password:
        flash('用户名和密码不能为空', 'error')
        return redirect(url_for('admin_users'))
    if len(password) < 4:
        flash('密码至少4位', 'error')
        return redirect(url_for('admin_users'))
    if role not in ('platform_admin', 'admin', 'user', 'guest'):
        role = 'user'
    if email and not email_service.EMAIL_RE.match(email):
        flash('邮箱格式不正确；可留空，后续再补', 'error')
        return redirect(url_for('admin_users'))
    db = get_db()
    exists = db.execute('SELECT id, deleted FROM users WHERE username=?', (username,)).fetchone()
    if exists and not exists['deleted']:
        flash(f'用户名 {username} 已存在', 'error')
        return redirect(url_for('admin_users'))
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    if exists:
        # v12.5.17：同名账号此前被删除（软删）→ 复用记录并恢复启用，历史归属自动接回
        db.execute('UPDATE users SET password=?, display_name=?, role=?, department=?, email=?, is_active=1, deleted=0 WHERE id=?',
                   (generate_password_hash(password), display_name, role, department, email, exists['id']))
        db.commit()
        log_operation('用户管理', '创建用户', f'复用已删除账号 {username}（{display_name}，角色：{role}）并恢复启用', session.get('username'))
        flash(f'账号 {username} 原已被删除，现已重新启用并更新为「{display_name}」', 'success')
        return redirect(url_for('admin_users'))
    db.execute('INSERT INTO users (username, password, display_name, role, is_active, created_at, department, email) '
               'VALUES (?,?,?,?,1,?,?,?)',
               (username, generate_password_hash(password), display_name, role,
                now, department, email))
    db.commit()
    log_operation('用户管理', '创建用户', f'创建账号 {username}（{display_name}，角色：{role}）', session.get('username'))
    flash(f'用户 {display_name} 创建成功', 'success')
    return redirect(url_for('admin_users'))

# ============================================================
# v12.2.1 用户 Excel 批量导入 + 模板下载（仅平台管理员）
# ============================================================
@app.route('/admin/users/template')
def admin_users_template():
    """下载用户导入 Excel 模板（带表头与示例）"""
    if not _require_admin():
        return redirect(url_for('index'))
    try:
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = '用户导入'
        ws.append(['登录名', '初始密码', '显示名称', '角色', '部门', '内网邮箱'])
        for c in ws[1]:
            c.font = Font(bold=True, color='FFFFFF')
            c.fill = PatternFill('solid', fgColor='2563EB')
            c.alignment = Alignment(horizontal='center')
        ws.append(['zhangsan', '123456', '张三', '普通用户', '计划管理部', 'zhangsan@chinasatnet.com.cn'])
        ws.append(['', '', '', '', '', ''])
        ws.append(['说明：登录名必填且唯一；初始密码至少4位；角色填写 普通用户/管理员/平台管理员/访客；显示名留空默认用登录名；部门选填；内网邮箱选填，填了才会收到待办提醒。导入从第2行开始逐行读取，遇到空登录名即停止。', '', '', '', '', ''])
        ws['A4'].font = Font(color='9CA3AF', size=9)
        for col, w in zip('ABCDEF', [18, 12, 14, 14, 16, 30]):
            ws.column_dimensions[col].width = w
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        return send_file(buf, as_attachment=True, download_name='用户导入模板.xlsx',
                         mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    except Exception as e:
        flash(f'模板生成失败：{e}', 'error')
        return redirect(url_for('admin_users'))


@app.route('/admin/users/import', methods=['POST'])
def admin_users_import():
    """Excel 批量导入用户（仅平台管理员）：逐行校验，返回成功/失败明细"""
    if not _require_admin():
        flash('无权限', 'error')
        return redirect(url_for('index'))
    f = request.files.get('excel_file')
    if not f or not f.filename:
        flash('请选择 Excel 文件', 'error')
        return redirect(url_for('admin_users'))
    if not f.filename.lower().endswith(('.xlsx', '.xls')):
        flash('仅支持 .xlsx / .xls 格式', 'error')
        return redirect(url_for('admin_users'))
    try:
        import openpyxl
        wb = openpyxl.load_workbook(f, data_only=True)
        ws = wb.active
        rows = list(ws.iter_rows(min_row=2, values_only=True))
    except Exception as e:
        flash(f'Excel 解析失败：{e}', 'error')
        return redirect(url_for('admin_users'))
    role_map = {'普通用户': 'user', '管理员': 'admin', '平台管理员': 'platform_admin', '访客': 'guest',
                'user': 'user', 'admin': 'admin', 'platform_admin': 'platform_admin', 'guest': 'guest'}
    db = get_db()
    ok, fail = 0, []
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    for idx, row in enumerate(rows, start=2):
        if row is None or not any(c is not None and str(c).strip() for c in row):
            continue
        username = str(row[0]).strip() if row[0] is not None else ''
        if not username:
            fail.append((idx, '登录名为空，停止读取后续行'))
            break
        password = str(row[1]).strip() if len(row) > 1 and row[1] is not None else ''
        display_name = str(row[2]).strip() if len(row) > 2 and row[2] is not None else username
        role_raw = str(row[3]).strip() if len(row) > 3 and row[3] is not None else '普通用户'
        department = str(row[4]).strip() if len(row) > 4 and row[4] is not None else ''
        email = str(row[5]).strip() if len(row) > 5 and row[5] is not None else ''
        role = role_map.get(role_raw)
        if not role:
            fail.append((idx, f'角色「{role_raw}」不合法（应为 普通用户/管理员/平台管理员/访客）'))
            continue
        if len(password) < 4:
            fail.append((idx, '初始密码少于4位'))
            continue
        if email and not email_service.EMAIL_RE.match(email):
            fail.append((idx, '内网邮箱格式不正确'))
            continue
        exists = db.execute('SELECT id, deleted FROM users WHERE username=?', (username,)).fetchone()
        if exists and not exists['deleted']:
            fail.append((idx, f'用户名 {username} 已存在（未删除）'))
            continue
        if exists:
            # v12.5.17：同名账号此前被删除（软删）→ 复用记录并恢复启用，历史归属自动接回
            db.execute('UPDATE users SET password=?, display_name=?, role=?, department=?, email=?, is_active=1, deleted=0 WHERE id=?',
                       (generate_password_hash(password), display_name, role, department, email, exists['id']))
            ok += 1
            continue
        db.execute('INSERT INTO users (username, password, display_name, role, is_active, created_at, department, email) '
                   'VALUES (?,?,?,?,1,?,?,?)',
                   (username, generate_password_hash(password), display_name, role, now, department, email))
        ok += 1
    db.commit()
    log_operation('用户管理', '批量导入', f'Excel导入用户：成功{ok}条（含复用已删除账号），失败{len(fail)}条', session.get('username'))
    if fail:
        detail = '；'.join(f'第{ln}行：{m}' for ln, m in fail[:10])
        if len(fail) > 10:
            detail += f'…（共{len(fail)}条失败）'
        flash(f'导入完成：成功 {ok} 条（含复用已删除账号），失败 {len(fail)} 条。{detail}', 'error')
    else:
        flash(f'导入完成：成功 {ok} 条（含复用已删除账号）', 'success')
    return redirect(url_for('admin_users'))

@app.route('/admin/users/<int:uid>/update', methods=['POST'])
def admin_user_update(uid):
    """编辑用户：显示名/角色/部门/启用状态（仅平台管理员）"""
    if not _require_admin():
        flash('无权限', 'error')
        return redirect(url_for('index'))
    db = get_db()
    user = db.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
    if not user:
        flash('用户不存在', 'error')
        return redirect(url_for('admin_users'))
    display_name = request.form.get('display_name', '').strip() or user['username']
    role = request.form.get('role', user['role'])
    department = request.form.get('department', '').strip()
    email = (request.form.get('email') or '').strip()
    if email and not email_service.EMAIL_RE.match(email):
        flash('邮箱格式不正确，未保存；可留空', 'error')
        return redirect(url_for('admin_users'))
    # v12.7.10.24：表单若不带启用状态字段（如只改部门/角色），保持原状态，避免误停用
    if 'is_active' in request.form:
        is_active = 1 if request.form.get('is_active') == '1' else 0
    else:
        is_active = user['is_active']
    if role not in ('platform_admin', 'admin', 'user', 'guest'):
        role = user['role']
    # 不允许停用最后一个平台管理员
    if user['role'] == 'platform_admin' and is_active == 0:
        admins = db.execute("SELECT COUNT(*) AS c FROM users WHERE role='platform_admin' AND is_active=1").fetchone()['c']
        if admins <= 1:
            flash('不能停用最后一个平台管理员', 'error')
            return redirect(url_for('admin_users'))
    db.execute('UPDATE users SET display_name=?, role=?, department=?, is_active=?, email=? WHERE id=?',
               (display_name, role, department, is_active, email, uid))
    db.commit()
    log_operation('用户管理', '编辑用户', f'编辑用户#{uid} {user["username"]} → {display_name}（角色：{role}）', session.get('username'))
    flash(f'用户 {display_name} 已更新', 'success')
    return redirect(url_for('admin_users'))

@app.route('/admin/users/<int:uid>/toggle', methods=['POST'])
def admin_user_toggle(uid):
    """启用/停用用户（仅平台管理员）"""
    if not _require_admin():
        flash('无权限', 'error')
        return redirect(url_for('index'))
    db = get_db()
    user = db.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
    if not user:
        flash('用户不存在', 'error')
        return redirect(url_for('admin_users'))
    new_state = 0 if user['is_active'] else 1
    if user['role'] == 'platform_admin' and new_state == 0:
        admins = db.execute("SELECT COUNT(*) AS c FROM users WHERE role='platform_admin' AND is_active=1").fetchone()['c']
        if admins <= 1:
            flash('不能停用最后一个平台管理员', 'error')
            return redirect(url_for('admin_users'))
    db.execute('UPDATE users SET is_active=? WHERE id=?', (new_state, uid))
    db.commit()
    log_operation('用户管理', '启停用户', f'{"停用" if new_state == 0 else "启用"}账号 {user["username"]}', session.get('username'))
    flash(f'账号 {user["username"]} 已{"停用" if new_state == 0 else "启用"}', 'success')
    return redirect(url_for('admin_users'))

@app.route('/admin/users/<int:uid>/reset_pwd', methods=['POST'])
def admin_user_reset_pwd(uid):
    """重置用户密码（仅平台管理员）"""
    if not _require_admin():
        flash('无权限', 'error')
        return redirect(url_for('index'))
    new_pwd = request.form.get('new_password', '').strip()
    if len(new_pwd) < 4:
        flash('新密码至少4位', 'error')
        return redirect(url_for('admin_users'))
    db = get_db()
    user = db.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
    if not user:
        flash('用户不存在', 'error')
        return redirect(url_for('admin_users'))
    db.execute('UPDATE users SET password=? WHERE id=?', (generate_password_hash(new_pwd), uid))
    db.commit()
    log_operation('用户管理', '重置密码', f'重置账号 {user["username"]} 的密码', session.get('username'))
    flash(f'账号 {user["username"]} 密码已重置', 'success')
    return redirect(url_for('admin_users'))

# ============================================================
# v12.5.17 用户管理：修改登录名 + 删除用户（仅平台管理员）
# ============================================================
def _swap_name_in_list(val, old, new):
    """逗号分隔列表中把 old 替换为 new（空值/乱逗号兼容），返回规范化后的串"""
    items = [x.strip() for x in (val or '').split(',') if x.strip()]
    return ','.join(new if x == old else x for x in items)

@app.route('/admin/users/<int:uid>/rename', methods=['POST'])
def admin_user_rename(uid):
    """修改用户登录名（仅平台管理员）：同步更新 WBS 负责人/参与人、需求收集子表归属"""
    if not _require_admin():
        flash('无权限', 'error')
        return redirect(url_for('index'))
    new_name = request.form.get('new_username', '').strip()
    db = get_db()
    user = db.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
    if not user:
        flash('用户不存在', 'error')
        return redirect(url_for('admin_users'))
    if not new_name:
        flash('新登录名不能为空', 'error')
        return redirect(url_for('admin_users'))
    if len(new_name) > 50:
        flash('登录名过长（最多50个字符）', 'error')
        return redirect(url_for('admin_users'))
    dup = db.execute('SELECT id, deleted FROM users WHERE username=? AND id!=?',
                     (new_name, uid)).fetchone()
    if dup:
        if dup['deleted']:
            flash(f'登录名 {new_name} 已被使用（已删除账号占用，暂不能复用为登录名）', 'error')
        else:
            flash(f'登录名 {new_name} 已被使用', 'error')
        return redirect(url_for('admin_users'))
    old = user['username']
    if old == new_name:
        flash('登录名未变化', 'info')
        return redirect(url_for('admin_users'))
    db.execute('UPDATE users SET username=? WHERE id=?', (new_name, uid))
    # 同步业务引用：WBS 项目负责人/参与人员（逗号分隔 username）
    for p in db.execute('SELECT id, owner, participants FROM wbs_projects').fetchall():
        no = _swap_name_in_list(p['owner'], old, new_name)
        np_ = _swap_name_in_list(p['participants'], old, new_name)
        if no != p['owner'] or np_ != p['participants']:
            db.execute('UPDATE wbs_projects SET owner=?, participants=? WHERE id=?',
                       (no, np_, p['id']))
    # 同步需求收集子表：创建人/更新人/参与人员
    # v12.7.10.10 修复：本版本基线未安装需求收集插件时该表不存在，不能因此让改名整体 500
    try:
        for b in db.execute('SELECT id, created_by, updated_by, editors FROM reqcollect_books').fetchall():
            nc = _swap_name_in_list(b['created_by'], old, new_name)
            nu = _swap_name_in_list(b['updated_by'], old, new_name)
            ne = _swap_name_in_list(b['editors'], old, new_name)
            if nc != b['created_by'] or nu != b['updated_by'] or ne != b['editors']:
                db.execute('UPDATE reqcollect_books SET created_by=?, updated_by=?, editors=? WHERE id=?',
                           (nc, nu, ne, b['id']))
    except Exception as e:
        print('[用户改名] 跳过需求收集子表同步:', e)
    db.commit()
    # 若改的是当前登录账号，同步会话登录名（user_name 一并刷新）
    if old == session.get('username'):
        session['username'] = new_name
        session['user_name'] = user['display_name'] or new_name
    log_operation('用户管理', '修改登录名', f'账号 {old} → {new_name}（用户#{uid}）', session.get('username'))
    flash(f'登录名 {old} 已修改为 {new_name}', 'success')
    return redirect(url_for('admin_users'))

@app.route('/admin/users/<int:uid>/delete', methods=['POST'])
def admin_user_delete(uid):
    """删除用户（仅平台管理员）：软删——列表隐藏 + 禁止登录，历史数据归属保留"""
    if not _require_admin():
        flash('无权限', 'error')
        return redirect(url_for('index'))
    db = get_db()
    user = db.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
    if not user:
        flash('用户不存在', 'error')
        return redirect(url_for('admin_users'))
    if user['username'] == session.get('username'):
        flash('不能删除当前登录账号', 'error')
        return redirect(url_for('admin_users'))
    if user['role'] == 'platform_admin' and user['is_active'] == 1:
        admins = db.execute("SELECT COUNT(*) AS c FROM users WHERE role='platform_admin' AND is_active=1 AND COALESCE(deleted,0)=0").fetchone()['c']
        if admins <= 1:
            flash('不能删除最后一个启用的平台管理员', 'error')
            return redirect(url_for('admin_users'))
    db.execute('UPDATE users SET deleted=1, is_active=0 WHERE id=?', (uid,))
    db.commit()
    log_operation('用户管理', '删除用户', f'删除账号 {user["username"]}（{user["display_name"] or "-"}，角色：{user["role"]}）', session.get('username'))
    flash(f'用户 {user["username"]} 已删除（列表不再显示，历史数据归属保留）', 'success')
    return redirect(url_for('admin_users'))

# ============================================================
# v12.1.0 插件管理（仅平台管理员）：列表/启停/上传安装/卸载
# ============================================================
@app.route('/admin/plugins')
def admin_plugins():
    if not _require_admin():
        flash('无权限访问插件管理', 'error')
        return redirect(url_for('index'))
    plugins = plugin_system.get_plugins_admin()
    # v12.4.5 表一致性报告（登记 vs 实际建表，冲突/未登记告警红字显示）
    integrity_warnings, integrity_infos = plugin_system.check_plugin_tables_integrity()
    # v17.8.3.2：历史库可能残留已卸载插件的 table 登记，插件目录/清单都不在了就不再红字告警，
    # 否则管理页会把“已删除插件的历史映射”误报成“当前插件缺表”。
    _active_pids = {p['id'] for p in plugins}
    def _warning_is_active(w):
        if w.startswith('插件「') and '」' in w:
            return w.split('「', 1)[1].split('」', 1)[0] in _active_pids
        return True
    integrity_warnings = [w for w in integrity_warnings if _warning_is_active(w)]
    # v12.1.2 待重启生效提示：上传安装的插件在重启系统前，蓝图未注册（Flask 限制），导航/入口暂不出现
    registered = set(current_app.view_functions.keys())
    pending = [p for p in plugins if p.get('install_type') in ('upload', 'dir')
               and p.get('endpoint') not in registered]
    # v17.8.26.0：数据开放接口体检覆盖"有独立库"的插件 + 外部接入插件。
    # 主库插件（WBS、共享信息列表）由平台级 /api/open/v1 直出，不参与插件级 §13 体检，
    # 否则会在管理页冒出与事实不符的黄色"未实现"标签。
    open_status = {}
    for _p in plugins:
        if not _p.get('endpoint'):
            continue
        if _p.get('data_mode') != 'own_db' and _p.get('install_type') not in ('upload', 'dir'):
            continue
        try:
            open_status[_p['id']] = plugin_system.plugin_openapi_status(_p['id'])
        except Exception:
            pass
    return render_template('admin_plugins.html', plugins=plugins,
                           role_permissions=ROLE_PERMISSIONS, pending_restart=pending,
                           integrity_warnings=integrity_warnings, integrity_infos=integrity_infos,
                           open_status=open_status)

@app.route('/admin/open-api')
def admin_open_api():
    if not _require_admin():
        flash('无权限访问数据开放接口', 'error')
        return redirect(url_for('index'))
    import open_api as _oa
    key = _oa.api_key()
    mask = key[:10] + '…' + key[-4:] if len(key) > 16 else key
    host = request.host_url.rstrip('/')
    datasets = [
        ('需求工单', '/api/open/v1/demand_orders', 'q, product, status, version, owner, since'),
        ('需求流转记录', '/api/open/v1/demand_orders/<id>/timeline', '按需求 id 取流程档案与时间线'),
        ('测试任务', '/api/open/v1/test_campaigns', 'q, product, status'),
        ('测试轮次', '/api/open/v1/test_rounds', 'campaign'),
        ('测试用例', '/api/open/v1/test_cases', 'q, campaign'),
        ('缺陷', '/api/open/v1/defects', 'q, product, status, version, since'),
        ('版本规划', '/api/open/v1/versions', 'q, product, status'),
        ('WBS 项目', '/api/open/v1/wbs_projects', 'q, product, status'),
        ('WBS 任务', '/api/open/v1/wbs_tasks', 'q, project, status, owner'),
        ('共享信息列表', '/api/open/v1/sheets', '分页列出共享表格'),
        ('共享信息内容', '/api/open/v1/sheets/<id>', 'cellData 拍平成表头+行'),
    ]
    # v17.8.26.0：插件级 §13 接口清单（有独立库的插件各有两个只读接口），供管理员自检
    plugin_datasets = []
    try:
        for src in plugin_system.plugin_data_sources():
            st = src.get('openapi') or {}
            if st.get('exempt'):
                continue  # 参考镜像等豁免插件不列接口，避免给出不存在的地址
            man = plugin_system.plugin_manifest(src.get('id'))
            if str((man.get('data') or {}).get('mode') or '') == 'main_db_prefix':
                continue  # 主库插件由平台级 /api/open/v1 直出，不列插件级接口，避免误报"未实现"
            prefix = man.get('url_prefix') or (('/' + str(src.get('id'))) if src.get('id') else '')
            if isinstance(prefix, (list, tuple)):
                prefix = prefix[0] if prefix else ''
            if not prefix:
                continue
            plugin_datasets.append({
                'id': src.get('id'),
                'name': src.get('name'),
                'install_type': src.get('install_type'),
                'datasets_url': str(prefix).rstrip('/') + '/__openapi/datasets',
                'rows_url': str(prefix).rstrip('/') + '/__openapi/rows',
                'supported': bool(st.get('supported')),
                'exempt': bool(st.get('exempt')),
                'exempt_reason': str(st.get('reason') or ''),
                'count': len(st.get('tables') or []),
            })
    except Exception as _e:
        print('[数据开放] 插件接口清单读取失败：%s' % _e)
    return render_template('admin_open_api.html', key=key, mask=mask, host=host, datasets=datasets,
                           plugin_datasets=plugin_datasets)


@app.route('/admin/open-api/regenerate', methods=['POST'])
def admin_open_api_regenerate():
    if not _require_admin():
        flash('无权限操作数据开放接口', 'error')
        return redirect(url_for('index'))
    import open_api as _oa
    _oa.regenerate_key()
    flash('已生成新的 API Key，旧 Key 立即失效；用到旧 Key 的脚本需要同步更新。', 'success')
    return redirect(url_for('admin_open_api'))


# ============================================================
# v17.8.28.0 锁定变更审批：方案/测试方案固定、版本需求冻结后的解除申请
# 普通用户只能提交申请，管理员在这里审批；通过后才产生限时修改窗口或解冻事实。
# ============================================================
def _can_review_lock_change():
    """仅系统管理员（platform_admin）可审批锁定变更。"""
    return session.get('user_role') == 'platform_admin'


LOCK_STATUSES = ('待审批', '已通过', '已驳回', '已取消', '已使用', '已失效')


def _lock_dashboard_context(status='待审批', kind=''):
    """工作台内嵌审批面板的数据；不单独开页面。"""
    status = status if status in LOCK_STATUSES or status == '全部' else '待审批'
    rows = lock_service.list_requests(status=None if status == '全部' else status,
                                      kind=kind or None, limit=300)
    for r in rows:
        try:
            r['extra_obj'] = json.loads(r.get('extra') or '{}')
        except Exception:
            r['extra_obj'] = {}
    counts = {s: len(lock_service.list_requests(status=s, limit=1000))
              for s in LOCK_STATUSES}
    return dict(lock_rows=rows, lock_status=status, lock_kind=kind, lock_counts=counts,
                lock_kind_labels=lock_service.KIND_LABELS, lock_statuses=LOCK_STATUSES)


@app.route('/admin/lock-requests')
def admin_lock_requests():
    """兼容旧链接：审批已并入我的工作台，不再占用左侧导航。"""
    if not _can_review_lock_change():
        flash('无权限访问变更审批', 'error')
        return redirect(url_for('index'))
    status = (request.args.get('status') or '待审批').strip()
    return redirect(url_for('index', lock_status=status, _anchor='lock-approval'))


@app.route('/admin/lock-requests/<int:req_id>/review', methods=['POST'])
def admin_lock_request_review(req_id):
    if not _can_review_lock_change():
        flash('无权限审批变更申请', 'error')
        return redirect(url_for('index'))
    decision = (request.form.get('decision') or '').strip()
    comment = (request.form.get('comment') or '').strip()
    if decision not in ('approve', 'reject'):
        flash('审批动作不合法', 'error')
        return redirect(url_for('index', lock_status='待审批', _anchor='lock-approval'))
    if decision == 'reject' and not comment:
        flash('驳回必须填写原因', 'error')
        return redirect(url_for('index', lock_status='待审批', _anchor='lock-approval'))
    ok, msg = lock_service.review_request(req_id, decision == 'approve',
                                          session.get('display_name') or session.get('username') or '',
                                          comment)
    flash(msg, 'success' if ok else 'error')
    next_url = (request.form.get('next') or '').strip()
    if (not next_url.startswith('/')) or next_url.startswith(('//', '/\\', '\\')):
        next_url = url_for('index', lock_status='待审批', _anchor='lock-approval')
    return redirect(next_url)


@app.route('/admin/db-cleanup')
def admin_db_cleanup():
    """v12.6.6 孤儿表清理：列出无人使用的残留表，平台管理员可一键删除"""
    if not _require_admin():
        flash('无权限访问', 'error')
        return redirect(url_for('index'))
    orphans = plugin_system.find_orphan_tables()
    return render_template('db_cleanup.html', orphans=orphans)


@app.route('/admin/db-cleanup/drop', methods=['POST'])
def admin_db_cleanup_drop():
    if not _require_admin():
        flash('无权限', 'error')
        return redirect(url_for('index'))
    tname = request.form.get('table_name', '').strip()
    ok, msg = plugin_system.drop_orphan_table(tname)
    flash(msg, 'success' if ok else 'error')
    return redirect(url_for('admin_db_cleanup'))


@app.route('/admin/plugins/<plugin_id>/toggle', methods=['POST'])
def admin_plugin_toggle(plugin_id):
    if not _require_admin():
        flash('无权限', 'error')
        return redirect(url_for('index'))
    enabled = request.form.get('enabled') == '1'
    ok, msg = plugin_system.set_plugin_enabled(plugin_id, enabled)
    flash(msg, 'success' if ok else 'error')
    return redirect(url_for('admin_plugins'))

@app.route('/admin/plugins/<plugin_id>/uninstall', methods=['POST'])
def admin_plugin_uninstall(plugin_id):
    if not _require_admin():
        flash('无权限', 'error')
        return redirect(url_for('index'))
    ok, msg = plugin_system.uninstall_plugin(plugin_id)
    flash(msg, 'success' if ok else 'error')
    return redirect(url_for('admin_plugins'))

@app.route('/admin/plugins/upload', methods=['POST'])
def admin_plugin_upload():
    """上传安装插件包（zip）：校验 manifest → 解压 plugins/<id> → 登记注册"""
    if not _require_admin():
        flash('无权限', 'error')
        return redirect(url_for('index'))
    f = request.files.get('plugin_zip')
    if not f or not f.filename:
        flash('请选择插件压缩包（zip）', 'error')
        return redirect(url_for('admin_plugins'))
    if not f.filename.lower().endswith('.zip'):
        flash('仅支持 .zip 格式的插件包', 'error')
        return redirect(url_for('admin_plugins'))
    import zipfile, io
    raw = f.read()
    if len(raw) > 20 * 1024 * 1024:
        flash('插件包过大（上限 20MB）', 'error')
        return redirect(url_for('admin_plugins'))
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        flash('压缩包损坏，无法解析', 'error')
        return redirect(url_for('admin_plugins'))
    # 顶层目录推断
    names = zf.namelist()
    top = None
    for n in names:
        parts = [p for p in n.split('/') if p]
        if parts:
            top = parts[0]
            break
    if not top:
        flash('压缩包为空', 'error')
        return redirect(url_for('admin_plugins'))
    # 防路径穿越
    for n in names:
        if n.startswith('/') or '..' in n.split('/'):
            flash('压缩包包含非法路径', 'error')
            return redirect(url_for('admin_plugins'))
    import os, shutil
    plugins_root = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'plugins')
    target = os.path.join(plugins_root, top)
    if os.path.exists(target):
        flash(f'插件目录 {top} 已存在，请先卸载或使用其他插件id', 'error')
        return redirect(url_for('admin_plugins'))
    os.makedirs(target, exist_ok=True)
    # v12.5.28 安全修复：zip 炸弹防护——解压后总大小 ≤200MB、文件数 ≤2000，
    # 防止 20MB 压缩包解压出数 GB 数据耗尽磁盘/内存
    _MAX_UNZIP_BYTES = 200 * 1024 * 1024
    _MAX_UNZIP_FILES = 2000
    total_bytes = 0
    file_count = 0
    for n in names:
        if n.endswith('/'):
            continue
        file_count += 1
        try:
            total_bytes += zf.getinfo(n).file_size
        except KeyError:
            flash('压缩包包含非法条目', 'error')
            shutil.rmtree(target, ignore_errors=True)
            return redirect(url_for('admin_plugins'))
        if file_count > _MAX_UNZIP_FILES or total_bytes > _MAX_UNZIP_BYTES:
            flash('插件包解压后过大（上限 200MB / 2000 个文件），已拒绝', 'error')
            shutil.rmtree(target, ignore_errors=True)
            return redirect(url_for('admin_plugins'))
    for n in names:
        if n.endswith('/'):
            continue
        dest = os.path.join(target, n[len(top) + 1:] if n.startswith(top + '/') else n)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with zf.open(n) as src, open(dest, 'wb') as dst:
            dst.write(src.read())
    # 校验 manifest 并即时注册
    ok, msg = _load_uploaded_plugin(top, target)
    if not ok:
        shutil.rmtree(target, ignore_errors=True)
        flash(f'插件校验失败，已回滚：{msg}', 'error')
        return redirect(url_for('admin_plugins'))
    flash(f'插件 {top} 安装成功（{msg}）。因 Flask 框架限制，上传的插件需重启系统后完全生效：先点「停止系统.bat」，再点「启动系统.bat」。', 'success')
    return redirect(url_for('admin_plugins'))


def _load_uploaded_plugin(plugin_id, target):
    """加载上传的插件包：检查 manifest + blueprint，登记并即时注册。返回 (ok, msg)"""
    import importlib, sys
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        mod = importlib.import_module(f'plugins.{plugin_id}')
        if not hasattr(mod, 'manifest') or not hasattr(mod, 'blueprint'):
            return False, '插件包缺少 manifest 或 blueprint（见《插件开发规范》）'
        man = mod.manifest
        if man.get('id') != plugin_id:
            return False, f'manifest.id（{man.get("id")}）与目录名（{plugin_id}）不一致'
        plugin_system.register_uploaded_plugin(plugin_id, man, mod.blueprint)
        # v12.7.10.10 数据开放接口检查：不阻断安装，但必须让管理员当场看到是否达标
        try:
            _st = plugin_system.plugin_openapi_status(plugin_id)
            if _st.get('exempt'):
                _open_msg = '数据开放接口不适用（%s）' % _st.get('reason', '参考镜像插件')
            elif _st.get('supported'):
                _open_msg = '数据开放接口已实现（平台 AI 可读取其全部数据集）'
            else:
                _open_msg = '数据开放接口未实现（%s），平台 AI 将直读独立库兜底；请按《插件开发规范》§13 补齐' % _st.get('reason', '原因未知')
        except Exception as _e:
            _open_msg = '数据开放接口检查失败：%s' % _e
        log_operation('插件管理', '安装', f'上传安装插件 {plugin_id}（{man.get("name", plugin_id)}）', session.get('username'))
        return True, f'{man.get("name", plugin_id)} 已启用；{_open_msg}'
    except Exception as e:
        return False, f'加载失败：{e}'


# ============================================================
# v12.7.1 数据备份中心（仅平台管理员）：
# 手动备份 / 备份列表 / 下载备份 / 恢复（恢复前自动保护现场）
# 自动备份：启动时 perform_backup()；保留策略：各前缀最近 7 份
# ============================================================
def _backup_dir():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'backups')


def _db_rowcount(path):
    """统计一个库里所有业务表的总行数（用于恢复前后对比提示）。失败返回 -1。"""
    try:
        c = sqlite3.connect(path, timeout=30)
        try:
            names = [r[0] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%'")]
            n = 0
            for t in names:
                try:
                    n += c.execute('SELECT COUNT(*) FROM "%s"' % t.replace('"', '""')).fetchone()[0]
                except Exception:
                    pass
            return n
        finally:
            c.close()
    except Exception:
        return -1


def _plugin_rows_total():
    """统计 app/data/*.db 里所有插件库的总行数；空库或读取失败按 0 处理。"""
    total = 0
    try:
        data_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')
        if os.path.isdir(data_dir):
            for f in os.listdir(data_dir):
                if f.endswith('.db'):
                    total += max(0, _db_rowcount(os.path.join(data_dir, f)))
    except Exception:
        pass
    return total


def _startup_backup_worthwhile():
    """启动自动备份前判断这套数据值不值得留档。

    v17.9.18.5：全新安装/刚迁移完的空库，启动时也会生成一套「备份」；
    插件库全是 0 行，但主库有 30-90 行账号、角色、插件登记等平台种子数据，
    页面看起来和真实备份一模一样，而且时间戳最新。用户迁移旧数据后如果选错这一组，
    整组恢复就会把已经恢复好的插件业务数据再清空一次。
    这里把「没有任何插件业务数据、主库也不到 120 行」视为初始化空库，不生成自动备份；
    用户正式录入数据后，插件库先有行，或主库超过阈值，再开始每日自动留档。
    """
    try:
        db = app.config.get('DATABASE')
        if not db or not os.path.exists(db):
            return False
        return _plugin_rows_total() > 0 or _db_rowcount(db) > 120
    except Exception:
        return True


def _backup_groups():
    """v13.0.0.11：把备份文件按「同一时间戳的一套」归堆。

    一次「立即备份全部数据」会产出同一 ts 的多个文件（主库 + 各插件库 + 插件包快照），
    物理上必须分开（插件数据独立库），逻辑上是一套。这里按 ts 归组，页面上以「备份组」
    为单位呈现，避免同一套文件在列表里被拆成互不相干的几行。
    「恢复前自动保护」的时间戳与所恢复的备份组不同，不做强行归组，统一放进保护留档区。
    返回 {'groups': [...], 'protects': [...], 'stats': {...}}
    """
    import re as _re
    bdir = _backup_dir()
    stats = {'count': 0, 'size': 0, 'latest': '', 'latest_n': 0}
    if not os.path.isdir(bdir):
        return {'groups': [], 'protects': [], 'stats': stats}
    _pat = _re.compile(r'^(?P<pre>.+?)_(?P<tag>备份|保护)_(?P<d>\d{8})_(?P<t>\d{6})\.(?P<ext>db|zip)$')
    groups = {}
    protects = {}
    for f in sorted(os.listdir(bdir)):
        if not (f.endswith('.db') or f.endswith('.zip')):
            continue
        m = _pat.match(f)
        if not m:
            continue
        fp = os.path.join(bdir, f)
        try:
            size = os.path.getsize(fp)
        except OSError:
            continue
        if size <= 0:
            continue
        pre, tag, ext = m.group('pre'), m.group('tag'), m.group('ext')
        ts = '%s_%s' % (m.group('d'), m.group('t'))
        when = '%s-%s-%s %s:%s:%s' % (m.group('d')[:4], m.group('d')[4:6], m.group('d')[6:],
                                     m.group('t')[:2], m.group('t')[2:4], m.group('t')[4:])
        if ext == 'zip':
            if pre == 'files':
                lib, label = 'files', '附件文件'
            else:
                lib, label = 'pack', '插件包'
        elif pre == 'business':
            lib, label = 'main', '主库'
        else:
            lib, label = 'plugin', '插件库'
        rows = _db_rowcount(fp) if ext == 'db' else 0
        item = {'name': f, 'size': size, 'lib': lib, 'label': label,
                'pre': pre, 'ts': ts, 'when': when, 'is_pack': ext == 'zip',
                'rows': rows}
        bucket = protects if tag == '保护' else groups
        g = bucket.setdefault(ts, {'ts': ts, 'when': when, 'items': [],
                                   'size': 0, 'plugins': [], 'main': None, 'pack': None,
                                   'files': None})
        g['items'].append(item)
        g['size'] += size
        if lib == 'plugin':
            g['plugins'].append(pre)
            g['plugin_rows'] = g.get('plugin_rows', 0) + rows
        elif lib == 'main':
            g['main'] = item
            g['main_rows'] = rows
        elif lib == 'files':
            g['files'] = item
        else:
            g['pack'] = item

    for g in list(groups.values()) + list(protects.values()):
        g.setdefault('main_rows', 0)
        g.setdefault('plugin_rows', 0)
        g['total_rows'] = g['main_rows'] + g['plugin_rows']
        g['empty_plugin_group'] = bool(g['plugins']) and g['plugin_rows'] == 0
    for g in groups.values():
        g['items'].sort(key=lambda x: ({'main': 0, 'plugin': 1, 'pack': 2, 'files': 3}[x['lib']], x['pre']))
    for g in protects.values():
        g['items'].sort(key=lambda x: ({'main': 0, 'plugin': 1, 'pack': 2, 'files': 3}[x['lib']], x['pre']))

    gl = sorted(groups.values(), key=lambda x: x['ts'], reverse=True)
    pl = sorted(protects.values(), key=lambda x: x['ts'], reverse=True)
    stats['count'] = len(gl)
    stats['size'] = sum(g['size'] for g in gl)
    if gl:
        stats['latest'] = gl[0]['when']
        stats['latest_n'] = len(gl[0]['items'])
    return {'groups': gl, 'protects': pl, 'stats': stats}


def _backup_list():
    """返回备份文件列表（按时间倒序）：名称/大小/修改时间/类型"""
    bdir = _backup_dir()
    if not os.path.isdir(bdir):
        return []
    out = []
    import re as _re
    for f in os.listdir(bdir):
        if not (f.endswith('.db') or f.endswith('.zip')):
            continue
        if '_备份_' not in f and '_保护_' not in f:
            continue
        fp = os.path.join(bdir, f)
        try:
            st = os.stat(fp)
            if st.st_size <= 0:
                continue
            pre = _re.split(r'_备份_|_保护_', f)[0]
            _is_prot = '_保护_' in f
            if f.endswith('.zip'):
                kind = '附件文件(任务附件等上传文件)' if pre == 'files' else '插件包(含插件本体)'
            else:
                kind = '主库' if pre == 'business' else f'插件库({pre})'
            if _is_prot:
                kind += '〔恢复前自动保护〕'
            # v13.0.0.9：生成时间取文件名里的时间戳（xxx_备份_20261114_004506.db），
            # 导入的旧备份也显示它当初的生成时刻，不会再出现"文件名 11-14、时间列 11-13"的矛盾
            _tm = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(st.st_mtime))
            _mm = _re.search(r'_(?:备份|保护)_(\d{8})_(\d{6})\.(?:db|zip)$', f)
            if _mm:
                _d, _t = _mm.group(1), _mm.group(2)
                _tm = f'{_d[:4]}-{_d[4:6]}-{_d[6:]} {_t[:2]}:{_t[2:4]}:{_t[4:]}'
            out.append({'name': f, 'size': st.st_size,
                        'mtime': _tm,
                        'kind': kind})
        except Exception:
            pass
    out.sort(key=lambda x: x['name'], reverse=True)
    return out


def _upload_roots():
    """v13.0.0.34：需要随备份迁移的上传文件目录。
    任务附件、导入快照都在 <插件>/uploads 下，历史版本顶层也可能有 app/uploads。"""
    app_root = os.path.dirname(os.path.abspath(__file__))
    roots = []
    pdir = os.path.join(app_root, 'plugins')
    if os.path.isdir(pdir):
        for d in sorted(os.listdir(pdir)):
            ud = os.path.join(pdir, d, 'uploads')
            if os.path.isdir(ud):
                roots.append((os.path.join('plugins', d, 'uploads'), ud))
    ud_top = os.path.join(app_root, 'uploads')
    if os.path.isdir(ud_top):
        roots.append(('uploads', ud_top))
    # v17.9.18.6：插件把上传/报告放在 data/<plugin>_uploads 时，旧逻辑只扫 plugins/*/uploads，
    # 换机或整组恢复后库里有记录、磁盘却没文件。所有 *_uploads 一并纳入同一附件包。
    data_dir = os.path.join(app_root, 'data')
    if os.path.isdir(data_dir):
        for d in sorted(os.listdir(data_dir)):
            if not d.endswith('_uploads'):
                continue
            ud = os.path.join(data_dir, d)
            if os.path.isdir(ud):
                roots.append((os.path.join('data', d), ud))
    return roots


def _iter_upload_files():
    """遍历需要备份的上传文件，产出 (压缩包内相对路径, 本机绝对路径)。"""
    for arc, base in _upload_roots():
        for root, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d != '__pycache__']
            for fn in files:
                if fn.endswith(('.pyc', '.pyo')) or fn.startswith('.tmp'):
                    continue
                fp = os.path.join(root, fn)
                rel = os.path.join(arc, os.path.relpath(fp, base)).replace(os.sep, '/')
                yield rel, fp


def _files_pack_sig():
    """上传文件的签名：路径 + 大小 + 修改时间。没变化就不重复打包。"""
    import hashlib
    parts = []
    for rel, fp in _iter_upload_files():
        try:
            st = os.stat(fp)
        except OSError:
            continue
        parts.append('%s|%d|%d' % (rel, st.st_size, int(st.st_mtime)))
    if not parts:
        return ''
    return hashlib.md5('\n'.join(sorted(parts)).encode('utf-8')).hexdigest()


def _make_files_pack(bdir, ts, tag='备份', made=None, skipped=None, force=False):
    """v13.0.0.34：把上传文件打成一个 files_<tag>_<ts>.zip，和数据库同属一个备份组。
    文件没变化且已有同类别压缩包时跳过，避免每次启动都复制一份。"""
    import zipfile
    made = made if made is not None else []
    skipped = skipped if skipped is not None else []
    items = list(_iter_upload_files())
    if not items:
        skipped.append('files')
        return None
    sig = _files_pack_sig()
    sig_file = os.path.join(bdir, '.files.sig')
    prev = ''
    try:
        if os.path.exists(sig_file):
            prev = open(sig_file, encoding='utf-8').read().strip()
    except Exception:
        prev = ''
    import glob as _glob
    has_zip = bool(_glob.glob(os.path.join(bdir, 'files_%s_*.zip' % tag)))
    if prev == sig and has_zip and not force:
        skipped.append('files')
        return None
    pz = os.path.join(bdir, 'files_%s_%s.zip' % (tag, ts))
    n = 0
    with zipfile.ZipFile(pz, 'w', zipfile.ZIP_DEFLATED, compresslevel=1, strict_timestamps=False) as z:
        for rel, fp in items:
            try:
                z.write(fp, rel)
                n += 1
            except OSError:
                continue
    if not n:
        try:
            os.remove(pz)
        except Exception:
            pass
        skipped.append('files')
        return None
    os.utime(pz, None)
    made.append(os.path.basename(pz))
    try:
        with open(sig_file, 'w', encoding='utf-8') as sf:
            sf.write(sig)
    except Exception:
        pass
    return pz


def _restore_files_pack(zip_path, overwrite=False):
    """把 files_*.zip 里的上传文件写回 app 目录。
    默认只补缺：目标文件已存在就跳过（恢复旧备份不该把线上正在用的附件覆盖成旧版）。
    返回 (写入数, 已存在跳过数)。"""
    import zipfile
    app_root = os.path.dirname(os.path.abspath(__file__))
    n_rest = 0
    n_keep = 0
    with zipfile.ZipFile(zip_path) as z:
        for info in z.infolist():
            name = info.filename.replace('\\', '/')
            parts = name.split('/')
            if info.is_dir() or '..' in parts or name.startswith('/'):
                continue
            if not (name.startswith('plugins/') or name.startswith('uploads/')
                    or (name.startswith('data/') and len(parts) > 2 and parts[1].endswith('_uploads'))):
                continue
            dst = os.path.join(app_root, *parts)
            if os.path.exists(dst) and not overwrite:
                n_keep += 1
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with z.open(info) as src, open(dst, 'wb') as out:
                out.write(src.read())
            n_rest += 1
    return n_rest, n_keep


def _extract_plugin_pack(zip_path):
    """v12.7.10.11 还原插件包快照：只允许写入 plugins/ 下的文件（拒绝绝对路径与 .. 穿越）。
    返回 (写入文件数, 涉及插件 id 列表)。"""
    import zipfile
    app_root = os.path.dirname(os.path.abspath(__file__))
    n = 0
    pids = []
    skipped = []
    # v12.7.10.18：平台自带的插件（WBS / 云文档表格）代码随版本走，不能被旧备份回退，
    # 否则用旧备份恢复插件包会把新版本修好的代码覆盖回旧版（实测会重现旧缺陷）。
    _protected = set()
    try:
        _protected = {p['id'] for p in plugin_system.PLUGINS} | set(getattr(plugin_system, 'BUNDLED_DIR_PLUGINS', set()))
    except Exception:
        _protected = {'wbs', 'univer_sheet'}
    # v12.7.10.18：恢复插件包只补回“缺失的插件”，不覆盖已存在的插件目录。
    # 原因：插件包备份会把发布时的插件代码一起打包，升级后再恢复旧备份会把平台对插件的修复覆盖回旧版
    # （实测：合同插件的表头校验被回退，脏数据再次写进库并导致列表页 500）。
    _existing = []
    try:
        for _d in os.listdir(os.path.join(app_root, 'plugins')):
            if os.path.isfile(os.path.join(app_root, 'plugins', _d, '__init__.py')):
                _existing.append(_d)
    except Exception:
        pass

    with zipfile.ZipFile(zip_path) as z:
        for info in z.infolist():
            name = info.filename.replace('\\', '/')
            parts = name.split('/')
            if not name.startswith('plugins/') or '..' in parts:
                continue
            if len(parts) >= 2 and (parts[1] in _protected or parts[1] in _existing):
                if parts[1] not in skipped:
                    skipped.append(parts[1])
                continue
            path = os.path.join(app_root, *parts)
            if info.is_dir():
                os.makedirs(path, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with z.open(info) as src, open(path, 'wb') as dst:
                dst.write(src.read())
            n += 1
            if len(parts) >= 3 and parts[1] and parts[1] not in pids:
                pids.append(parts[1])
    return n, pids, skipped


@app.route('/admin/backup')
def admin_backup():
    if not _require_admin():
        flash('无权限', 'error')
        return redirect(url_for('index'))
    grouped = _backup_groups()
    # v17.9.21.0：标记“这一组是否包含当前所有插件库”。手动备份已强制完整；
    # 旧版本/自动备份可能只含变化的库，跨版本迁移时要在卡片上明确提示。
    try:
        _dd = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')
        _cp = sorted(f[:-3] for f in os.listdir(_dd)
                     if f.endswith('.db') and os.path.getsize(os.path.join(_dd, f)) > 0)
        for _g in grouped['groups']:
            _g['current_plugins'] = _cp
            _g['missing_plugins'] = [x for x in _cp if x not in _g.get('plugins', [])]
            _g['complete_group'] = not _g['missing_plugins']
    except Exception:
        pass
    try:
        from config import APP_VERSION
    except Exception:
        APP_VERSION = '13.0.0.11'
    return render_template('admin_backup.html', files=_backup_list(),
                           groups=grouped['groups'], protects=grouped['protects'],
                           stats=grouped['stats'], current_plugin_rows=_plugin_rows_total(),
                           current_db=os.path.basename(app.config['DATABASE']),
                           app_version=APP_VERSION)


_LAST_MANUAL_BACKUP = {'ts': 0.0}


@app.route('/admin/backup/run', methods=['POST'])
def admin_backup_run():
    if not _require_admin():
        flash('无权限', 'error')
        return redirect(url_for('index'))
    # v12.7.10.19：连点会生成多套同名/同秒备份，10 秒内只处理第一次
    _now = time.time()
    if _now - _LAST_MANUAL_BACKUP.get('ts', 0.0) < 10:
        _left = int(10 - (_now - _LAST_MANUAL_BACKUP.get('ts', 0.0))) + 1
        flash(f'刚刚已经备份过了，请 {_left} 秒后再点（每点一次会生成一整套备份，连点会产生多套重复备份）', 'warning')
        return redirect(url_for('admin_backup'))
    _LAST_MANUAL_BACKUP['ts'] = _now
    try:
        ok, msg, made = perform_backup('手动', complete=True)
        flash(f'💾 备份成功：{msg}' if ok else f'备份未执行：{msg}', 'success' if ok else 'error')
    except Exception as e:
        flash(f'备份失败：{e}', 'error')
    return redirect(url_for('admin_backup'))


@app.route('/admin/backup/download/<path:fname>')
def admin_backup_download(fname):
    if not _require_admin():
        flash('无权限', 'error')
        return redirect(url_for('index'))
    import re
    if (not fname.endswith(('.db', '.zip'))
            or ('_备份_' not in fname and '_保护_' not in fname)
            or '/' in fname or '\\' in fname
            or not re.fullmatch(r'[\w\u4e00-\u9fff\-_]+\.(db|zip)', fname)):
        flash('非法的备份文件名', 'error')
        return redirect(url_for('admin_backup'))
    bdir = _backup_dir()
    if not os.path.exists(os.path.join(bdir, fname)):
        flash('备份文件不存在', 'error')
        return redirect(url_for('admin_backup'))
    return send_from_directory(bdir, fname, as_attachment=True)


@app.route('/admin/backup/restore', methods=['POST'])
def admin_backup_restore():
    """v13.0.0：恢复期间关闸。
    备份恢复是整库覆盖；若此时其它请求线程仍在读写同一个库，SQLite 在线 backup 会与活动事务
    冲突，抛 disk I/O error 并把后续所有请求打成 500（用户侧表现就是"点恢复没反应、系统坏掉"）。
    这里先拦住新请求、等在途请求收尾，再执行覆盖，最后无论成败必定开闸。"""
    if _RESTORE_GATE.is_set():
        flash('已有恢复任务正在进行，请稍候再试。', 'warning')
        return redirect(url_for('admin_backup'))
    with _RESTORE_LOCK:
        _RESTORE_GATE.set()
        try:
            time.sleep(0.5)
            return _admin_backup_restore_body()
        finally:
            # v13.0.0.26：开闸前先把库"预热"到可正常服务。整库覆盖 + WAL 合并刚完成时，
            # 第一批新建连接可能撞上 disk I/O error，用户会看到 500。这里先自己试连几次，
            # 失败就等 0.25 秒再试，最多 2 秒，确认库能正常读写了才放请求进来。
            try:
                _warm_db(app.config['DATABASE'])
            except Exception:
                pass
            _RESTORE_GATE.clear()


def _admin_backup_restore_body():
    """从备份列表恢复：先把当前库另存为保护备份 → checkpoint → 覆盖目标库 → 清 wal/shm。
    运行时覆盖受文件占用影响时给出明确指引（先停止系统再恢复）。"""
    if not _require_admin():
        flash('无权限', 'error')
        return redirect(url_for('index'))
    fname = (request.form.get('backup_file') or '').strip()
    import re
    if (not fname.endswith(('.db', '.zip'))
            or '_备份_' not in fname
            or '/' in fname or '\\' in fname
            or not re.fullmatch(r'[\w\u4e00-\u9fff\-_]+\.(db|zip)', fname)):
        flash('请选择有效的备份文件', 'error')
        return redirect(url_for('admin_backup'))
    bdir = _backup_dir()
    src = os.path.join(bdir, fname)
    if not os.path.exists(src):
        flash('备份文件不存在，无法恢复', 'error')
        return redirect(url_for('admin_backup'))

    # v13.0.0.34：附件文件包单独还原（只补缺失，不覆盖已有文件）
    if fname.endswith('.zip') and fname.startswith('files_'):
        try:
            nr, nk = _restore_files_pack(src)
            log_operation('数据备份', '还原附件文件', f'{fname}（写入 {nr} 个，跳过 {nk} 个）', session.get('username'))
            flash(f'✅ 已还原附件文件包：写入 {nr} 个文件，已存在跳过 {nk} 个（不覆盖线上正在用的文件）。', 'success')
        except Exception as e:
            flash(f'还原附件文件包失败：{e}', 'error')
        return redirect(url_for('admin_backup'))

    # v12.7.10.11：插件包快照（zip）单独还原 —— 把 plugins/<id> 目录写回去
    if fname.endswith('.zip'):
        try:
            ok, _msg, _ = perform_backup('恢复前保护', only='pluginpack')
        except Exception:
            ok = False
        if not ok:
            flash('还原中止：现场保护备份失败。请先停止系统，再手动把该 zip 解压到 app/plugins/ 后启动。', 'error')
            return redirect(url_for('admin_backup'))
        try:
            n, pids, skipped_pids = _extract_plugin_pack(src)
            if not n and skipped_pids:
                flash(f'该插件包里只有已安装的插件（{", ".join(skipped_pids)}），本次没有新增内容——它们现在的版本比备份旧版更新，不做覆盖。如需回退，请先在插件管理里卸载，再还原这个备份。', 'warning')
            elif not n:
                flash('该压缩包里没有可还原的插件文件（正确结构应为 plugins/<插件id>/…）', 'error')
            else:
                plugin_system.invalidate_openapi_cache()
                log_operation('数据备份', '还原插件包', f'{fname}（{", ".join(pids)}）', session.get('username'))
                _skip_tip = ''
                if skipped_pids:
                    _skip_tip = (f'；已跳过 {", ".join(skipped_pids)}'
                                 f'（这些插件当前已存在，为避免用旧备份覆盖新版本代码，本次不改动它们；如需用备份覆盖，请先在插件管理里卸载该插件再还原）')
                flash(f'✅ 已还原插件包：{", ".join(pids) or "-"}（共 {n} 个文件）{_skip_tip}。'
                      f'请重启系统（停止.bat → 启动.bat）后插件才会出现在导航里。', 'success')
        except Exception as e:
            flash(f'还原插件包失败：{e}', 'error')
        return redirect(url_for('admin_backup'))

    # 确定目标库
    pre = fname.split('_备份_')[0]
    if pre == 'business':
        target = app.config['DATABASE']
        kind = '主库'
    else:
        data_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')
        target = os.path.join(data_dir, f'{pre}.db')
        kind = f'插件库({pre})'
    # 恢复前自动保护现场（生成新的保护备份）
    try:
        ok, msg, _ = perform_backup('恢复前保护', only=pre)
    except Exception:
        ok, msg = False, '保护备份失败'
    if not ok:
        flash(f'恢复中止：现场保护备份失败（{msg}）。请先停止系统，手动用备份文件替换 business.db 后重启。', 'error')
        return redirect(url_for('admin_backup'))
    try:
        # v13.0.0：两种恢复方式。老备份（旧版本做的）请用「只恢复数据」，
        # 它只搬业务数据，当前版本的表结构、索引、账号、插件登记、模型配置全部保持不变。
        # v13.0.0.28：默认改为「只恢复数据」。整库覆盖（full）风险高，必须是用户明确点击
        # 「整库覆盖」才执行；请求里没带 mode 时按 data 处理，避免脚本/旧表单误触发整库回退。
        mode = (request.form.get('mode') or 'data').strip().lower()
        if mode == 'data':
            try:
                _fresh = False
                _names = []
                if pre == 'business':
                    _ensure_all_tables()   # 先把懒创建的表建齐，否则备份里同名的数据会被整张跳过
                    # 判断当前是不是"刚装好还没人用"的空库：是的话把备份里的账号也一并搬回来
                    try:
                        _c = sqlite3.connect(target, timeout=30)
                        _names = [r[0] for r in _c.execute('SELECT username FROM users').fetchall()]
                        _fresh = _db_looks_fresh(_c)
                        _c.close()
                    except Exception:
                        _fresh = False
                if pre != 'business':
                    # 先把当前版本的插件表建出来（含 file_center 这类在 __init__/db 中
                    # 建表、不在 routes.py 的插件），否则备份里的同名表会被当成“当前没有”
                    # 整张跳过。建表在搬数据之前，数据才有地方落。
                    _reinit_plugin_schema(pre)
                moved, no_such, defaulted = _restore_data_only(src, target, include_users=_fresh, create_missing=True)
                if pre != 'business':
                    # 搬完后再按当前代码补列/跑迁移，结构始终以当前版本为准
                    _reinit_plugin_schema(pre)
            except Exception as e:
                print(f'[数据恢复] 搬迁失败：{e}')
                raise
            _tip = ''
            if no_such:
                _tip += f'（备份里这 {len(no_such)} 张表当前版本没有，已跳过：{"、".join(no_such)}）'
            if defaulted:
                _more = '…' if len(defaulted) > 8 else ''
                _tip += f'（备份里缺 {len(defaulted)} 个新列，已按当前表定义取默认值：{"、".join(defaulted[:8])}{_more}）'
            log_operation('数据备份', '恢复数据', f'{kind} ← {fname}', session.get('username'))
            if _fresh:
                # 账号跟着搬回来了，当前登录态指向的账号可能已变，清掉会话让人按备份里的账号重登
                session.clear()
                flash(f'✅ 已导入旧数据（表结构保持当前版本）：{fname}。'
                      f'本次搬迁 {len(moved)} 张表：{"、".join(moved) or "无"}。'
                      f'因为这是新装系统，账号也一并从备份导入（{len(_names)} 个），'
                      f'请用「备份时的账号和密码」重新登录（通常是 admin / admin123）。'
                      f'表结构 / 索引 / 插件登记 / 模型配置仍是当前版本，一个都没动。{_tip}', 'warning')
                return redirect(url_for('login'))
            flash(f'✅ 已恢复数据（表结构保持当前版本）：{fname}。'
                  f'本次搬迁 {len(moved)} 张业务表：{"、".join(moved) or "无"}。'
                  f'表结构 / 索引 / 账号 / 插件登记 / 模型配置都未改动，无需重启，也不会被踢下线。{_tip}', 'success')
            return redirect(url_for('admin_backup'))
        # v12.7.10.19：改用 SQLite 在线备份 API 覆盖目标库，不再用“复制文件替换”。
        # 原因：系统运行中数据库文件被进程占用（Windows 上尤其明显），shutil.copy2 会抛 PermissionError，
        # 用户看到的就是“点恢复没反应 / 数据回不来”。在线 backup 走数据库事务写进同一个库，
        # 不替换文件，运行中即可完成并立即生效。
        from pathlib import Path
        try:
            _c0 = sqlite3.connect(target, timeout=30)
            try:
                _c0.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            except Exception:
                pass
            _c0.close()
        except Exception:
            pass
        # immutable=1：备份文件在恢复期间不会被改动，让 SQLite 别在备份文件旁生成
        # -wal / -shm（否则 backups/ 里会多出一堆 .db-shm，按文件名排序时还会把 -shm 当成备份选中）
        _src = sqlite3.connect(Path(os.path.abspath(src)).as_uri() + '?mode=ro&immutable=1', uri=True)
        _dst = sqlite3.connect(target, timeout=60)
        try:
            _src.backup(_dst)
            try:
                _dst.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            except Exception:
                pass
        finally:
            _dst.close()
            _src.close()
        # v13.0.0.26：覆盖完成后不直接删 -wal / -shm。sidecar 文件正在被其他请求的连接使用，
        # 手动 unlink 会让新连接打开时报 "disk I/O error"。WAL 合并统一交给下面的
        # journal_mode 切换 + checkpoint 由 SQLite 自己完成。
        # v13.0.0.26：覆盖后先做一次完整性自检。整库覆盖在极端并发下可能写坏页，
        # 一旦自检不通过就立即用「恢复前保护」备份回滚，绝不把坏库留给用户。
        _chk_ok, _chk_msg = _sqlite_integrity(target)
        if not _chk_ok:
            _prot = _latest_backup(bdir, pre, '保护')
            _rb_err = ''
            if _prot and os.path.exists(_prot):
                try:
                    _s2 = sqlite3.connect(Path(os.path.abspath(_prot)).as_uri() + '?mode=ro&immutable=1', uri=True)
                    _d2 = sqlite3.connect(target, timeout=60)
                    try:
                        _s2.backup(_d2)
                        try:
                            _d2.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                        except Exception:
                            pass
                    finally:
                        _d2.close()
                        _s2.close()
                    _ensure_all_tables()
                    if pre != 'business':
                        _reinit_plugin_schema(pre)
                except Exception as _e:
                    _rb_err = str(_e)
            if _rb_err:
                raise RuntimeError('恢复后数据库自检失败（%s），自动回滚也失败（%s）。'
                                   '请停止系统后用 backups/%s 手动替换后重启。'
                                   % (_chk_msg, _rb_err, os.path.basename(_prot or '')))
            raise RuntimeError('恢复后数据库自检失败（%s），已自动回滚到恢复前的数据（回滚来源：%s）。'
                               '本次恢复未生效，现有数据完好，请换一个备份文件重试。'
                               % (_chk_msg, os.path.basename(_prot or '')))
        # v13.0.0：覆盖完成后立刻补建表结构。老备份里的库结构是旧的，恢复回来可能缺新版本
        # 新增的表（如 ui_prefs），用户不重启就会在界面上看到 "no such table"。
        # 必须放在后面任何 return（含"要求重新登录"那条）之前，否则会被跳过。
        # 整库覆盖会把结构一起退回：覆盖完成后按当前版本补表 + 补列 + 补懒加载表，
        # 否则老库回来会缺表缺列（no such table / no such column）。
        _ensure_all_tables()
        if pre != 'business':
            _reinit_plugin_schema(pre)
        # v13.0.0.26：收尾强制合并 WAL。整库覆盖只写了主数据文件，若有并发连接仍持有
        # 覆盖前的 WAL 帧，它们会在稍后 checkpoint 时把旧数据写回新库，导致「点了恢复但
        # 数据没变」。切到 DELETE 再切回 WAL 会强制所有连接释放并合并 WAL，清掉残留帧。
        for _i in range(3):
            try:
                _cw = sqlite3.connect(target, timeout=15)
                try:
                    _cw.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                    _cw.execute('PRAGMA journal_mode=DELETE')
                    _cw.execute('PRAGMA journal_mode=WAL')
                finally:
                    _cw.close()
                break
            except Exception:
                time.sleep(0.15)
        _chk2_ok, _chk2_msg = _sqlite_integrity(target)
        if not _chk2_ok:
            raise RuntimeError('恢复收尾自检失败（%s）：数据库可能在恢复过程中被并发写入干扰。'
                               '已生成的「恢复前保护」备份可用于再次恢复，请稍后重试。' % _chk2_msg)

        # v12.7.10.11：主库恢复时，若同批次还有插件包快照，一并还原（否则会出现"数据在、插件没了"）
        pack_msg = ''
        if pre == 'business':
            ts2 = fname.split('_备份_')[1].rsplit('.', 1)[0]
            fpack0 = os.path.join(bdir, f'files_备份_{ts2}.zip')
            if os.path.exists(fpack0):
                try:
                    fr, fk = _restore_files_pack(fpack0)
                    pack_msg += f' 同组附件文件补回 {fr} 个（已存在跳过 {fk} 个）。'
                except Exception as e:
                    pack_msg += f' 但附件文件恢复失败：{e}，可单独还原 files_备份_{ts2}.zip。'
            pack = os.path.join(bdir, f'pluginpack_备份_{ts2}.zip')
            if os.path.exists(pack):
                try:
                    n2, pids2, _ = _extract_plugin_pack(pack)
                    if n2:
                        plugin_system.invalidate_openapi_cache()
                        pack_msg = f' 同批次的 {len(pids2)} 个插件包也已还原（{", ".join(pids2)}）。'
                except Exception as e:
                    pack_msg = f' 但插件包还原失败：{e}，可单独对 pluginpack_备份_{ts2}.zip 点还原。'
        log_operation('数据备份', '恢复', f'{kind} ← {fname}', session.get('username'))
        # v13.0.0.27：主库整库恢复后统一强制所有人重新登录。
        # 整库覆盖把 user_sessions 一起退回备份时刻：备份里还活着的旧 token 会重新生效，
        # 而备份之后才登录的人持有的 token 已经不存在。两种情况都会让"谁是谁"错位，
        # 所以不看当前 token 在不在，直接把会话表清空——所有人用备份里的账号重新登录一次，
        # 身份与权限一定和恢复后的数据一致。
        if pre == 'business':
            try:
                _cs = sqlite3.connect(target, timeout=15)
                _cs.execute('DELETE FROM user_sessions')
                try:
                    _cs.execute('DELETE FROM user_sessions_dev')
                except Exception:
                    pass
                _cs.commit()
                _cs.close()
            except Exception:
                pass
            # 光清空会话表还不够：老 cookie 进来时会被"认领"成新会话继续用。
            # 世代号 +1 才能让所有旧 cookie 在下一次请求时被判定失效。
            _bump_session_epoch()
            session.clear()
            flash('主库已恢复（数据已覆盖成功）。为安全起见，所有在线账号已统一退出，请重新登录——'
                  '账号用备份里的（例如 admin / admin123）。登录后可继续恢复插件库和插件包。', 'warning')
            return redirect(url_for('login'))
        _need_restart = ' 插件包代码已同步，建议重启一次（停止.bat → 启动.bat）让插件界面完全刷新。' if pack_msg else ' 数据已即时生效，无需重启。'
        flash(f'✅ 已从备份恢复{kind}：{fname}，数据已立即生效（无需停止服务）。'
              f'恢复前当前数据已另存保护备份。{pack_msg}{_need_restart}', 'success')
    except OSError as e:
        flash(f'恢复{kind}失败（{e}）：可能系统正在占用数据库文件。'
              f'请先停止系统，再点恢复；或手动把 backups/{fname} 复制替换 business.db（插件库对应 data/{pre}.db）后重启。', 'error')
    except Exception as e:
        flash(f'恢复失败：{e}（不影响现有数据，现场保护备份已生成）', 'error')
    return redirect(url_for('admin_backup'))


@app.route('/admin/backup/download-group/<ts>')
def admin_backup_download_group(ts):
    """v13.0.0.11：把一整套备份（同一时间戳的主库 + 各插件库 + 插件包）打包成一个 zip 下载，
    内含 manifest.json（版本、时间、每个文件的库归属/大小/SHA256），便于归档和校验。"""
    if not _require_admin():
        flash('无权限', 'error')
        return redirect(url_for('index'))
    import re as _re
    import zipfile
    import hashlib
    import tempfile
    from flask import after_this_request
    if not _re.fullmatch(r'\d{8}_\d{6}', ts or ''):
        flash('备份组参数无效', 'error')
        return redirect(url_for('admin_backup'))
    bdir = _backup_dir()
    if not os.path.isdir(bdir):
        flash('备份目录不存在', 'error')
        return redirect(url_for('admin_backup'))
    pat = _re.compile(r'^(.+?)_备份_%s\.(db|zip)$' % _re.escape(ts))
    picked = []
    for f in sorted(os.listdir(bdir)):
        m = pat.match(f)
        if not m:
            continue
        fp = os.path.join(bdir, f)
        try:
            if os.path.getsize(fp) <= 0:
                continue
        except OSError:
            continue
        pre, ext = m.group(1), m.group(2)
        picked.append((f, fp, pre, ext))
    if not picked:
        flash('该备份组已经没有可下载的文件', 'error')
        return redirect(url_for('admin_backup'))

    out = tempfile.NamedTemporaryFile(suffix='.zip', prefix='bkgroup_', delete=False)
    out.close()
    manifest = {'app_version': APP_VERSION, 'group_ts': ts,
                'generated_at': time.strftime('%Y-%m-%d %H:%M:%S'), 'files': []}
    try:
        with zipfile.ZipFile(out.name, 'w', zipfile.ZIP_DEFLATED) as z:
            for f, fp, pre, ext in picked:
                if ext == 'zip':
                    lib = 'pluginpack'
                elif pre == 'business':
                    lib = 'business'
                else:
                    lib = 'plugin:%s' % pre
                data = open(fp, 'rb').read()
                z.writestr(f, data, zipfile.ZIP_DEFLATED)
                manifest['files'].append({
                    'name': f, 'library': lib, 'size': len(data),
                    'sha256': hashlib.sha256(data).hexdigest()})
                if ext == 'zip':
                    manifest['pluginpack'] = f
                elif lib == 'business':
                    manifest['main'] = f
                else:
                    manifest.setdefault('plugins', []).append(pre)
            manifest['scope'] = '一次完整备份：主库 + 全部插件库 + 插件包快照'
            z.writestr('manifest.json', json.dumps(manifest, ensure_ascii=False, indent=2))
    except Exception as e:
        try:
            os.remove(out.name)
        except Exception:
            pass
        flash(f'打包备份组失败：{e}', 'error')
        return redirect(url_for('admin_backup'))

    log_operation('数据备份', '整组下载', '备份组 %s（%d 个文件）' % (ts, len(picked)),
                  session.get('username'))

    @after_this_request
    def _cleanup(resp):
        try:
            os.remove(out.name)
        except Exception:
            pass
        return resp
    return send_file(out.name, as_attachment=True,
                     download_name='business-backup-group-%s.zip' % ts,
                     mimetype='application/zip')


@app.route('/admin/backup/restore-group', methods=['POST'])
def admin_backup_restore_group():
    """v13.0.0.11：整组恢复（一次恢复一套备份里的全部数据库）。
    仍然走「只恢复数据」：只搬业务数据，当前版本的表结构/账号体系/插件登记不动。
    插件包代码不在此覆盖（避免用旧代码盖掉新版本），需要回退插件代码请到单库高级操作里单独还原。"""
    if _RESTORE_GATE.is_set():
        flash('已有恢复任务正在进行，请稍候再试。', 'warning')
        return redirect(url_for('admin_backup'))
    with _RESTORE_LOCK:
        _RESTORE_GATE.set()
        try:
            time.sleep(0.5)
            return _admin_restore_group_body()
        finally:
            _RESTORE_GATE.clear()


def _admin_restore_group_body():
    if not _require_admin():
        flash('无权限', 'error')
        return redirect(url_for('index'))
    import re as _re
    ts = (request.form.get('group_ts') or '').strip()
    if not _re.fullmatch(r'\d{8}_\d{6}', ts or ''):
        flash('备份组参数无效', 'error')
        return redirect(url_for('admin_backup'))
    bdir = _backup_dir()
    pat = _re.compile(r'^(.+?)_备份_%s\.db$' % _re.escape(ts))
    entries = []
    for f in sorted(os.listdir(bdir)):
        m = pat.match(f)
        if m:
            entries.append((m.group(1), os.path.join(bdir, f), f))
    if not entries:
        flash('该备份组里没有可恢复的数据库文件', 'error')
        return redirect(url_for('admin_backup'))
    # v17.9.21.0：备份组可能只含“本次有变化的库”，其它未变化的库不在组里。
    # 同版本回滚时这些库保留现状是合理的；但跨版本迁移时，未包含的插件数据不会跟过来。
    # 这里明确提示，避免“恢复成功”被误认为“全部数据都迁过来了”。
    try:
        _data_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')
        _cur_plugins = sorted(
            f[:-3] for f in os.listdir(_data_dir)
            if f.endswith('.db') and os.path.getsize(os.path.join(_data_dir, f)) > 0
        )
        _grp_plugins = sorted(e[0] for e in entries if e[0] != 'business')
        _missing = [p for p in _cur_plugins if p not in _grp_plugins]
        if _missing:
            flash('注意：该备份组只含 %d 个插件库（%s），未包含 %s。'
                  '同版本回滚时未包含的库会保留当前数据；如果是跨版本迁移，请改用完整备份组，'
                  '否则这些插件的历史数据不会跟到新版本。'
                  % (len(_grp_plugins), '、'.join(_grp_plugins) or '无', '、'.join(_missing)),
                  'warning')
    except Exception:
        pass
    # v17.9.18.5：空插件组防误恢复。全新安装生成的启动备份，主库有平台种子数据、
    # 插件库却全是 0 行；若当前插件库已有业务数据，整组恢复会把需求/版本/测试/资料清空。
    plugin_entries = [e for e in entries if e[0] != 'business']
    src_plugin_rows = sum(max(0, _db_rowcount(e[1])) for e in plugin_entries)
    cur_plugin_rows = _plugin_rows_total()
    if plugin_entries and src_plugin_rows == 0 and cur_plugin_rows > 0:
        flash('已阻止整组恢复：备份组 %s 的插件库全部是 0 行（初始化空库），'
              '当前插件库还有 %d 行业务数据。继续恢复会把需求、版本、部门测试和资料中心清空。'
              '请选择带业务数据的备份组；如果只想恢复主库账号/配置，请用该组主库的单库「只恢复数据」。'
              % (ts, cur_plugin_rows), 'error')
        return redirect(url_for('admin_backup'))
    # 先恢复插件库、最后恢复主库：主库恢复会替换会话表把当前登录踢掉，
    # 放最后才能保证前面几个库在同一请求里顺利恢复完。
    entries.sort(key=lambda e: (0 if e[0] != 'business' else 1))

    # 跨版本兼容：老版本可能带当前版本已卸载/未安装的插件库（如 v13.0.0.0 的 version_plan_lt），
    # 这类库不恢复——否则会在 data/ 下留一个没有任何插件认领的孤儿库。跳过并明确提示。
    known = {'business'}
    try:
        _kc = sqlite3.connect(app.config['DATABASE'], timeout=10)
        for (_pid,) in _kc.execute('SELECT id FROM plugin_registry').fetchall():
            known.add(_pid)
        _kc.close()
    except Exception:
        pass
    skipped = []

    rows = []
    for pre, src, fname in entries:
        if pre not in known:
            skipped.append('%s（%s）' % (pre, fname))
            continue
        if pre == 'business':
            target = app.config['DATABASE']
            kind = '主库'
        else:
            target = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', '%s.db' % pre)
            kind = '插件库(%s)' % pre
        before = _db_rowcount(target)
        try:
            ok, msg, _ = perform_backup('恢复前保护', only=pre)
        except Exception as e:
            ok, msg = False, str(e)
        if not ok:
            flash('整组恢复已中止：恢复 %s 前生成保护备份失败（%s）。'
                  '已恢复的库：%s。未恢复的库仍保持原样，可稍后重试或先停止系统再恢复。'
                  % (kind, msg, '、'.join(r['kind'] for r in rows) or '无'), 'error')
            return redirect(url_for('admin_backup'))
        try:
            fresh = False
            if pre == 'business':
                _ensure_all_tables()
                try:
                    _c = sqlite3.connect(target, timeout=30)
                    _names = [r[0] for r in _c.execute('SELECT username FROM users').fetchall()]
                    fresh = _db_looks_fresh(_c)
                    _c.close()
                except Exception:
                    fresh = False
                moved, no_such, defaulted = _restore_data_only(src, target, include_users=fresh)
            else:
                # v17.9.13.1：整组恢复和单库恢复一样，必须先把当前版本的插件表建齐再搬数据。
                # 插件库是懒创建的（dept_testing/version_plan 在没人打开页面前可能只有空文件），
                # 直接 _restore_data_only 会把备份里的同名表当成“当前库没有”整张跳过，
                # 然后再补建空表，用户看到的就是“恢复成功但插件数据全没了”。
                _reinit_plugin_schema(pre)
                moved, no_such, defaulted = _restore_data_only(
                    src, target, include_users=False, create_missing=True)
                _reinit_plugin_schema(pre)
        except Exception as e:
            flash('整组恢复已中止：恢复 %s 失败（%s）。已恢复的库：%s。'
                  '失败原因可查看服务日志，当前库已由保护备份留档，可回退。'
                  % (kind, e, '、'.join(r['kind'] for r in rows) or '无'), 'error')
            return redirect(url_for('admin_backup'))
        after = _db_rowcount(target)
        rows.append({'kind': kind, 'file': fname, 'before': before, 'after': after,
                     'tables': len(moved), 'fresh': fresh, 'skipped': len(no_such)})

    # v13.0.0.34：同组附件文件一起恢复（只补缺失，不覆盖已有文件）
    files_msg = ''
    files_note = ''
    fpack = os.path.join(bdir, f'files_备份_{ts}.zip')
    if os.path.exists(fpack):
        try:
            _fr, _fk = _restore_files_pack(fpack)
            files_msg = f'附件文件补回 {_fr} 个（已存在跳过 {_fk} 个）。'
            if _fk and not _fr:
                files_note = '同组附件文件都已存在，未覆盖当前版本。'
        except Exception as e:
            files_msg = ''
            files_note = f'附件文件包恢复失败：{e}，可单独还原 files_备份_{ts}.zip。'
    elif entries:
        files_note = ('这一组备份里没有附件文件包（旧版本生成的备份不含上传文件），'
                      '任务附件需要单独复制 app/plugins/*/uploads/ 与 app/data/*_uploads/。')

    if not rows:
        flash('该备份组里没有可恢复的库：%s。这些库属于当前版本未安装的插件，'
              '文件仍保留在 backups/ 中，安装对应插件后再单独恢复即可。'
              % ('、'.join(skipped),), 'warning')
        return redirect(url_for('admin_backup'))

    try:
        log_operation('数据备份', '整组恢复',
                      '备份组 %s（%d 个库：%s%s）' % (ts, len(rows), '、'.join(r['kind'] for r in rows),
                                                  ('；跳过 ' + '、'.join(skipped)) if skipped else ''),
                      session.get('username'))
    except Exception:
        pass

    _fresh_any = any(r['fresh'] for r in rows)
    _detail = '；'.join('%s %s → %s' % (r['kind'], r['before'], r['after']) for r in rows)
    _skip_note = ('已跳过（当前版本未安装该插件，文件仍保留）：%s。' % '、'.join(skipped)) if skipped else ''
    if _fresh_any:
        session.clear()
        flash('✅ 已整组恢复（%s）：%s。共恢复 %d 个库，表结构仍是当前版本。%s%s%s'
              '这是新装系统，账号也随主库一起导入，请用「备份时的账号和密码」重新登录（通常是 admin / admin123）。'
              % (ts, _detail, len(rows), _skip_note, files_msg, files_note), 'warning')
        return redirect(url_for('login'))
    # v13.0.0.32：整组恢复走的也是「只恢复数据」——user_sessions 不搬，登录态本不该失效。
    # 旧代码在这里无条件 session.clear() + 跳登录页，于是一次纯数据恢复也会把人踢下线，
    # 与页面上「不会把你踢下线」的说明矛盾。
    flash('✅ 已整组恢复（%s）：%s。共 %d 个库，全部按「只恢复数据」处理，'
          '表结构 / 插件登记 / 模型配置未被回退；插件代码未改动。%s%s%s'
          '账号与会话未改动，当前登录仍然有效，无需重新登录。'
          % (ts, _detail, len(rows), _skip_note, files_msg, files_note), 'success')
    return redirect(url_for('admin_backup'))


@app.route('/admin/backup/delete', methods=['POST'])
def admin_backup_delete():
    """v12.7.10.11 删除单个备份文件（只删 backups/ 里的副本，不动正在使用的数据）"""
    if not _require_admin():
        flash('无权限', 'error')
        return redirect(url_for('admin_backup'))
    import re
    fname = (request.form.get('backup_file') or '').strip()
    if (not fname.endswith(('.db', '.zip'))
            or ('_备份_' not in fname and '_保护_' not in fname)
            or '/' in fname or '\\' in fname
            or not re.fullmatch(r'[\w\u4e00-\u9fff\-_]+\.(db|zip)', fname)):
        flash('请选择要删除的备份文件', 'error')
        return redirect(url_for('admin_backup'))
    fp = os.path.join(_backup_dir(), fname)
    if not os.path.exists(fp):
        flash('备份文件不存在（可能已被清理）', 'error')
        return redirect(url_for('admin_backup'))
    try:
        size = os.path.getsize(fp)
        os.remove(fp)
        log_operation('数据备份', '删除备份', f'{fname}（{size} 字节）', session.get('username'))
        flash(f'🗑 已删除备份：{fname}（{size / 1024:.1f} KB）。仅删除备份副本，正在使用的数据不受影响。', 'success')
    except Exception as e:
        flash(f'删除失败：{e}', 'error')
    return redirect(url_for('admin_backup'))


@app.route('/admin/backup/upload', methods=['POST'])
def admin_backup_upload():
    """导入外部备份文件（v12.7.10 跨版本迁移恢复用）：
    换新版本后，旧版备份在旧目录/本地，新版 backups/ 是空的——
    上传旧版备份 .db 到 backups/ → 即可在恢复列表一键恢复到新版。
    校验：文件名符合备份规范（business_备份_*.db / <插件id>_备份_*.db）、
    大小 ≤ 512MB、且是有效 SQLite 库。"""
    if not _require_admin():
        flash('无权限', 'error')
        return redirect(url_for('admin_backup'))
    import re
    f = request.files.get('backup_file')
    if not f or not getattr(f, 'filename', None):
        flash('请先选择要导入的备份文件', 'error')
        return redirect(url_for('admin_backup'))
    fname = (f.filename or '').strip()
    # v17.9.8.1：允许上传旧版「整组备份」zip（文件名 business-backup-group-*.zip，
    # 内含主库 + 各插件库 + manifest.json）。以前只认 xxx_备份_时间.db，
    # 旧版导出的整组 zip 会被直接拒绝，跨版本继承只能手工拷文件，谈不上便捷。
    # zip 一律先落盘再按内容判断类型，不再用文件名卡死。
    if (not fname.endswith(('.db', '.zip'))
            or '/' in fname or '\\' in fname
            or not re.fullmatch(r'[\w\u4e00-\u9fff\-_\.]+\.(db|zip)', fname)):
        flash('文件名不符合备份规范（应为 xxx_备份_时间.db 或备份 zip），已拒绝导入', 'error')
        return redirect(url_for('admin_backup'))
    if fname.endswith('.db'):
        if '_备份_' not in fname:
            flash('数据库备份文件名不符合规范（应为 xxx_备份_时间.db），已拒绝导入', 'error')
            return redirect(url_for('admin_backup'))
        pre = fname.split('_备份_')[0]
        if pre != 'business' and not re.fullmatch(r'[a-z0-9_]{2,64}', pre):
            flash('备份前缀无法识别（只支持 business 或插件库名），已拒绝导入', 'error')
            return redirect(url_for('admin_backup'))
    bdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'backups')
    os.makedirs(bdir, exist_ok=True)
    dst = os.path.join(bdir, fname)
    if fname.endswith('.zip'):
        # v13.0.0.34：附件文件包可能比库大得多，zip 走磁盘流式落盘，不再整包读进内存。
        # v17.9.16.6：兼容用户把整组备份解压后再用 Windows「压缩文件夹」重新打包，
        # manifest.json 和备份库不一定在 zip 根目录；不再要求顶层目录结构，按文件名识别。
        ZIP_MAX = 2048 * 1024 * 1024
        tmp = os.path.join(bdir, '.import_%s.tmp' % os.urandom(6).hex())
        try:
            f.save(tmp)
        except Exception as e:
            try:
                os.remove(tmp)
            except Exception:
                pass
            flash('备份文件保存失败：%s' % e, 'error')
            return redirect(url_for('admin_backup'))
        try:
            if os.path.getsize(tmp) <= 0:
                os.remove(tmp)
                flash('上传的压缩包是空文件，请重新选择', 'error')
                return redirect(url_for('admin_backup'))
            if os.path.getsize(tmp) > ZIP_MAX:
                os.remove(tmp)
                flash('压缩包超过 2GB 上限，已拒绝导入', 'error')
                return redirect(url_for('admin_backup'))
            import zipfile
            if not zipfile.is_zipfile(tmp):
                os.remove(tmp)
                flash('文件不是有效的 zip 压缩包（可能已损坏或没有上传完整），已拒绝导入', 'error')
                return redirect(url_for('admin_backup'))
            if re.fullmatch(r'(pluginpack|files)_备份_\d{8}_\d{6}\.zip', fname):
                os.replace(tmp, dst)
                if fname.startswith('pluginpack_'):
                    flash('✅ 已导入插件包：%s，仅作代码留档，不参与数据恢复。' % fname, 'success')
                else:
                    flash('✅ 已导入附件文件包：%s，整组恢复时可用来补齐缺失附件。' % fname, 'success')
                return redirect(url_for('admin_backup'))
            with zipfile.ZipFile(tmp) as z:
                names = [n.replace('\\', '/') for n in z.namelist()]
                bases = {n.rsplit('/', 1)[-1]: n for n in names if n and not n.endswith('/')}
                man = {}
                man_name = bases.get('manifest.json')
                if man_name:
                    try:
                        man = json.loads(z.read(man_name).decode('utf-8'))
                    except Exception:
                        man = {}
                db_names, pack_names, attachment_names = [], [], []
                seen = set()
                for n in names:
                    if not n or n.endswith('/'):
                        continue
                    base = n.rsplit('/', 1)[-1]
                    if base in seen:
                        continue
                    if re.fullmatch(r'[\w\u4e00-\u9fff\-_]+_备份_\d{8}_\d{6}\.db', base):
                        data = z.read(n)
                        if len(data) < 16 or data[:16] != b'SQLite format 3\x00':
                            raise ValueError('%s 不是有效 SQLite 数据库' % base)
                        with open(os.path.join(bdir, base), 'wb') as wf:
                            wf.write(data)
                        db_names.append(base)
                        seen.add(base)
                    elif re.fullmatch(r'(pluginpack|files)_备份_\d{8}_\d{6}\.zip', base):
                        with open(os.path.join(bdir, base), 'wb') as wf:
                            wf.write(z.read(n))
                        if base.startswith('pluginpack_'):
                            pack_names.append(base)
                        else:
                            attachment_names.append(base)
                        seen.add(base)
                if db_names:
                    # Windows 上 ZipFile 仍持有 tmp 句柄，先关闭再删除；
                    # 否则会报 WinError 32（另一个程序正在使用此文件），Linux 下不会暴露。
                    z.close()
                    os.remove(tmp)
                    _ver = (man.get('app_version') or '未知版本') if isinstance(man, dict) else '未知版本'
                    _ts = (man.get('group_ts') or '') if isinstance(man, dict) else ''
                    _extra = ''
                    if pack_names or attachment_names:
                        _extra = '；另导入插件包/附件包 %d 个（仅留档，不参与整组恢复）' % (len(pack_names) + len(attachment_names))
                    flash('✅ 已导入整组备份：旧版本 %s，共 %d 个数据库%s。'
                          '已展开到下方「备份组」，请对时间戳 %s 点「整组恢复」，'
                          '系统会按「只恢复数据」处理，表结构保持当前版本。'
                          % (_ver, len(db_names), _extra,
                             _ts or '对应组'), 'success')
                    return redirect(url_for('admin_backup'))
                if pack_names or attachment_names:
                    z.close()
                    os.remove(tmp)
                    flash('✅ 已导入%s。插件包/附件包只作留档，不参与整组恢复；'
                          '要恢复业务数据，请再导入同组的 *_备份_*.db 或整组 zip。'
                          % '、'.join(pack_names + attachment_names), 'success')
                    return redirect(url_for('admin_backup'))
                if any(n.startswith('plugins/') or n.startswith('uploads/') for n in names):
                    z.close()
                    os.replace(tmp, dst)
                    flash('✅ 已导入附件/插件文件包：%s。该包只参与文件补齐，不用于数据库恢复。' % fname, 'success')
                    return redirect(url_for('admin_backup'))
            z.close()
            os.remove(tmp)
            flash('压缩包里没有找到 manifest.json、*_备份_*.db、pluginpack_备份_*.zip 或 plugins/、uploads/ 目录，'
                  '不是本系统的备份包。请选择「整组下载 zip」得到的那一个文件，不要选解压后的数据库。', 'error')
            return redirect(url_for('admin_backup'))
        except ValueError as e:
            try:
                os.remove(tmp)
            except Exception:
                pass
            flash('备份包内容校验失败：%s，已拒绝导入' % e, 'error')
            return redirect(url_for('admin_backup'))
        except Exception as e:
            try:
                os.remove(tmp)
            except Exception:
                pass
            flash('压缩包处理失败：%s，已拒绝导入。请重新下载「整组下载 zip」后再导入。' % e, 'error')
            return redirect(url_for('admin_backup'))
    else:
        MAX = 512 * 1024 * 1024  # 512MB 上限
        data = f.read(MAX + 1)
        if len(data) > MAX:
            flash('数据库备份超过 512MB 上限，已拒绝导入', 'error')
            return redirect(url_for('admin_backup'))
        if len(data) < 16 or data[:16] != b'SQLite format 3\x00':
            flash('文件不是有效的 SQLite 数据库备份，已拒绝导入', 'error')
            return redirect(url_for('admin_backup'))
        try:
            with open(dst, 'wb') as out:
                out.write(data)
        except Exception as e:
            flash(f'导入失败：{e}', 'error')
            return redirect(url_for('admin_backup'))
    flash(f'✅ 已导入备份文件：{fname}。现在可在下方列表选择它进行「恢复」。', 'success')
    return redirect(url_for('admin_backup'))

# ============================================================
# 插件中心：浏览与订阅业务插件
# ============================================================
@app.route('/plugins')
def plugin_center():
    db = get_db()
    user_id = session.get('user_id')
    subscribed = plugin_system.get_user_plugin_ids(user_id)
    plugins = db.execute('SELECT * FROM plugin_registry ORDER BY core DESC, id').fetchall()
    return render_template('plugin_center.html', plugins=plugins, subscribed=subscribed)

@app.route('/plugins/toggle/<plugin_id>', methods=['POST'])
def plugin_toggle(plugin_id):
    user_id = session.get('user_id')
    ok, msg = plugin_system.toggle_plugin(user_id, plugin_id)
    if not ok:
        flash(msg, 'error')
    else:
        flash(msg, 'success')
    return redirect(url_for('plugin_center'))


# ============================================================
# 个人中心（核心插件）：用户信息 + 我的订阅
# ============================================================
@app.route('/profile')
def profile():
    db = get_db()
    user_id = session.get('user_id')
    # v10.5.0：订阅机制下线，个人中心改为展示账号信息 + 常用功能（WBS）
    user_info = db.execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone()
    todo_count = 0
    # v13.0.0.13：原查询用的 assignee_id 在 tasks 表里并不存在，异常被静默吞掉，
    # 这里始终显示 0。改为按 username 走跨插件待办契约，口径与工作台一致。
    try:
        todo_count = sum(len(g['items']) for g in
                         plugin_system.collect_my_todos(db, session.get('username', '')))
    except Exception:
        todo_count = 0
    # 可用功能 = 核心 + WBS（所有登录用户）
    my_plugins = [p for p in plugin_system.PLUGINS if p['core'] or p['id'] == 'wbs']
    return render_template('profile.html',
                           user_info=user_info,
                           todo_count=todo_count,
                           my_plugins=my_plugins)

@app.route('/profile/change_password', methods=['POST'])
def profile_change_password():
    """普通用户自行修改密码：校验旧密码 + 新密码确认"""
    db = get_db()
    user_id = session.get('user_id')
    user = db.execute('SELECT * FROM users WHERE id=?', (user_id,)).fetchone()
    if not user:
        flash('用户不存在', 'error')
        return redirect(url_for('login'))
    old_pwd = request.form.get('old_password', '')
    new_pwd = request.form.get('new_password', '')
    confirm_pwd = request.form.get('confirm_password', '')
    # v12.2.0 密码哈希校验（兼容存量明文迁移后的哈希）
    if not _is_hashed(user['password']):
        if old_pwd != user['password']:
            flash('原密码错误', 'error')
            return redirect(url_for('profile'))
    elif not check_password_hash(user['password'], old_pwd):
        flash('原密码错误', 'error')
        return redirect(url_for('profile'))
    if len(new_pwd) < 4:
        flash('新密码至少4位', 'error')
        return redirect(url_for('profile'))
    if new_pwd != confirm_pwd:
        flash('两次输入的新密码不一致', 'error')
        return redirect(url_for('profile'))
    if new_pwd == old_pwd:
        flash('新密码不能与原密码相同', 'error')
        return redirect(url_for('profile'))
    db.execute('UPDATE users SET password=? WHERE id=?', (generate_password_hash(new_pwd), user_id))
    db.commit()
    log_operation('个人中心', '修改密码', f'账号 {user["username"]} 修改了登录密码', user['username'])
    flash('密码修改成功，请牢记新密码', 'success')
    return redirect(url_for('profile'))

# ============================================================
# 角色权限管理
# ============================================================
# 权限定义：每个角色可以访问的模块（endpoint前缀）和操作权限
ROLE_PERMISSIONS = {
    'admin': {
        'name': '管理组',
        'modules': ['all'],  # 所有模块
        'readonly_modules': [],  # 没有只读模块
    },
    'product': {
        'name': '产品组',
        'modules': ['all'],  # 所有模块可见
        'readonly_modules': ['quality', 'delivery', 'ext.delivery_plan',
                            'ext.revenue', 'executive', 'ext.test_case',
                            'ext.test_execution', 'ext.ticket', 'ext.feedback',
                            'ext.device', 'ext.ota'],
    },
    'dev_test': {
        'name': '研发测试组',
        'modules': ['all'],  # 所有模块可见
        'readonly_modules': ['requirement', 'version', 'schedule', 'executive',
                            'quality', 'delivery', 'ext.delivery_plan', 'ext.revenue',
                            'ext.contract', 'ext.tech_spec', 'ext.ticket',
                            'ext.feedback', 'ext.device', 'ext.ota', 'planning'],
    },
    'quality': {
        'name': '质量组',
        'modules': ['all'],  # 所有模块可见
        'readonly_modules': ['requirement', 'version', 'production', 'delivery',
                            'executive', 'schedule', 'ext.contract', 'ext.tech_spec',
                            'ext.ticket', 'ext.feedback', 'ext.device', 'ext.ota',
                            'ext.delivery_plan', 'ext.revenue', 'planning',
                            'ext.resource'],
    },
    'delivery': {
        'name': '交付服务组',
        'modules': ['all'],  # 所有模块可见
        'readonly_modules': ['requirement', 'version', 'quality', 'executive',
                            'production', 'schedule', 'bug', 'ext.test_case',
                            'ext.test_execution', 'ext.resource', 'ext.tech_spec',
                            'planning'],
    },
}

def get_current_role():
    """获取当前用户角色"""
    return session.get('user_role', 'admin')

def _normalize_module(name):
    """规范化模块名，去掉ext.前缀"""
    if name.startswith('ext.'):
        return name[4:]
    return name

def has_module_access(module_prefix):
    """【权限放开】v8.5.0 起所有登录用户均可访问所有模块"""
    return True
    # 保留原逻辑供审计参考：
    role = get_current_role()
    perms = ROLE_PERMISSIONS.get(role, ROLE_PERMISSIONS['admin'])
    if 'all' in perms['modules']:
        return True
    # 规范化模块名，去掉ext.前缀
    module_prefix = _normalize_module(module_prefix)
    # 检查模块前缀是否匹配
    for allowed in perms['modules']:
        allowed = _normalize_module(allowed)
        if module_prefix.startswith(allowed) or allowed.startswith(module_prefix):
            return True
    return False

def is_readonly_module(module_prefix):
    """【权限放开】v8.5.0 起取消只读限制"""
    return False

def can_write(module_prefix):
    """检查当前角色是否对指定模块有写权限"""
    return has_module_access(module_prefix) and not is_readonly_module(module_prefix)


# ============================================================
# v10.3.2 阶段2 权限统一：WBS式两级权限（管理员+普通用户）
# 通用规则：普通用户可改自己创建记录的业务字段；状态类字段变更需提交审批（统一审批表）
# WBS 插件保持自身审批流程，不走此表
# ============================================================
def is_admin():
    """当前用户是否为管理员（统一走 perms，兼容 user_role/role 两种登录态）"""
    return perms.is_admin()


def submit_status_change(plugin_id, record_type, record_id, new_status, payload_extra=None):
    """状态类变更统一入口（v10.3.6 暂下线审批：所有角色直接生效）

    原审批流程：普通用户写入 approval_requests 待管理员审批；
    用户反馈统一审批中心未关联使用，暂恢复直接变更模式。
    审批相关代码（plugin_system.submit_approval / approval_center / approval_review）
    均保留，日后要恢复审批只需改回本函数即可。
    """
    return 'direct', None


@app.context_processor
def inject_permissions():
    """向模板注入权限相关变量"""
    lock_pending = 0
    if session.get('user_role') == 'platform_admin':
        try:
            lock_pending = lock_service.pending_count()
        except Exception:
            lock_pending = 0
    return {
        'current_role': get_current_role(),
        'role_name': ROLE_PERMISSIONS.get(get_current_role(), {}).get('name', '未知'),
        'has_module_access': has_module_access,
        'is_readonly_module': is_readonly_module,
        'can_write': can_write,
        'lock_pending_count': lock_pending,
    }

# ============================================================
# 数据库工具
# ============================================================
def get_db():
    if _RESTORE_GATE.is_set():
        # v13.0.0：正在整库恢复，等它完成（最多 10 秒）再读库
        _t0 = time.time()
        while _RESTORE_GATE.is_set() and time.time() - _t0 < 10:
            time.sleep(0.05)
    if 'db' not in g:
        # v12.2.0 并发加固：WAL 模式（读写不互相阻塞）+ busy_timeout（写锁等待）+ 连接超时
        # v12.5.28 性能修复：WAL 已持久化在数据库文件头，无需每请求重设；
        # PRAGMA journal_mode=WAL 每次执行需独占写锁，高并发下全部请求排队抢锁（100并发 P50≈26s→修复后大幅改善）
        # v13.0.0.26：恢复/备份切换瞬间 SQLite 可能短暂返回 disk I/O error（sidecar 正在重建）。
        # 这类错误是瞬态的，重试几次即可，不能让用户看到 500。
        conn = None
        for _try in range(8):
            try:
                conn = sqlite3.connect(app.config['DATABASE'], timeout=5.0)
                conn.row_factory = sqlite3.Row
                conn.execute('PRAGMA foreign_keys = ON')
                conn.execute('PRAGMA busy_timeout = 5000')
                # v12.5.28 性能修复：WAL 模式下 synchronous=NORMAL 为官方推荐（崩溃不损坏库，
                # 仅可能丢失最近未 checkpoint 事务），提交无需每次 fsync，写吞吐显著提升
                conn.execute('PRAGMA synchronous = NORMAL')
                g.db = conn
                break
            except sqlite3.OperationalError:
                try:
                    if conn is not None:
                        conn.close()
                except Exception:
                    pass
                conn = None
                if _try == 7:
                    raise
                time.sleep(0.25)
    return g.db

@app.teardown_appcontext
def close_db(exception):
    db = g.pop('db', None)
    if db is not None:
        db.close()
    # v13.0.0.6：插件独立库连接同样在请求结束后关闭，避免恢复/备份时残留打开句柄造成 WAL I/O 冲突
    for key in [k for k in list(getattr(g, '__dict__', {}).keys()) if k.startswith('pdb_')]:
        pdb_conn = g.pop(key, None)
        if pdb_conn is not None:
            try:
                pdb_conn.close()
            except Exception:
                pass
    # v17.9.8.0：get_plugin_db() 直接返回的连接统一兜底关闭，避免并发下句柄泄漏
    for pdb_conn in list(getattr(g, '_plugin_db_conns', []) or []):
        try:
            pdb_conn.close()
        except Exception:
            pass
    try:
        g._plugin_db_conns = []
    except Exception:
        pass
    for any_conn in list(getattr(g, '_all_db_conns', []) or []):
        try:
            any_conn.close()
        except Exception:
            pass
    try:
        g._all_db_conns = []
    except Exception:
        pass

def init_db():
    """初始化数据库表结构（从schema.sql读取）"""
    schema_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'schema.sql')
    db = sqlite3.connect(app.config['DATABASE'])
    with open(schema_path, 'r', encoding='utf-8') as f:
        db.executescript(f.read())
    # v12.7.2 性能优化：高频查询索引（CREATE INDEX IF NOT EXISTS 幂等）
    db.executescript("""
        CREATE INDEX IF NOT EXISTS idx_wbs_tasks_project ON wbs_tasks(project_id);
        CREATE INDEX IF NOT EXISTS idx_wbs_tasks_status ON wbs_tasks(status);
        CREATE INDEX IF NOT EXISTS idx_wbs_tasks_planend ON wbs_tasks(plan_end);
        CREATE INDEX IF NOT EXISTS idx_wbs_tasks_parent ON wbs_tasks(parent_id);
        CREATE INDEX IF NOT EXISTS idx_oplogs_created ON operation_logs(created_at);
        CREATE INDEX IF NOT EXISTS idx_oplogs_operator ON operation_logs(operator);
        CREATE INDEX IF NOT EXISTS idx_users_username ON users(username);
        CREATE INDEX IF NOT EXISTS idx_users_role ON users(role);
    """)
    # 首次运行（users 为空）：写入默认账号，保证解压即用
    # 仅管理员 admin/admin123；其他账号由管理员在用户管理里创建。
    if db.execute('SELECT COUNT(*) FROM users').fetchone()[0] == 0:
        db.executescript("""
            INSERT INTO users (username, password, display_name, role, is_active)
            VALUES ('admin','admin123','系统管理员','admin',1);
        """)
    db.commit()

def _ensure_schema_tables(db_path=None):
    """v13.0.0：幂等补建全部表结构（schema.sql 里全是 CREATE TABLE IF NOT EXISTS）。
    为什么需要：整库"恢复"只是把数据覆盖回来，老备份里的库结构也一并回退了。
    若那之后新版本加了表（例如 v12.7.10.10 的 ui_prefs），恢复完就会缺表，
    用户点功能看到的是 "no such table"，必须重启才能好。这里恢复成功即补建。"""
    path = db_path or app.config['DATABASE']
    schema_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'schema.sql')
    ok = False
    try:
        c = sqlite3.connect(path, timeout=30)
        with open(schema_path, 'r', encoding='utf-8') as f:
            c.executescript(f.read())
        c.commit()
        c.close()
        ok = True
    except Exception as e:
        print(f'[表结构补建] 失败：{e}')
    # v13.0.0：补表只能补"整张表"，补不了"表里新增的列"（CREATE TABLE IF NOT EXISTS 遇到已存在的表直接跳过）。
    # 老备份恢复回来后 users 可能缺 deleted/department 等列，必须再跑一遍增量迁移才能补齐。
    try:
        from db_migrations import run_migrations
        run_migrations()
    except Exception as e:
        print(f'[表结构补建] 增量迁移跳过：{e}')
    return ok


# v13.0.0：恢复时"系统表"不参与数据搬迁。
# 理由：这些表属版本登记 / 账号 / 插件登记 / 模型配置，恢复成旧值轻则插件消失、
# 重则把当前账号和可用的模型配置一起退掉。业务数据表不在此列，照常搬迁。
_RESTORE_DATA_SKIP = {
    'user_sessions',     # 在线会话：搬了就把所有人踢下线
    'user_sessions_dev',  # v17.9.43.0 按设备的在线会话：同上
    'schema_version',    # 结构版本号：保持当前
    'plugin_registry',   # 插件登记：搬了可能缺 enabled/install_type，插件会"消失"或读不到数据
    'plugin_tables',     # 插件表登记：同上
    'users',             # 账号：搬了密码/权限会退回备份时刻
    'user_plugins',      # 用户与插件的关系：跟账号绑定
    'ai_providers',      # 模型接口配置：旧 key 可能已失效，搬了 AI 反而不可用
}


def _db_looks_fresh(conn):
    """v13.0.0.32：判断主库是不是「刚装好还没人用」。
    原先只看账号数（<=2 且只有 admin/product），于是「只有 1 个 admin、但已经有一堆项目任务」的老系统
    会被当成新装：恢复数据时把备份里的 accounts 一起搬回来并清会话，把人踢下线。
    现在加上业务表是否为空：任意业务表有数据，就不算新装。"""
    try:
        names = [r[0] for r in conn.execute('SELECT username FROM users').fetchall()]
    except Exception:
        return False
    if not (len(names) <= 2 and all(n in ('admin', 'product') for n in names)):
        return False
    skip_kw = ('user', 'session', 'log', 'pref', 'setting', 'meta', 'schema',
               'registry', 'config', 'plugin', 'sqlite', 'task_link')
    try:
        tabs = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
    except Exception:
        return False
    for tb in tabs:
        low = str(tb).lower()
        if any(k in low for k in skip_kw):
            continue
        try:
            if conn.execute('SELECT COUNT(*) FROM "%s"' % tb).fetchone()[0] > 0:
                return False
        except Exception:
            continue
    return True


def _restore_data_only(src_path, dst_path, include_users=False, create_missing=False):
    """只把备份里的业务数据搬进当前库，不覆盖当前表结构。

    做法：把备份以只读方式 ATTACH 进来，逐张表按"两边都有的列"覆盖当前库的数据。
    - 备份里没有的新表 / 新列：保持当前（不回退结构）
    - 备份里缺的列：插入时取当前表定义的默认值（不会报 no such column）
    - create_missing=True：备份里存在、当前库没有的表，按备份 DDL 建出来再搬，
      用于保留插件历史归档表 / 尚未懒加载建表的表；只建表，不改当前已有表结构。
    返回 (搬迁的表, 跳过的表, 被兜底为默认值的列)
    """
    import sqlite3 as _sq
    import shutil
    import tempfile
    conn = _sq.connect(dst_path, timeout=60, isolation_level=None)
    moved, no_such, defaulted = [], [], []
    tmp_bak = None
    try:
        # SQLite 的 ATTACH 不认 file: URI，所以先把备份复制成一份临时副本再挂进来，
        # 保证原始备份文件一个字节都不会被改动。
        fd, tmp_bak = tempfile.mkstemp(suffix='.db', prefix='restore_src_')
        os.close(fd)
        shutil.copy2(src_path, tmp_bak)
        conn.execute('PRAGMA foreign_keys = OFF')
        conn.execute('PRAGMA busy_timeout = 30000')
        conn.execute('ATTACH DATABASE ? AS bak', (tmp_bak,))
        curry = set(r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"))
        bakry = set(r[0] for r in conn.execute(
            "SELECT name FROM bak.sqlite_master WHERE type='table'"))
        conn.execute('BEGIN IMMEDIATE')
        _skip = set(_RESTORE_DATA_SKIP)
        if include_users:
            # 空库导入旧数据时连账号一起搬回来，否则用户得在新版本里手工重建所有人
            _skip.discard('users')
            _skip.discard('user_plugins')
        for t in sorted(bakry):
            if t.startswith('sqlite_') or t in _skip:
                continue
            if t not in curry:
                # v17.8.30.1：备份里有、当前库没有的表。旧版本删除或尚未懒创建的表
                # 如果直接跳过，历史归档/新插件数据会静默丢失。只有显式允许时才按备份
                # DDL 建表；当前已有的表结构一个字段都不改。
                if create_missing:
                    row_ddl = conn.execute(
                        "SELECT sql FROM bak.sqlite_master WHERE type='table' AND name=?",
                        (t,)).fetchone()
                    ddl = row_ddl[0] if row_ddl else ''
                    if ddl:
                        try:
                            conn.execute(ddl)
                            curry.add(t)
                        except Exception as e:
                            print(f'[数据恢复] 建历史表 {t} 失败：{e}')
                if t not in curry:
                    no_such.append(t)
                    continue
            cur_cols = [r[1] for r in conn.execute(f'PRAGMA table_info("{t}")')]
            bak_cols = [r[1] for r in conn.execute(f'PRAGMA bak.table_info("{t}")')]
            common = [c for c in cur_cols if c in bak_cols]
            if not common:
                no_such.append(t)
                continue
            for c in cur_cols:
                if c not in bak_cols:
                    defaulted.append(f'{t}.{c}')
            cols = ','.join(f'"{c}"' for c in common)
            conn.execute(f'DELETE FROM "{t}"')
            conn.execute(f'INSERT INTO "{t}" ({cols}) SELECT {cols} FROM bak."{t}"')
            moved.append(t)
        # 自增序号按搬迁后的真实最大值重设，避免旧的序号偏小导致后续插入主键冲突
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'").fetchone():
            for t in moved:
                mx = conn.execute(f'SELECT COALESCE(MAX(rowid), 0) FROM "{t}"').fetchone()[0]
                conn.execute('DELETE FROM sqlite_sequence WHERE name = ?', (t,))
                if mx:
                    conn.execute('INSERT INTO sqlite_sequence(name, seq) VALUES (?, ?)', (t, mx))
        conn.commit()
        try:
            conn.execute('DETACH DATABASE bak')
        except Exception:
            pass
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        try:
            conn.close()
        except Exception:
            pass
        if tmp_bak:
            try:
                os.remove(tmp_bak)
            except Exception:
                pass
    return moved, no_such, defaulted


def _ensure_all_tables():
    """v13.0.0：把"按功能懒创建"的表也建齐。

    新装版本第一次启动只建核心表；univer_rooms / wbs_recycle / ai_conversations 这些
    要等对应功能第一次被打开才创建。此时直接导入老备份，这些表还不存在，
    备份里同名数据会被当成"当前版本没有这张表"整张跳过 —— 数据静默丢失。
    所以搬数据之前，先把它们建出来。
    """
    _ensure_schema_tables()
    # v17.8.30.1：审批引擎的 wf_* 表是首次打开流程页才懒创建的。恢复老备份时
    # 这些表还不存在，备份里的流程定义/实例/任务会被整张跳过。先显式建齐。
    try:
        import workflow_engine
        workflow_engine.init_tables()
    except Exception as e:
        print(f'[补建懒加载表] workflow_engine.init_tables 跳过：{e}')
    for mod, fn in (('plugin_system', 'init_plugin_tables'),
                    ('plugins.univer_sheet.routes', '_init_tables'),
                    ('plugins.wbs.routes', '_init_recycle_tables')):
        try:
            m = __import__(mod, fromlist=[fn])
            getattr(m, fn)()
        except Exception as e:
            print(f'[补建懒加载表] {mod}.{fn} 跳过：{e}')
    try:
        import ai_routes
        _c = sqlite3.connect(app.config['DATABASE'], timeout=30)
        try:
            ai_routes._init_tables(_c)
            _c.commit()
        except Exception:
            pass
        finally:
            _c.close()
    except Exception as e:
        print(f'[补建懒加载表] ai_routes 跳过：{e}')


def _ensure_plugin_schema_for_restore(pid):
    """按当前代码建插件表，兼容三种插件组织方式。

    不是所有插件都把建表函数放在 routes.py：file_center 在 __init__/db 里用
    ensure_schema，version_plan 在 routes 里用 _ensure。恢复前必须先建表，
    否则备份里的同名表会被 _restore_data_only 当成“当前版本没有”整张跳过。
    """
    if not pid:
        return
    for mod_name in (f'plugins.{pid}.routes', f'plugins.{pid}', f'plugins.{pid}.db', f'plugins.{pid}.qt_db'):
        try:
            mod = importlib.import_module(mod_name)
        except Exception:
            continue
        for fn_name in ('_ensure_tables', 'ensure_schema', '_ensure', 'init_tables', 'ensure'):
            fn = getattr(mod, fn_name, None)
            if callable(fn):
                try:
                    fn()
                    return
                except TypeError:
                    # init_tables 等可能需要显式连接，交给调用方已设置的 g 连接
                    try:
                        fn(plugin_system._db_for_plugin_id(pid))
                        return
                    except Exception as e:
                        print(f'[插件库结构补全] {pid}.{fn_name} 失败：{e}')
                except Exception as e:
                    print(f'[插件库结构补全] {pid}.{fn_name} 失败：{e}')
        # 包内没有可调用建表函数时，继续试下一个模块
    print(f'[插件库结构补全] {pid} 未找到建表入口')


def _reinit_plugin_schema(pid):
    """恢复插件库后，按当前代码补表、补列并跑插件自带迁移。"""
    if not pid:
        return
    try:
        pdb = plugin_system._db_for_plugin_id(pid)
        setattr(g, f'pdb_{pid}', pdb)
        _ensure_plugin_schema_for_restore(pid)
        try:
            mod = importlib.import_module(f'plugins.{pid}.routes')
        except Exception:
            mod = None
        # 迁移必须显式传插件库连接：恢复上下文里没有插件 endpoint，get_db() 会误路由到主库
        if mod is not None and hasattr(mod, '_migrate'):
            mod._migrate(pdb)
        plugin_system.invalidate_openapi_cache()
    except Exception as e:
        print(f'[插件库结构补全] {pid} 跳过：{e}')


def _ensure_ui_prefs(db):
    """v13.0.0：导航顺序保存前的兜底建表，避免老库/恢复后缺表直接报 no such table。"""
    try:
        db.execute('CREATE TABLE IF NOT EXISTS ui_prefs (k TEXT PRIMARY KEY, v TEXT, updated_at TEXT)')
        db.commit()
    except Exception:
        pass


# ============================================================
# 输入校验工具
# ============================================================
def validate_positive_int(value, field_name, allow_zero=False):
    """校验正整数，返回(int值, 错误信息)"""
    try:
        val = int(value)
        if allow_zero:
            if val < 0:
                return None, f"{field_name}不能为负数"
        else:
            if val <= 0:
                return None, f"{field_name}必须大于0"
        return val, None
    except (ValueError, TypeError):
        return None, f"{field_name}必须是整数"

def validate_range(value, field_name, min_val, max_val):
    """校验数值范围，返回(float值, 错误信息)"""
    try:
        val = float(value)
        if val < min_val or val > max_val:
            return None, f"{field_name}必须在{min_val}~{max_val}之间"
        return val, None
    except (ValueError, TypeError):
        return None, f"{field_name}必须是数字"

def validation_error(message, back_url=None):
    """返回校验错误页面"""
    return render_template('error.html', message=message, back_url=back_url or request.referrer or '/')

# ============================================================
# 首页 / 仪表盘
# ============================================================
@app.route('/')
def index():
    db = get_db()
    # v10.5.0 只保留 WBS：工作台统计聚焦 WBS 计划
    # v17.9.34.0：工作台聚合结果按「账号 + 角色」短缓存 12 秒。
    # 20~30 人同时打开工作台时，原来每人每次都重新遍历各插件取待办（单次约 72 条 SQL），
    # 30 并发下 P95 接近 2 秒；缓存后同一账号的重复刷新直接复用结果。
    # 任何业务写入都会经 log_operation() 清空这份缓存，所以自己刚做完的动作立刻能看到。
    _wb_user = session.get('username', '')
    _wb_role = session.get('user_role') or ''
    is_admin = _wb_role == 'platform_admin'
    current_user = _wb_user
    current_user_name = session.get('user_name') or current_user
    LOG_PAGE_SIZE = 10
    _wb = plugin_system.wb_cache_get(_wb_user, _wb_role) if _wb_user else None
    if _wb:
        stats = _wb['stats']
        log_total = _wb['log_total']
        log_pages = _wb['log_pages']
        recent_logs = _wb['recent_logs']
        my_wbs_overdue = _wb['my_wbs_overdue']
        my_tasks = _wb['my_tasks']
        my_tasks_count = _wb['my_tasks_count']
        todo_groups = _wb['todo_groups']
        todo_total = _wb['todo_total']
        todo_overdue = _wb['todo_overdue']
        todo_stats = _wb['todo_stats']
        admin_approvals = _wb['admin_approvals']
    else:
        # v17.9.34.0：8 条 COUNT 合并为 1 条条件聚合，WBS 任务多时也能少扫 4 遍表
        _c = db.execute(
            "SELECT "
            " (SELECT COUNT(*) FROM wbs_projects) p_total,"
            " (SELECT COUNT(*) FROM wbs_projects WHERE status IN ('进行中','规划中')) p_active,"
            " (SELECT COUNT(*) FROM wbs_projects WHERE status='已完成') p_done,"
            " COUNT(*) t_total,"
            " COUNT(CASE WHEN approval_status='待审批' THEN 1 END) t_pending,"
            " COUNT(CASE WHEN status IN ('进行中','待开始') AND approval_status='已通过' THEN 1 END) t_active,"
            " COUNT(CASE WHEN status='已完成' THEN 1 END) t_done,"
            " COUNT(CASE WHEN plan_end IS NOT NULL AND plan_end!='' AND plan_end < date('now','localtime')"
            "   AND status NOT IN ('已完成','已取消') AND approval_status='已通过'"
            "   AND NOT EXISTS (SELECT 1 FROM wbs_tasks c WHERE c.parent_id=wbs_tasks.id) THEN 1 END) t_overdue"
            " FROM wbs_tasks").fetchone()
        stats = {
            'wbs_projects_total': _c['p_total'],
            'wbs_projects_active': _c['p_active'],
            'wbs_projects_done': _c['p_done'],
            'wbs_tasks_total': _c['t_total'],
            # v17.8.3.2：原名 wbs_tasks_pending 实为“待审批任务”，新键语义明确；旧键保留兼容。
            'wbs_tasks_pending_approval': _c['t_pending'],
            'wbs_tasks_pending': _c['t_pending'],
            'wbs_tasks_active': _c['t_active'],
            'wbs_tasks_done': _c['t_done'],
            # v12.7.3 口径统一：与 WBS 预警看板一致（叶子任务 + 审批已通过 + 截止<今天 + 非完成/取消 + 截止非空）
            'wbs_tasks_overdue': _c['t_overdue'],
        }
        # v16.0.8.3：最近动态改为面板内分页，首屏取第一页，其余页由 /admin/logs/page 提供
        LOG_PAGE_SIZE = 10
        is_admin = session.get('user_role') == 'platform_admin'
        log_total = db.execute('SELECT COUNT(*) FROM operation_logs').fetchone()[0] if is_admin else 0
        log_pages = max(1, (log_total + LOG_PAGE_SIZE - 1) // LOG_PAGE_SIZE)
        recent_logs = (db.execute('SELECT * FROM operation_logs ORDER BY created_at DESC, id DESC LIMIT ?',
                                  (LOG_PAGE_SIZE,)).fetchall() if is_admin else [])
        # 我的待办任务
        current_user = session.get('username', '')
        current_user_name = session.get('user_name') or current_user
        my_wbs_overdue = db.execute(
            "SELECT COUNT(*) FROM wbs_tasks t WHERE t.plan_end IS NOT NULL AND t.plan_end!='' "
            "AND t.plan_end < date('now','localtime') AND t.status NOT IN ('已完成','已取消') "
            "AND t.approval_status='已通过' AND (t.owner=? OR t.owner=?) "
            "AND NOT EXISTS (SELECT 1 FROM wbs_tasks c WHERE c.parent_id=t.id)",
            (current_user, current_user_name)).fetchone()[0]
        my_tasks = db.execute("SELECT * FROM tasks WHERE assignee=? AND status IN ('待处理','进行中') ORDER BY priority DESC, due_date ASC LIMIT 8", (current_user,)).fetchall()
        my_tasks_count = db.execute("SELECT COUNT(*) FROM tasks WHERE assignee=? AND status IN ('待处理','进行中')", (current_user,)).fetchone()[0]
        # v13.0.0.13 跨插件「我的待办」：遍历已启用插件，各自按 my_todos 契约返回，
        # 按插件分区块展示（不统一排序，区块内各插件自排）。
        # v13.0.0.14：未登录态不能回退成 admin，否则会把管理员的待办显示给未识别用户。
        todo_groups = []
        if current_user:
            try:
                todo_groups = plugin_system.collect_my_todos(db, current_user)
            except Exception:
                todo_groups = []
        # v13.0.0.18：每组自带四格统计（分组标题下按本组任务计算）
        for _g in todo_groups:
            _items = _g['items']
            _g['stats'] = {
                'total': len(_items),
                'overdue': sum(1 for it in _items if it.get('level') == 'overdue'),
                'soon': sum(1 for it in _items if it.get('level') == 'soon'),
                'within7': sum(1 for it in _items if it.get('level') in ('soon', 'near')),
            }
        todo_total = sum(len(g['items']) for g in todo_groups)
        todo_overdue = sum(1 for g in todo_groups for it in g['items'] if it.get('level') == 'overdue')
        # v17.9.13.0：全平台待审批总览。只给平台管理员，独立于“我的待办”统计；
        # 各插件/流程/平台表只提供数量和入口，不把明细混进个人待办。
        admin_approvals = {'total': 0, 'cards': []}
        if session.get('user_role') == 'platform_admin':
            try:
                admin_approvals = plugin_system.collect_admin_approvals(db, current_user)
            except Exception:
                admin_approvals = {'total': 0, 'cards': []}
        # v13.0.0.16：面板头部四格统计（总数/逾期/3天内/7天内）+ 收起态预览
        _all_todos = [it for g in todo_groups for it in g['items']]
        todo_stats = {
            'total': todo_total,
            'overdue': todo_overdue,
            'soon': sum(1 for it in _all_todos if it.get('level') == 'soon'),
            'within7': sum(1 for it in _all_todos if it.get('level') in ('soon', 'near')),
        }

        if _wb_user:
            plugin_system.wb_cache_set(_wb_user, _wb_role, {
                'stats': stats, 'log_total': log_total, 'log_pages': log_pages,
                'recent_logs': recent_logs, 'my_wbs_overdue': my_wbs_overdue,
                'my_tasks': my_tasks, 'my_tasks_count': my_tasks_count,
                'todo_groups': todo_groups, 'todo_total': todo_total,
                'todo_overdue': todo_overdue, 'todo_stats': todo_stats,
                'admin_approvals': admin_approvals,
            })

    now = datetime.now()
    week_map = {0:'周一',1:'周二',2:'周三',3:'周四',4:'周五',5:'周六',6:'周日'}
    # v12.7.10.22 修复：插件停用后工作台仍显示它的卡片/快捷入口，点进去被拦截。
    # 这里把 WBS 的启用状态传给模板，停用时不渲染对应入口。
    wbs_on = True
    try:
        _row = db.execute("SELECT enabled FROM plugin_registry WHERE id='wbs'").fetchone()
        wbs_on = bool(_row and _row['enabled'])
    except Exception:
        wbs_on = True
    lock_ctx = {}
    if is_admin:
        try:
            lock_ctx = _lock_dashboard_context(
                status=(request.args.get('lock_status') or '待审批').strip(),
                kind=(request.args.get('lock_kind') or '').strip())
        except Exception:
            lock_ctx = {}
    return render_template('index.html', stats=stats,
                           recent_logs=recent_logs, log_total=log_total,
                           log_pages=log_pages, log_page_size=LOG_PAGE_SIZE,
                           my_tasks=my_tasks, my_tasks_count=my_tasks_count,
                           **lock_ctx,
                           todo_groups=todo_groups, todo_total=todo_total, todo_overdue=todo_overdue,
                           todo_stats=todo_stats, my_wbs_overdue=my_wbs_overdue,
                           admin_approvals=admin_approvals,
                           storage_warnings=(_storage_warnings() if is_admin else []),
                           now_day=now.day, now_month=now.month, now_week=week_map[now.weekday()],
                           now_date=now.strftime('%Y-%m-%d'), wbs_on=wbs_on)

_STORAGE_ALERT_CACHE = {'ts': 0.0, 'items': []}


def _storage_warnings():
    """管理员工作台存储告警（v17.9.24.0）。

    - C 盘剩余低于 STORAGE_C_FREE_MIN_GB 时告警；
    - 数据盘（Windows 下为非 C 固定盘，Linux 下为程序所在盘）使用率超过
      STORAGE_DATA_USED_MAX_PCT 时告警。
    结果缓存 60 秒，避免每次打开工作台都枚举磁盘。
    """
    now = time.time()
    if now - _STORAGE_ALERT_CACHE['ts'] < 60:
        return _STORAGE_ALERT_CACHE['items']
    import shutil as _sh
    items = []

    def probe(path, label, check_c=False):
        try:
            total, used, free = _sh.disk_usage(path)
        except Exception:
            return
        if not total:
            return
        free_gb = free / (1024 ** 3)
        used_pct = used * 100.0 / total
        if check_c:
            if free_gb < STORAGE_C_FREE_MIN_GB:
                items.append({
                    'level': 'danger',
                    'title': '%s 剩余 %.1fGB，低于 %dGB 安全线' % (label, free_gb, STORAGE_C_FREE_MIN_GB),
                    'detail': '请清理系统盘临时文件、旧备份，或把 app/backups 迁到其他盘。C 盘写满会影响登录、备份和文件上传。'
                })
        elif used_pct >= STORAGE_DATA_USED_MAX_PCT:
            items.append({
                'level': 'warning',
                'title': '%s 已使用 %.0f%%，超过 %d%% 告警线' % (label, used_pct, STORAGE_DATA_USED_MAX_PCT),
                'detail': '建议归档历史附件和旧备份，或扩容数据盘。剩余 %.1fGB。' % free_gb
            })

    try:
        if os.name == 'nt':
            probe('C:\\', 'C 盘', check_c=True)
            app_drive = os.path.splitdrive(os.path.abspath(__file__))[0]
            for letter in 'DEFGHIJKLMNOPQRSTUVWXYZ':
                root = letter + ':\\'
                if not os.path.isdir(root):
                    continue
                if app_drive and root.upper().startswith(app_drive.upper()):
                    probe(root, letter + ' 盘（数据盘）')
                else:
                    probe(root, letter + ' 盘')
        else:
            probe(os.path.abspath(os.path.dirname(__file__)), '数据盘')
    except Exception:
        pass
    _STORAGE_ALERT_CACHE['ts'] = now
    _STORAGE_ALERT_CACHE['items'] = items
    return items


# ============================================================
# 启动
# ============================================================
def get_config():
    """读取配置：优先级 命令行参数 > 环境变量 > config.py > 默认值"""
    import argparse
    default_port = 5000
    default_debug = True

    # 尝试从 config.py 读取
    try:
        from config import PORT as cfg_port, DEBUG as cfg_debug
        default_port = cfg_port
        default_debug = cfg_debug
    except ImportError:
        pass

    # 环境变量
    env_port = os.environ.get('BUSINESS_PORT')
    if env_port and env_port.isdigit():
        default_port = int(env_port)
    env_debug = os.environ.get('BUSINESS_DEBUG')
    if env_debug is not None:
        default_debug = env_debug.lower() in ('1', 'true', 'yes')

    # 命令行参数（最高优先级）
    parser = argparse.ArgumentParser(description='业务高效运转系统')
    parser.add_argument('--port', type=int, default=None, help='服务端口号（默认6000）')
    parser.add_argument('--host', type=str, default='0.0.0.0', help='监听地址（默认0.0.0.0）')
    parser.add_argument('--debug', action='store_true', default=None, help='开启调试模式')
    parser.add_argument('--no-debug', action='store_true', help='关闭调试模式（生产环境）')
    parser.add_argument('--https', action='store_true', help='启用HTTPS模式（自签证书，绕开内网EDR对明文响应的扫描/净化）')
    parser.add_argument('--workers', type=int, default=None,
                        help='生产模式进程数（默认按 CPU 核数取 1~4；1 = 单进程）')
    args = parser.parse_args()

    port = args.port if args.port is not None else default_port
    debug = default_debug
    if args.debug:
        debug = True
    if args.no_debug:
        debug = False

    return args.host, port, debug, bool(args.https), args.workers


# ============================================================
# 操作日志
# ============================================================
@app.route('/logs')
def logs():
    """操作日志：仅管理员/平台管理员可见（v12.5.12 收口，普通用户不可查看全平台操作记录）"""
    if session.get('user_role') not in ('admin', 'platform_admin'):
        flash('无权限查看操作日志', 'error')
        return redirect(url_for('index'))
    db = get_db()
    # v12.2.0：按操作人/模块筛选
    # v17.9.37.0：筛完只出最近 200 条且不提示，会让人以为「半年前没人改过」。
    # 改成真分页：条件进 WHERE、总数 COUNT(*)、每页 50，能一直翻到最早一条。
    from plugins import listkit
    user_filter = request.args.get('user', '').strip()
    mod_filter = request.args.get('mod', '').strip()
    kw = request.args.get('q', '').strip()
    conds, params = [], []
    if user_filter:
        conds.append('operator = ?')
        params.append(user_filter)
    if mod_filter:
        conds.append('module = ?')
        params.append(mod_filter)
    if kw:
        cond, kw_args = listkit.like_any(kw, ['detail', 'action', 'module', 'operator'])
        if cond:
            conds.append(cond)
            params.extend(kw_args)
    where = (' WHERE ' + ' AND '.join(conds)) if conds else ''
    total = db.execute('SELECT COUNT(*) FROM operation_logs' + where, tuple(params)).fetchone()[0]
    page, per = listkit.parse_page(request.args, size=50, max_size=200)
    page, pages, offset = listkit.page_window(total, page, per)
    logs = db.execute('SELECT * FROM operation_logs' + where +
                      ' ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?',
                      tuple(params + [per, offset])).fetchall()
    users = [r['operator'] for r in db.execute("SELECT DISTINCT operator FROM operation_logs WHERE operator IS NOT NULL AND operator != '' ORDER BY operator").fetchall()]
    mods = [r['module'] for r in db.execute("SELECT DISTINCT module FROM operation_logs WHERE module IS NOT NULL AND module != '' ORDER BY module").fetchall()]
    return render_template('logs.html', logs=logs, users=users, mods=mods,
                           user_filter=user_filter, mod_filter=mod_filter, q_filter=kw,
                           total=total, page=page, pages=pages, size=per,
                           qs=listkit.pager_qs(request.query_string.decode('utf-8', 'ignore')))


@app.route('/admin/logs/page')
def logs_page():
    """最近动态分页接口：仅平台管理员；按时间倒序返回指定页，支持翻到最早一条。"""
    if session.get('user_role') != 'platform_admin':
        return jsonify(ok=False, msg='无权限：仅平台管理员可查看操作日志'), 403
    db = get_db()
    try:
        page = int(request.args.get('page', 1))
        size = int(request.args.get('size', 10))
    except (TypeError, ValueError):
        page, size = 1, 10
    size = min(max(size, 1), 50)
    total = db.execute('SELECT COUNT(*) FROM operation_logs').fetchone()[0]
    pages = max(1, (total + size - 1) // size)
    page = min(max(page, 1), pages)
    rows = db.execute(
        'SELECT id, module, action, detail, operator, created_at '
        'FROM operation_logs ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?',
        (size, (page - 1) * size)).fetchall()
    return jsonify(ok=True, page=page, size=size, pages=pages, total=total,
                   rows=[dict(r) for r in rows])


@app.route('/admin/logs/export')
def logs_export():
    """最近动态/操作日志完整导出（仅平台管理员，xlsx 全量，v12.5.39）"""
    if session.get('user_role') != 'platform_admin':
        return '无权限：仅平台管理员可导出完整日志', 403
    db = get_db()
    rows = db.execute('SELECT * FROM operation_logs ORDER BY created_at DESC').fetchall()
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = '操作日志'
    headers = ['ID', '模块', '动作', '详情', '操作人', '时间']
    ws.append(headers)
    for c in ws[1]:
        c.font = Font(bold=True, color='FFFFFF')
        c.fill = PatternFill('solid', fgColor='1E3A8A')
        c.alignment = Alignment(horizontal='center')
    for r in rows:
        ws.append([r['id'], r['module'], r['action'], r['detail'], r['operator'], r['created_at']])
    for col, w in (('A', 8), ('B', 18), ('C', 14), ('D', 64), ('E', 12), ('F', 20)):
        ws.column_dimensions[col].width = w
    bio = io.BytesIO()
    wb.save(bio)
    bio.seek(0)
    fname = '操作日志全量_%s.xlsx' % datetime.now().strftime('%Y%m%d_%H%M%S')
    return send_file(bio, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                     as_attachment=True, download_name=fname)

@app.route('/admin/logs/clear', methods=['POST'])
def logs_clear():
    """清空全部动态日志（仅平台管理员，v12668）。清空后写入一条留痕记录，保证审计可溯。"""
    if session.get('user_role') != 'platform_admin':
        return jsonify(ok=False, msg='无权限：仅平台管理员可清空动态日志'), 403
    db = get_db()
    cur = db.execute('DELETE FROM operation_logs')
    db.commit()
    db.execute("INSERT INTO operation_logs (module, action, detail, operator) "
               "VALUES ('系统', '清空动态日志', '平台管理员清空了全部动态日志', ?)",
               (session.get('username', 'admin'),))
    db.commit()
    return jsonify(ok=True, msg='已清空 %d 条动态日志' % cur.rowcount)

# ============================================================
# API接口（供后续扩展）
# ============================================================
@app.route('/api/stats')
def api_stats():
    db = get_db()
    return jsonify({
        'wbs_projects': db.execute('SELECT COUNT(*) FROM wbs_projects').fetchone()[0],
        'wbs_tasks': db.execute('SELECT COUNT(*) FROM wbs_tasks').fetchone()[0],
        'wbs_tasks_pending_approval': db.execute("SELECT COUNT(*) FROM wbs_tasks WHERE approval_status='待审批'").fetchone()[0],
        # 兼容旧调用方；语义同 pending_approval，不是“未开始任务”。
        'wbs_tasks_pending': db.execute("SELECT COUNT(*) FROM wbs_tasks WHERE approval_status='待审批'").fetchone()[0],
    })

@app.route('/api/global-search')
def api_global_search():
    """全局搜索API：按插件契约聚合 WBS/需求/版本/质量/共享表格，插件各自做权限过滤。"""
    q = request.args.get('q', '').strip()
    if len(q) < 2:
        return jsonify({'success': False, 'results': []})
    try:
        results = plugin_system.collect_global_search(q, session.get('username', ''), per_plugin=5)
    except Exception as e:
        print(f'[全局搜索] 聚合异常: {e}')
        results = []
    # v12.2.0：ensure_ascii=False，前端/调试直接可见中文
    return jsonify({'success': True, 'results': results[:20]})


# ============================================================
# 反向规划模块1：软件版本规划（根据用户需求反向规划版本升级）
# ============================================================

import shutil


def _sha256_file(path):
    """文件内容指纹（用于判断"这份数据是不是已经备份过"）"""
    import hashlib
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def _warm_db(path, tries=8):
    """v13.0.0.26：恢复开闸前的连接预热。返回 True 表示库已能被正常打开 + PRAGMA + 查询。"""
    for _i in range(tries):
        _c = None
        try:
            _c = sqlite3.connect(path, timeout=3.0)
            _c.execute('PRAGMA busy_timeout = 3000')
            _c.execute('PRAGMA synchronous = NORMAL')
            _c.execute('SELECT 1').fetchone()
            return True
        except Exception:
            time.sleep(0.25)
        finally:
            try:
                if _c is not None:
                    _c.close()
            except Exception:
                pass
    return False


def _sqlite_integrity(path):
    """v13.0.0.26：恢复完成后的数据库完整性自检。返回 (ok, 说明)。
    整库覆盖在极端并发下有概率写坏页，必须当场校验，坏库不能留给用户。"""
    try:
        _c = sqlite3.connect(path, timeout=10)
        try:
            _rows = _c.execute('PRAGMA integrity_check').fetchall()
        finally:
            _c.close()
        _bad = [r[0] for r in (_rows or []) if r and str(r[0]).strip().lower() != 'ok']
        if not _bad:
            return True, 'ok'
        return False, '; '.join(str(x) for x in _bad[:3])
    except Exception as e:
        return False, str(e)


def _latest_backup(bdir, prefix, tag):
    """同前缀、同类别（备份 / 保护）里最新的一份 .db"""
    import glob
    cands = glob.glob(os.path.join(bdir, f'{prefix}_{tag}_*.db'))
    if not cands:
        return None
    try:
        return max(cands, key=lambda p: os.path.getmtime(p))
    except Exception:
        return None


def _snapshot_db(src, dst):
    """用 SQLite 在线备份 API 生成一致快照。
    v13.0.0.28：不再依赖 wal_checkpoint 后再 copyfile——活动连接占着 WAL 时
    checkpoint 会返回 busy（旧代码忽略返回值），此时 copyfile 拿到的 .db 缺少
    最近提交、还留在 -wal 里的记录；而 sha256 判重也是对着这个旧文件算的，
    于是「刚改的数据永远进不了备份，而且系统认为不必再备」。"""
    s = sqlite3.connect(src, timeout=15)
    d = sqlite3.connect(dst)
    try:
        s.backup(d)
    finally:
        try:
            d.close()
        finally:
            s.close()


def _save_db_backup(src, bdir, prefix, tag, ts, made, skipped, force=False):
    """把一个库复制进 backups/。v13.0.0.9 两个修正：
    1) 用 copyfile + utime，让备份文件的修改时间等于"生成时刻"。
       原先 copy2 会把源库的旧修改时间一起带过来，列表里的"生成时间"显示成几天前，
       按修改时间保留 7 份的清理也会排错序，结果备份只增不减。
    2) 与同前缀最近一份内容完全一致（sha256 相同）时不再生成新文件，
       避免同一份数据每启动/每恢复一次就多复制一套。
    v13.0.0.28：先取一致快照（含 WAL 里已提交的数据）再比对/落盘。"""
    dst = os.path.join(bdir, f'{prefix}_{tag}_{ts}.db')
    tmp = dst + '.tmp'
    try:
        _snapshot_db(src, tmp)
    except Exception as e:
        print('=== _snapshot_db fallback ===', e)
        try:
            shutil.copyfile(src, tmp)
        except Exception:
            try:
                os.remove(tmp)
            except Exception:
                pass
            return None
    try:
        latest = _latest_backup(bdir, prefix, tag)
        if latest and os.path.exists(latest) and not force:
            try:
                if _sha256_file(tmp) == _sha256_file(latest):
                    os.remove(tmp)
                    skipped.append(prefix)
                    return None
            except Exception:
                pass
        os.replace(tmp, dst)
        os.utime(dst, None)
    except Exception as e:
        print('=== _save_db_backup error ===', e)
        try:
            os.remove(tmp)
        except Exception:
            pass
        return None
    made.append(os.path.basename(dst))
    return dst


def _heavy_backup_due(bdir, interval_hours=None):
    """后台完整备份（插件包+附件）默认每周一次，避免每天重复打包附件。"""
    if interval_hours is None:
        interval_hours = HEAVY_BACKUP_INTERVAL_HOURS
    marker = os.path.join(bdir, '.heavy.done')
    try:
        return (time.time() - os.path.getmtime(marker)) >= interval_hours * 3600
    except OSError:
        return True


def _mark_heavy_backup_done(bdir):
    try:
        with open(os.path.join(bdir, '.heavy.done'), 'w', encoding='utf-8') as f:
            f.write(time.strftime('%Y-%m-%d %H:%M:%S'))
    except Exception:
        pass


_MANUAL_FILES_MARKER = '.manual.files'


def _manual_files_ts(bdir):
    """手动完整备份生成的附件包时间戳集合；用于和自动包分开计算保留份数。"""
    path = os.path.join(bdir, _MANUAL_FILES_MARKER)
    try:
        with open(path, encoding='utf-8') as f:
            return {line.strip() for line in f if line.strip()}
    except OSError:
        return set()


def _mark_manual_files(bdir, ts):
    try:
        vals = _manual_files_ts(bdir)
        vals.add(ts)
        # 只留最近 60 个标记，避免标记文件无限增长
        with open(os.path.join(bdir, _MANUAL_FILES_MARKER), 'w', encoding='utf-8') as f:
            f.write('\n'.join(sorted(vals)[-60:]) + '\n')
    except Exception:
        pass


def _prune_backups(bdir):
    """按类型清理备份，返回删除数量。

    数据库/插件包保留 BACKUP_DB_KEEP 份；附件全量包默认只保留
    BACKUP_FILES_KEEP 份，手动完整备份生成的附件包单独保留
    BACKUP_MANUAL_FILES_KEEP 份。刚生成 60 秒内的文件不动。
    """
    import re as _re
    groups = {}
    for f in os.listdir(bdir):
        if not (f.endswith('.db') or f.endswith('.zip')):
            continue
        if '_备份_' not in f and '_保护_' not in f:
            continue
        pre = _re.split(r'_备份_|_保护_', f)[0]
        kind = '保护' if '_保护_' in f else '备份'
        groups.setdefault((pre, kind), []).append(f)
    # v17.9.24.0 首次升级：旧版本不区分手动/自动附件包。为避免升级即删掉
    # 可能是手动完整备份的历史包，首次清理把最近 7 个附件包登记为“历史手动包”，
    # 之后再按自动 2 / 手动 7 的规则滚动。
    marker_path = os.path.join(bdir, _MANUAL_FILES_MARKER)
    if not os.path.exists(marker_path):
        legacy = []
        for f in os.listdir(bdir):
            if f.startswith('files_备份_') and f.endswith('.zip'):
                m = _re.search(r'_(\d{8}_\d{6})\.zip$', f)
                if m:
                    legacy.append((os.path.getmtime(os.path.join(bdir, f)), m.group(1)))
        for _mt, ts in sorted(legacy, reverse=True)[:BACKUP_MANUAL_FILES_KEEP]:
            _mark_manual_files(bdir, ts)
    manual = _manual_files_ts(bdir)
    removed = 0

    def _drop(fl, keep):
        nonlocal removed
        items = []
        for f in fl:
            fp = os.path.join(bdir, f)
            try:
                items.append((os.path.getmtime(fp), f))
            except OSError:
                items.append((0, f))
        items.sort(reverse=True)
        for _mt, f in items[keep:]:
            try:
                if time.time() - _mt < 60:
                    continue
                os.remove(os.path.join(bdir, f))
                removed += 1
            except OSError:
                pass

    for (pre, kind), fl in groups.items():
        if pre != 'files':
            _drop(fl, BACKUP_DB_KEEP)
            continue
        manual_fl, auto_fl = [], []
        for f in fl:
            m = _re.search(r'_(\d{8}_\d{6})\.zip$', f)
            (manual_fl if (m and m.group(1) in manual) else auto_fl).append(f)
        _drop(manual_fl, BACKUP_MANUAL_FILES_KEEP)
        _drop(auto_fl, BACKUP_FILES_KEEP)
    # 清掉已不存在的标记，避免标记文件越积越多
    try:
        if manual:
            alive = {m.group(1) for f in os.listdir(bdir)
                     for m in [_re.search(r'_(\d{8}_\d{6})\.zip$', f)] if m}
            keep = sorted(manual & alive)[-60:]
            with open(os.path.join(bdir, _MANUAL_FILES_MARKER), 'w', encoding='utf-8') as mf:
                mf.write('\n'.join(keep) + ('\n' if keep else ''))
    except OSError:
        pass
    return removed


def perform_backup(label='启动', only=None, heavy=True, complete=False):
    """数据备份核心（v12.1.2 启动自动备份 / v12.7.1 管理页手动备份共用）：
    主库 + 全部插件独立库（v12.7.0 方案B）→ backups/，各库各保留最近 7 份。

    only：None=全量；'business'=只主库；'<插件id>'=只该插件库；'pluginpack'=只插件包快照。
         恢复某个库之前的"保护现场"只备份被覆盖的那一个库，不再把全部库都复制一遍。
    heavy：True=同时备份插件包与附件；False=只备份数据库（启动阶段用，避免大包阻塞启动）。
    complete：True=本次手动/迁移备份必须包含全部数据库与插件包，不能因为内容未变化而跳过；
    返回 (ok, msg, [本次生成的备份文件名])"""
    import shutil
    src = app.config['DATABASE']
    if not os.path.exists(src):
        return False, f'数据库不存在（{src}），无需备份', []
    # v12.2.0 WAL 模式：先 checkpoint 把 -wal 未落盘数据合并进主库，避免备份缺最新记录
    try:
        c = sqlite3.connect(src)
        c.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        c.close()
    except Exception:
        pass
    bdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'backups')
    os.makedirs(bdir, exist_ok=True)
    ts = time.strftime('%Y%m%d_%H%M%S')
    # v17.9.43.0：同一秒内连点两次“立即备份”会撞名，后一次静默覆盖前一次（列表里看不到新组）。
    # 撞名就顺延一个后缀，保证每次都有一套独立备份组。
    try:
        _base_ts = ts
        _k = 1
        while any(('_备份_' + ts) in _f or ('_保护_' + ts) in _f for _f in os.listdir(bdir)):
            _k += 1
            ts = '%s_%s' % (_base_ts, _k)
    except Exception:
        pass
    # v13.0.0.34：附件有变化时，即使数据库一个字节都没变也强制生成一套完整的新备份组。
    # 否则会出现"这一组只有附件包、没有主库"的残缺组，迁移时选最新一组反而恢复不了数据。
    files_changed = False
    # v17.8.3.0 启动加速：只有真正要生成附件包（heavy）时才扫描 uploads。
    # 轻量启动备份以前也会遍历全部附件做签名，附件多时仅这一项就能拖慢数秒。
    if heavy and only is None:
        try:
            _sig = _files_pack_sig()
            _prev = ''
            _sf = os.path.join(bdir, '.files.sig')
            if os.path.exists(_sf):
                _prev = open(_sf, encoding='utf-8').read().strip()
            files_changed = bool(_sig) and _sig != _prev
        except Exception:
            files_changed = False
    # v12.7.10.19：恢复前自动保护现场的那一份，单独用“保护”命名并在列表里标注
    tag = '保护' if label == '恢复前保护' else '备份'
    made = []
    skipped = []
    # ---- 主库 ----
    if only in (None, 'business'):
        _save_db_backup(src, bdir, 'business', tag, ts, made, skipped, force=(files_changed or complete))
    # ---- 上传插件的独立库 ----
    data_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')
    if os.path.isdir(data_dir) and (only is None or only not in ('business', 'pluginpack')):
        for f in sorted(os.listdir(data_dir)):
            if not f.endswith('.db'):
                continue
            if only and f[:-3] != only:
                continue   # 只保护被恢复的那一个库
            src_db = os.path.join(data_dir, f)
            try:
                if os.path.getsize(src_db) <= 0:
                    continue  # v12.7.10.15：空库（内置插件遗留）不生成备份，避免误恢复
            except OSError:
                continue
            # v13.0.0.6：插件库同样先 checkpoint，避免 WAL 未落盘记录被备份漏掉
            try:
                _pc = sqlite3.connect(src_db)
                _pc.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                _pc.close()
            except Exception:
                pass
            try:
                _save_db_backup(src_db, bdir, f[:-3], tag, ts, made, skipped, force=(files_changed or complete))
            except Exception as _e:
                print(f'[数据防护] 插件库备份失败 {f}: {_e}')
    # ---- 插件包本体快照 ----
    # v12.7.10.11：只备份库、不备份插件目录时，恢复后会出现"数据在、插件没了"。
    # v13.0.0.9：插件代码没变时不再重复打包（签名一致就跳过），避免同一个插件包无限复制。
    if heavy and (only is None or only == 'pluginpack'):
        try:
            import zipfile
            import hashlib
            app_root = os.path.dirname(os.path.abspath(__file__))
            try:
                # v17.8.26.0：内置化的自有库插件也要进插件包快照，否则恢复后"数据在、代码缺"
                pack_ids = sorted(plugin_system.own_db_plugin_ids())
            except Exception:
                pack_ids = []
            if not pack_ids:
                # 启动早期（init_db/插件加载之前）registry 还读不到：用 data/<插件id>.db 反推
                try:
                    if os.path.isdir(data_dir):
                        pack_ids = sorted(
                            f[:-3] for f in os.listdir(data_dir)
                            if f.endswith('.db')
                            and os.path.getsize(os.path.join(data_dir, f)) > 0
                            and os.path.isdir(os.path.join(app_root, 'plugins', f[:-3])))
                except Exception:
                    pack_ids = []
            if pack_ids:
                sig_parts = []
                for pid in pack_ids:
                    pdir = os.path.join(app_root, 'plugins', pid)
                    if not os.path.isdir(pdir):
                        continue
                    for root, _dirs, files in os.walk(pdir):
                        if '__pycache__' in root:
                            continue
                        for fn in sorted(files):
                            if fn.endswith(('.pyc', '.pyo')):
                                continue
                            fp = os.path.join(root, fn)
                            try:
                                st = os.stat(fp)
                            except OSError:
                                continue
                            sig_parts.append('%s|%d|%d' % (
                                os.path.relpath(fp, app_root).replace(os.sep, '/'),
                                st.st_size, int(st.st_mtime)))
                sig = hashlib.md5('\n'.join(sorted(sig_parts)).encode('utf-8')).hexdigest()
                sig_file = os.path.join(bdir, '.pluginpack.sig')
                prev_sig = ''
                try:
                    if os.path.exists(sig_file):
                        prev_sig = open(sig_file, encoding='utf-8').read().strip()
                except Exception:
                    prev_sig = ''
                import glob as _glob
                has_zip = bool(_glob.glob(os.path.join(bdir, 'pluginpack_%s_*.zip' % tag)))
                if prev_sig == sig and has_zip and not files_changed and not complete:
                    skipped.append('pluginpack')
                else:
                    pz = os.path.join(bdir, f'pluginpack_{tag}_{ts}.zip')
                    n_pack = 0
                    # 备份包不是分发件：压缩级别 1 足够，CPU 占用约为默认级别的 1/4。
                    with zipfile.ZipFile(pz, 'w', zipfile.ZIP_DEFLATED, compresslevel=1, strict_timestamps=False) as z:
                        for pid in pack_ids:
                            pdir = os.path.join(app_root, 'plugins', pid)
                            if not os.path.isdir(pdir):
                                continue
                            for root, _dirs, files in os.walk(pdir):
                                if '__pycache__' in root:
                                    continue
                                for fn in files:
                                    if fn.endswith(('.pyc', '.pyo')):
                                        continue
                                    fp = os.path.join(root, fn)
                                    z.write(fp, os.path.relpath(fp, app_root).replace(os.sep, '/'))
                                    n_pack += 1
                    if n_pack:
                        os.utime(pz, None)
                        made.append(os.path.basename(pz))
                        try:
                            with open(sig_file, 'w', encoding='utf-8') as sf:
                                sf.write(sig)
                        except Exception:
                            pass
                    else:
                        os.remove(pz)
        except Exception as e:
            print(f'[数据防护] 插件包快照失败（不影响库备份）: {e}')
    # ---- 上传文件（任务附件 / 导入快照）----
    # v13.0.0.34：备份的目标是「换台机器/新装也能把数据搬过去」，只备份库会让附件变成空壳。
    # 附件体积和库不是一个量级，所以单独一个 files_<tag>_<ts>.zip，同一 ts 归入同一备份组；
    # 文件签名没变化时跳过，避免每次启动都重新打包。
    if heavy and only is None:
        try:
            _fp = _make_files_pack(bdir, ts, tag, made, skipped, force=complete)
            if _fp and label == '手动' and complete:
                _mark_manual_files(bdir, ts)
        except Exception as e:
            print(f'[数据防护] 附件文件包生成失败（不影响库备份）: {e}')
    # v12.7.10.15：清掉备份目录里被顺带打开的 -wal/-shm（0 字节残留，易被误当成"空备份"）
    try:
        for f in os.listdir(bdir):
            if f.endswith(('-wal', '-shm')) and ('_备份_' in f or '_保护_' in f):
                try:
                    os.remove(os.path.join(bdir, f))
                except Exception:
                    pass
    except Exception:
        pass
    # v17.9.24.0：数据库/插件包保留 7 份；附件全量包自动只保留 2 份，手动完整备份单独 7 份。
    _prune_backups(bdir)
    if not made:
        why = '、'.join(skipped) if skipped else '无变化'
        return True, f'数据与最近一份备份完全一致，未重复生成新备份（{why}）', []
    msg = f'已备份 → backups/{made[0]}'
    n_files = sum(1 for x in made if x.startswith('files_') and x.endswith('.zip'))
    n_pack = sum(1 for x in made if x.endswith('.zip')) - n_files
    n_db = len(made) - n_pack - n_files - 1
    detail = []
    if n_db > 0:
        detail.append(f'{n_db} 份插件库')
    if n_pack > 0:
        detail.append(f'{n_pack} 份插件包快照（含插件本体）')
    if n_files > 0:
        detail.append('1 份附件文件包（任务附件等上传文件）')
    if detail:
        msg += '，另含 ' + '、'.join(detail)
    if skipped:
        msg += f'；内容未变化的 {len(skipped)} 项已跳过'
    msg += '（数据库/插件包保留 7 份，自动附件包保留 %d 份）' % BACKUP_FILES_KEEP
    return True, msg, made


# ============================================================
# v17.9.43.0 生产模式多进程
# 背景：一个 waitress 进程里所有请求共用一个 GIL，30 人同时打开同一个列表页时
# 每个请求 ~50ms 的渲染 CPU 只能排队，页面会到 2~3 秒。开 2~4 个进程各自持有
# 一份解释器，同一端口共享监听队列，吞吐近似线性。
# 注意：只有 0 号进程跑后台任务（邮件提醒、启动备份、浏览器打开），避免重复发信。
# ============================================================
def _worker_serve(sock, threads, conn_limit, index):
    """子进程入口：用父进程建好的监听 socket 起 waitress。"""
    os.environ['SYS_WORKER_INDEX'] = str(index)
    from waitress import serve as _serve
    _serve(app, sockets=[sock], threads=threads, connection_limit=conn_limit,
           channel_timeout=20)


def _serve_multiprocess(host, port, threads, conn_limit, count):
    """返回 True = 已按多进程方式跑完（或被信号结束）；False = 起不来，调用方退回单进程。"""
    import socket as _socket
    import multiprocessing as _mp
    import signal as _signal
    try:
        sock = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
        sock.setsockopt(_socket.SOL_SOCKET, _socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen(2048)
    except OSError as e:
        print(f'[多进程] 监听 {host}:{port} 失败（{e}），改用单进程启动', flush=True)
        return False
    procs = []
    try:
        for i in range(count):
            p = _mp.Process(target=_worker_serve, args=(sock, threads, conn_limit, i), daemon=True)
            p.start()
            procs.append(p)
    except Exception as e:
        print(f'[多进程] 子进程启动失败（{e}），回退单进程', flush=True)
        for p in procs:
            try:
                p.terminate()
            except Exception:
                pass
        try:
            sock.close()
        except Exception:
            pass
        return False
    print(f'[多进程] 已启动 {count} 个工作进程，共享端口 {port}（每个 {threads} 线程）', flush=True)

    def _stop(*_a):
        for p in procs:
            try:
                p.terminate()
            except Exception:
                pass
        for p in procs:
            try:
                p.join(timeout=3)
            except Exception:
                pass
        raise SystemExit(0)

    for _sig in ('SIGINT', 'SIGTERM'):
        try:
            _signal.signal(getattr(_signal, _sig), _stop)
        except Exception:
            pass
    try:
        for p in procs:
            p.join()
    except KeyboardInterrupt:
        _stop()
    return True


if __name__ == '__main__':
    _startup_t0 = time.perf_counter()

    def _startup_stage(name):
        print(f'[启动计时] {name}: {time.perf_counter() - _startup_t0:.2f}s', flush=True)

    # ============================================================
    # v12.1.2 数据防护：启动时自动全库备份（保留最近 7 份）
    # v17.8.1.2：启动阶段只备份数据库（秒级）；13MB 级插件包/附件移到服务启动后后台打包，
    # 避免首次启动长时间无输出被误判为“卡死”。
    # v17.8.3.0：轻量备份不再遍历 uploads；表一致性校验、插件包/附件备份全部移到服务就绪后，
    # 保证“双击 → 登录页”这条路径只做必要初始化。
    # ============================================================
    print('[启动] 正在做数据库启动备份（通常 1 秒内）；插件包/附件与自检将在登录页出现后后台执行...', flush=True)
    try:
        if _startup_backup_worthwhile():
            ok, msg, _ = perform_backup('启动', heavy=False)
            if ok:
                print(f'[数据防护] 数据库启动备份完成：{msg}', flush=True)
        else:
            print('[数据防护] 当前还没有插件业务数据，跳过启动备份，避免生成会被误选的空备份组', flush=True)
    except Exception as e:
        print(f'[数据防护] 数据库启动备份失败（不影响启动）: {e}', flush=True)
    _startup_stage('数据库启动备份')
    # 初始化数据库（CREATE TABLE IF NOT EXISTS，兼容旧数据库）
    init_db()
    # v12.2.0 密码哈希化迁移：存量明文密码原地升级为哈希（幂等）
    migrate_plain_passwords()
    # 插件建表 + 增量迁移（必须在 init_db() 之后：全新库先有 users 表与种子，再执行 v6 角色升级等迁移）
    with app.app_context():
        plugin_system.init_plugin_tables()
        # v17.9.16.7：历史已发布版本中仍停在“验收通过/已发布”的需求，启动时自动转已关闭。
        try:
            from plugins.version_plan.routes import auto_close_all_released_demands
            _auto_closed = auto_close_all_released_demands()
            if _auto_closed:
                print('[自动闭环] 历史已发布版本自动关闭需求 %d 条' % _auto_closed, flush=True)
        except Exception as _e:
            print('[自动闭环] 历史需求同步失败（不影响启动）: %s' % _e, flush=True)
        # v13.0.0.1 启动自愈：外部插件库缺失/空库→从 data/_seed 恢复，并主动建表
        # （原实现要等用户首次打开插件页才建表，一旦库缺失，管理页会满屏"尚未建表"告警）
        try:
            _rep = plugin_system.ensure_external_plugin_tables()
            for _r in _rep:
                print(f'[插件自愈] {_r}')
        except Exception as e:
            print(f'[插件自愈] 执行异常（不影响启动）: {e}')
        if '--selfcheck' in sys.argv:
            print('='*60)
            print('  自检报告 v13.0.0.9')
            print('='*60)
            try:
                import sqlite3 as _sq
                _db = _sq.connect(app.config['DATABASE'])
                for _r in _db.execute("SELECT id, name, enabled, install_type FROM plugin_registry "
                                      "WHERE id IN ('demand_order','version_plan','dept_testing',"
                                      "'univer_sheet','wbs','release_archive') "
                                      "ORDER BY id").fetchall():
                    print('  插件 %-16s 启用=%s  接入方式=%s' % (_r[0], '是' if _r[2] else '否(导航会隐藏)',
                                                              _r[3]))
                _db.close()
                _dd = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')
                for _f in sorted(os.listdir(_dd)):
                    if _f.endswith('.db'):
                        _p2 = os.path.join(_dd, _f)
                        _c = _sq.connect(_p2)
                        _n = len(_c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall())
                        _c.close()
                        print('  库文件 %-28s %8d 字节  %d 张表' % (_f, os.path.getsize(_p2), _n))
            except Exception as e:
                print('  [自检] 读取状态失败：%s' % e)
            try:
                _w, _i = plugin_system.check_plugin_tables_integrity()
                print('[自检] 表一致性告警 %d 条，提示 %d 条' % (len(_w), len(_i)))
                for _x in _w[:5]:
                    print('  - ' + _x)
            except Exception as e:
                print('[自检] 校验异常：%s' % e)
            print('[自检] 完成。若仍有告警，请把上面内容截图给技术同学。')
            sys.exit(0)
        # v17.8.3.0：表一致性校验改为服务就绪后后台执行，不再挡在登录页前面。
    _startup_stage('插件建表与自愈')
    host, port, debug, https_mode, cli_workers = get_config()
    # v17.9.13.0：邮件提醒后台扫描/发送。只发“新待办一次入口提醒”，
    # 频率由 email_settings 里的保险丝控制；未启用时线程空转，不产生任何邮件。
    # debug 模式下只让 reloader 子进程启动，避免父进程也扫一遍造成重复队列。
    if (not debug) or os.environ.get('WERKZEUG_RUN_MAIN') == 'true':
        try:
            email_service.start_worker(app)
        except Exception as e:
            print(f'[邮件提醒] 后台线程启动失败（不影响主服务）: {e}', flush=True)
    _startup_stage('配置读取')

    # v13.0.0.1 端口占用自动顺延：避免"新版没起来、浏览器还在看旧的"这种假故障
    def _port_free(p):
        import socket
        sk = socket.socket()
        sk.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sk.bind(('127.0.0.1', p))
            return True
        except OSError:
            return False
        finally:
            sk.close()

    if not _port_free(port):
        _base = port
        _switched = False
        for _cand in range(_base + 1, _base + 11):
            if _port_free(_cand):
                port = _cand
                _switched = True
                break
        if _switched:
            print('='*60)
            print(f'  [注意] 端口 {_base} 已被占用（多半是上次没关掉的旧窗口还在跑）。')
            print(f'  本次自动改用端口 {port}，请用下面显示的新地址访问。')
            print('  建议关掉多余的旧窗口，避免两个实例同时改同一份数据。')
            print('='*60)
        else:
            print(f'  [错误] 端口 {_base}-{_base+10} 全部被占用，请关闭旧窗口后重试。')
            sys.exit(1)

    print('='*60)
    print(f'  数据目录: {os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")}')
    print('  业务高效运转系统')
    if https_mode:
        print(f'  本机访问: https://127.0.0.1:{port}  （自签证书，浏览器首次访问需点「高级→继续前往」）')
        print(f'  内网访问: https://<本机IP>:{port}')
    else:
        print(f'  本机访问: http://127.0.0.1:{port}')
        print(f'  内网访问: http://<本机IP>:{port}')
    print(f'  调试模式: {"开启(Flask开发服务器)" if debug else "关闭(waitress生产服务器)"}')
    print('  端口配置: 命令行--port > 环境变量BUSINESS_PORT > config.py > 默认5000')
    print('='*60)
    # v12.1.0 便携版：服务真正就绪后再自动打开浏览器。
    # v17.8.1.1 修复：首次启动要先做数据备份，可能 20 秒以上；原来固定 2 秒打开，
    # 浏览器会先报“无法访问”，用户误以为启动失败。改为轮询端口，就绪后再打开。
    try:
        import threading, webbrowser, socket, time as _time
        _server_ready = threading.Event()

        def _open_browser_when_ready():
            scheme = 'https' if https_mode else 'http'
            deadline = _time.time() + 120
            while _time.time() < deadline:
                try:
                    with socket.create_connection(('127.0.0.1', port), timeout=1):
                        break
                except OSError:
                    _time.sleep(0.5)
            else:
                print(f'[提示] 等待服务就绪超时，请手动访问 {scheme}://127.0.0.1:{port}', flush=True)
                return
            _server_ready.set()
            print(f'[启动计时] 服务已就绪: {time.perf_counter() - _startup_t0:.2f}s', flush=True)
            try:
                webbrowser.open('%s://127.0.0.1:%d' % (scheme, port))
            except Exception:
                pass

        threading.Thread(target=_open_browser_when_ready, daemon=True).start()

        # v17.8.3.0：服务真的能连上之后再做维护，避免和登录页抢磁盘/CPU。
        # 1) 表一致性校验（只读诊断，不再挡启动）；2) 完整备份默认每周最多一次。
        def _background_startup_tasks():
            _server_ready.wait(timeout=120)
            _time.sleep(2)
            try:
                with app.app_context():
                    _warns, _infos = plugin_system.check_plugin_tables_integrity()
                    _pdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'plugins')
                    for w in _warns:
                        # 历史库里可能留着已卸载插件的登记表；插件目录都不在了就不再刷警告。
                        if w.startswith('插件「') and '」' in w:
                            _pid = w.split('「', 1)[1].split('」', 1)[0]
                            if not os.path.isdir(os.path.join(_pdir, _pid)):
                                continue
                        print(f'[插件表校验·警告] {w}', flush=True)
            except Exception as e:
                print(f'[插件表校验] 执行异常（不影响启动）: {e}', flush=True)
            _time.sleep(120)  # v17.9.49.0：首屏/登录高峰过去后再动备份
            bdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'backups')
            if not _startup_backup_worthwhile():
                print('[数据防护] 当前还没有插件业务数据，跳过完整备份，避免生成空备份组', flush=True)
                return
            if not _heavy_backup_due(bdir):
                print('[数据防护] 本周已完成完整备份，本次跳过插件包/附件打包。', flush=True)
                return
            # v17.9.48.0：等到没人用的时候再打包附件，别和用户抢磁盘。
            _waited = 0.0
            _limit = 1800.0
            while _waited < _limit and _idle_seconds() < 60:
                _time.sleep(3)
                _waited += 3
            _bt = _time.time()
            try:
                ok, msg, _ = perform_backup('启动', heavy=True)
                if ok:
                    _mark_heavy_backup_done(bdir)
                    print(f'[数据防护] 后台完整备份完成（耗时 %.1fs）：{msg}'
                          % (_time.time() - _bt), flush=True)
            except Exception as e:
                print(f'[数据防护] 后台完整备份失败（不影响使用）: {e}', flush=True)

        threading.Thread(target=_background_startup_tasks, daemon=True).start()
    except Exception:
        pass
    if https_mode:
        # v12660 HTTPS 模式：自签证书，EDR 不解密 HTTPS 响应，明文扫描/净化全部绕开。
        # 生产用 werkzeug make_server（多线程）承载，单机内网 50-80 人规模足够。
        import ssl as _ssl
        cert_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'cert')
        crt_path = os.path.join(cert_dir, 'server.crt')
        key_path = os.path.join(cert_dir, 'server.key')
        if not (os.path.isfile(crt_path) and os.path.isfile(key_path)):
            print('[错误] 未找到自签证书 app/cert/server.crt / server.key，无法启动 HTTPS 模式。')
            print('       请改用普通模式启动: python.exe app.py')
            sys.exit(1)
        ctx = _ssl.SSLContext(_ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(crt_path, key_path)
        from werkzeug.serving import make_server
        print(f'  HTTPS 生产服务器启动中... 端口 {port}（自签证书，EDR 不解密即不净化）')
        print('  按 Ctrl+C 停止服务')
        print('='*60)
        make_server(host, port, app, threaded=True, ssl_context=ctx).serve_forever()
    elif debug:
        app.run(host=host, port=port, debug=True)
    else:
        from waitress import serve
        from config import WAITRESS_THREADS, WAITRESS_CONNECTION_LIMIT
        # 压测/突发流量时 waitress 会对每条排队请求打一行 queue depth，几秒就能刷满日志。
        # 只对 queue logger 做 5 秒限流；waitress 的异常和服务错误仍原样保留。
        import logging as _logging
        import time as _lt
        class _QueueLogRateLimit(_logging.Filter):
            _last = 0.0
            _suppressed = 0
            def filter(self, record):
                now = _lt.monotonic()
                if now - self._last < 5.0:
                    self._suppressed += 1
                    return False
                if self._suppressed:
                    record.msg = str(record.msg) + '（近 5 秒另有 %d 条同类排队告警已折叠）' % self._suppressed
                    record.args = ()
                    self._suppressed = 0
                self._last = now
                return True
        _logging.getLogger('waitress.queue').addFilter(_QueueLogRateLimit())
        # v17.9.6.0：并发参数放回 config.py，默认 32 线程/200 连接；
        # 列表已分页，线程不再用来掩盖全量读取。
        workers = max(8, int(WAITRESS_THREADS or 16))
        conn_limit = max(50, int(WAITRESS_CONNECTION_LIMIT or 100))
        # v17.9.43.0：默认按核数开进程（1~4）。--workers 1 可强制单进程。
        _cpu = os.cpu_count() or 1
        try:
            proc_n = int(cli_workers) if cli_workers not in (None, '') else int(os.environ.get('BUSINESS_WORKERS') or 0)
        except Exception:
            proc_n = 0
        if proc_n <= 0:
            proc_n = max(1, min(4, _cpu))  # v17.9.49.0：进程数保留按核数(1~4)，线程数由 32 降到 16
        proc_n = max(1, min(8, proc_n))
        print(f'  waitress生产服务器启动中... 进程数: {proc_n}，每进程线程数: {workers}，连接上限: {conn_limit}')
        print('  按 Ctrl+C 停止服务')
        print('='*60)
        # 空闲连接不能无限占着 waitress 的 select 句柄：默认 120 秒会把 200 个连接槽
        # 全部压在服务端，60 人同时刷新时新请求只能排队，极端情况下还会触发
        # “filedescriptor out of range in select()”。20 秒足够浏览器 keep-alive，
        # 又能及时回收空闲连接；连接上限由 config.py 控制。
        if proc_n > 1 and _serve_multiprocess(host, port, workers, conn_limit, proc_n):
            pass
        else:
            serve(app, host=host, port=port, threads=workers, connection_limit=conn_limit,
                  channel_timeout=20)
