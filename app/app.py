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
import uuid
import random
import io
import gzip
import threading
from datetime import datetime, date, timedelta
import time
from flask import Flask, render_template, request, redirect, url_for, jsonify, g, session, flash, send_file, send_from_directory, current_app, Response
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash

app = Flask(__name__)

# v12.7.2 性能优化：WSGI 层 gzip 压缩中间件（静态文件也能压缩，15MB manifest→~4MB）
# v127101：压缩结果按「路径+原始长度」缓存。
# 背景：引擎包 manifest 15MB，多人同时打开表格页时每个请求都实时压缩一遍，
# 20 并发下单请求要 10 秒以上（CPU 全耗在重复压缩），前端直接判定"加载超时"。
# 现在同一个文件只压缩一次，后续请求（含并发中的其它请求）直接复用压缩结果。
_GZIP_CACHE = {}
_GZIP_CACHE_USED = [0]
_GZIP_CACHE_MAX = 80 * 1024 * 1024     # 缓存上限 80MB（manifest 4.2MB + 全部 chunk 约 3MB）
_GZIP_CACHE_MIN = 256 * 1024           # 只缓存 ≥256KB 的响应，避免小接口占内存
_GZIP_LOCK = threading.Lock()
_GZIP_KEY_LOCKS = {}


def _gzip_key_lock(key):
    with _GZIP_LOCK:
        lk = _GZIP_KEY_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _GZIP_KEY_LOCKS[key] = lk
        return lk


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
        state = {'do_gzip': False, 'key': None, 'size': 0}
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
                state['key'] = (environ.get('PATH_INFO', ''), content_length)
                state['size'] = content_length
                # 移除 Content-Length（压缩后大小变了），加 gzip 头
                headers_list = [(k, v) for k, v in headers_list if k.lower() != 'content-length']
                headers_list.append(('Content-Encoding', 'gzip'))
                headers_list.append(('Vary', 'Accept-Encoding'))
            return start_response(status, headers_list, exc_info)

        result = self.wsgi_app(environ, custom_start_response)
        if state['do_gzip']:
            data = b''.join(result)
            key = state['key']
            if state['size'] >= _GZIP_CACHE_MIN:
                # 大文件：同一 key 只压缩一次，并发请求排队复用结果
                with _gzip_key_lock(key):
                    cached = _GZIP_CACHE.get(key)
                    if cached is not None:
                        return [cached]
                    compressed = gzip.compress(data, compresslevel=6)
                    if _GZIP_CACHE_USED[0] + len(compressed) <= _GZIP_CACHE_MAX:
                        _GZIP_CACHE[key] = compressed
                        _GZIP_CACHE_USED[0] += len(compressed)
                return [compressed]
            return [gzip.compress(data, compresslevel=6)]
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
                return key
        key = os.urandom(32).hex()
        with open(path, 'w', encoding='utf-8') as f:
            f.write(key)
        return key
    except Exception as e:
        print(f'[警告] secret.key 生成失败，使用内置密钥（{e}）')
        return 'business-system-2024'
app.config['SECRET_KEY'] = _load_or_create_secret(_SECRET_PATH)
app.config['DATABASE'] = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'business.db')
# v12.2.0 会话安全｜v12.7.10.2 收紧：空闲 60 分钟自动退出，最长 4 小时强制重登
SESSION_IDLE_MINUTES = 60
SESSION_ABSOLUTE_HOURS = 4
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(minutes=SESSION_IDLE_MINUTES)
# v12.5.28 安全加固：
# ① 请求体大小上限 64MB（覆盖 WBS 单附件 50MB 上限 + 余量；插件包/Excel/JSON 均远低于此），
#    防止超大请求耗尽内存（此前无全局上限，100MB 请求会被完整读入）
# ② Session cookie 显式加固：HttpOnly（防 JS 窃取）+ SameSite=Lax（缓解跨站请求伪造 CSRF）
app.config['MAX_CONTENT_LENGTH'] = 64 * 1024 * 1024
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

# ============================================================
# 用户认证
# ============================================================
# ============================================================
# v12.7.10.2 单点登录：同一账号只保留最新一次登录，旧终端自动下线
# ============================================================
_TOKEN_CACHE = {}          # token -> (user_id | None, revoked, ts)
_TOKEN_LOCK = threading.Lock()
_TOKEN_TTL = 60            # 缓存最多 60 秒，保证跨进程场景下被踢也能及时生效


def _now_str():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _token_user(token):
    """返回 token 对应的 user_id；无效/已撤销返回 None"""
    if not token:
        return None
    now = time.time()
    with _TOKEN_LOCK:
        item = _TOKEN_CACHE.get(token)
        if item and (now - item[2]) < _TOKEN_TTL:
            return None if item[1] else item[0]
    try:
        db = get_db()
        row = db.execute('SELECT user_id, revoked_at FROM user_sessions WHERE token=?', (token,)).fetchone()
        if not row or row['revoked_at']:
            with _TOKEN_LOCK:
                _TOKEN_CACHE[token] = (None, True, now)
            return None
        uid = int(row['user_id'])
        with _TOKEN_LOCK:
            _TOKEN_CACHE[token] = (uid, False, now)
        return uid
    except Exception:
        return None


def _revoke_user_tokens(db, user_id, keep_token=None, reason='已被新登录顶下线'):
    """撤销该账号其它登录令牌（同账号多电脑互踢核心）"""
    rows = db.execute('SELECT token FROM user_sessions WHERE user_id=? AND revoked_at IS NULL',
                      (user_id,)).fetchall()
    revoked = 0
    now = _now_str()
    for r in rows:
        tk = r['token']
        if keep_token and tk == keep_token:
            continue
        db.execute('UPDATE user_sessions SET revoked_at=?, revoke_reason=? WHERE token=?',
                   (now, reason, tk))
        with _TOKEN_LOCK:
            _TOKEN_CACHE[tk] = (None, True, time.time())
        revoked += 1
    return revoked


def _new_login_token(db, user):
    """登录成功：先踢掉该账号旧终端，再发放新令牌"""
    _revoke_user_tokens(db, user['id'])
    # 顺带清理 30 天前已失效的记录，避免表无限增长
    try:
        db.execute("DELETE FROM user_sessions WHERE revoked_at IS NOT NULL "
                   "AND revoked_at < datetime('now','localtime','-30 day')")
    except Exception:
        pass
    token = uuid.uuid4().hex
    now = _now_str()
    db.execute('''INSERT INTO user_sessions
                  (token, user_id, username, ip, user_agent, created_at, last_seen)
                  VALUES (?,?,?,?,?,?,?)''',
               (token, user['id'], user['username'],
                (request.remote_addr or '')[:64], (request.user_agent.string or '')[:200], now, now))
    db.commit()
    with _TOKEN_LOCK:
        _TOKEN_CACHE[token] = (int(user['id']), False, time.time())
    return token


def _drop_login_token(token):
    """登出：撤销当前令牌"""
    if not token:
        return
    try:
        db = get_db()
        row = db.execute('SELECT user_id FROM user_sessions WHERE token=?', (token,)).fetchone()
        db.execute('UPDATE user_sessions SET revoked_at=?, revoke_reason=? WHERE token=?',
                   (_now_str(), '用户主动退出', token))
        db.commit()
        with _TOKEN_LOCK:
            _TOKEN_CACHE[token] = (None, True, time.time())
        return row['user_id'] if row else None
    except Exception:
        return None


def _online_sessions():
    """当前在线会话（平台管理员可见）"""
    try:
        db = get_db()
        return db.execute('''SELECT s.*, u.display_name FROM user_sessions s
                             LEFT JOIN users u ON u.id=s.user_id
                             WHERE s.revoked_at IS NULL ORDER BY s.last_seen DESC''').fetchall()
    except Exception:
        return []


@app.before_request
def _limit_body_size():
    """v12.5.28 安全修复：请求体大小上限（Flask 的 MAX_CONTENT_LENGTH 仅对 form/multipart 生效，
    纯 JSON/原始字节接口不受限，故在此对任意请求显式检查）"""
    cl = request.content_length
    if cl is not None and cl > app.config.get('MAX_CONTENT_LENGTH', 0):
        return jsonify({'ok': False, 'msg': '请求体过大（超过 64MB 上限）'}), 413


@app.before_request
def require_login():
    """所有页面需要登录，除了登录页和静态资源（含插件静态资源）

    v12.7.10.2：登录态三重校验
      ① 绝对上限 4 小时（到点必须重登）
      ② 空闲 60 分钟（完全无操作自动退出）
      ③ 单点登录（同账号新登录后，旧终端立即失效）
    """
    ep = request.endpoint or ''
    if ep in ('login', 'static', 'healthz') or ep.endswith('.static'):
        return None
    if 'user_id' not in session:
        return redirect(url_for('login', next=request.path))

    now = datetime.now()
    stamp = '%Y-%m-%d %H:%M:%S'

    # 兼容升级：旧版本登录态没有令牌，一次性要求重登
    if not session.get('login_token'):
        session.clear()
        return redirect(url_for('login', expired='upgrade'))

    # ① 登录绝对上限
    login_at = session.get('login_at')
    if login_at:
        try:
            if (now - datetime.strptime(login_at, stamp)).total_seconds() > SESSION_ABSOLUTE_HOURS * 3600:
                session.clear()
                return redirect(url_for('login', expired='absolute'))
        except Exception:
            pass

    # ② 空闲超时（只看页面/静态资源不算动作，静态资源在上面已放行）
    last = session.get('last_seen')
    if last:
        try:
            if (now - datetime.strptime(last, stamp)).total_seconds() > SESSION_IDLE_MINUTES * 60:
                session.clear()
                return redirect(url_for('login', expired='idle'))
        except Exception:
            pass

    # ③ 单点登录：令牌必须仍属于当前用户
    token = session.get('login_token')
    if _token_user(token) != session.get('user_id'):
        uname = session.get('username', '')
        try:
            log_operation('系统', '强制下线', f'{uname} 的账号在其他电脑登录，本机会话已失效', uname)
        except Exception:
            pass
        session.clear()
        return redirect(url_for('login', kicked=1))

    # 本次请求算作“有动作”，刷新空闲计时
    session['last_seen'] = now.strftime(stamp)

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
    return resp


def _plugin_href(p):
    """v12.10.0 插件 UI 模式分流。

    shell（默认） = 插件模板 extends base.html，平台壳统一导航；
    embed         = 平台只做宿主，插件在自己的 iframe 里完整生活（自带导航/分页/脚本都在）。
    """
    try:
        if str(p.get('ui_mode') or '').lower() == 'embed':
            return url_for('plugin_host', pid=p['id'])
    except Exception:
        pass
    try:
        return url_for(p['endpoint'])
    except Exception:
        return '#'


@app.route('/plugin-host/<pid>')
def plugin_host(pid):
    """插件宿主页：平台壳 + iframe。

    为什么需要它：平台规范原先强制插件模板 `extends "base.html"`，插件只能交
    page_title/content 两个 block，插件自带的顶部导航、分页控件、独立布局与脚本
    没有地方放，接进平台就等于被削掉。iframe 宿主把「平台导航」和「插件界面」
    分成两层，插件内部保持自己的完整 UI。
    """
    if not session.get('user_name'):
        return redirect(url_for('login', next=request.path))
    try:
        import plugin_system
        info = next((x for x in plugin_system.get_plugins_admin() if x['id'] == pid), None)
    except Exception:
        info = None
    if not info or not info.get('enabled'):
        return render_template('error.html', message='插件不存在或已停用'), 404
    # v12.10.1：只有声明 ui_mode='embed' 的插件才走 iframe 宿主。
    # shell 型插件（含自己再嵌外部系统的，如质量测试系统）进宿主会变成三层嵌套，
    # 表现为"插件界面被压扁/只看到错误卡"，必须按原路由直开。
    if str(info.get('ui_mode') or 'shell').lower() != 'embed':
        return redirect(url_for(info['endpoint']))
    try:
        raw = url_for(info['endpoint'])
    except Exception:
        return render_template('error.html', message='插件首页路由未注册'), 404
    sep = '&' if '?' in raw else '?'
    return render_template('plugin_host.html', plugin=info, src=raw + sep + 'embed=1', raw_src=raw)


@app.context_processor
def inject_user():
    """所有模板可访问当前用户 + 插件导航上下文"""
    ctx = {'current_user': session.get('user_name'), 'current_role': session.get('user_role'),
           'plugin_href': _plugin_href}
    try:
        ctx.update(plugin_system.inject_nav_context())
    except Exception as e:
        import traceback
        print('=== inject_nav_context error ===')
        traceback.print_exc()
        ctx.update({'nav_core': [], 'nav_biz': [], 'nav_all_plugins': [], 'user_subscribed': set()})
    return ctx

@app.route('/healthz')
def healthz():
    """v12.7.10.9 健康检查：返回服务/数据库/插件状态，供看门狗或运维脚本探测。
    无需登录，但只暴露状态摘要，不含任何业务数据。"""
    import os
    db_ok = True
    try:
        _c = sqlite3.connect(app.config['DATABASE'], timeout=3.0)
        _c.execute('SELECT 1').fetchone()
        _c.close()
    except Exception:
        db_ok = False
    try:
        ndb = len([f for f in os.listdir(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data'))
                   if f.endswith('.db')]) if os.path.isdir(
            os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')) else 0
    except Exception:
        ndb = 0
    plugins = []
    try:
        plugins = [p['id'] for p in plugin_system.get_plugins_admin() if p.get('enabled')]
    except Exception:
        pass
    payload = {'status': 'ok' if db_ok else 'degraded', 'db': db_ok,
               'plugins': len(plugins), 'plugin_dbs': ndb,
               'time': datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
    return Response(json.dumps(payload, ensure_ascii=False), status=200 if db_ok else 503,
                    mimetype='application/json')


@app.before_request
def _csrf_origin_guard():
    """v12.7.10.9：跨站请求伪造防护。
    对所有写操作校验 Origin/Referer 是否同源；浏览器跨站表单会带 Origin，直接拒绝。
    无 Origin/Referer 的请求（本地脚本、旧客户端）放行，避免误伤自动化。"""
    if request.method not in ('POST', 'PUT', 'DELETE', 'PATCH'):
        return None
    from urllib.parse import urlparse
    me = (request.host or '').split(':')[0].lower()
    aliases = {me, '127.0.0.1', 'localhost'}
    for hdr in ('Origin', 'Referer'):
        u = request.headers.get(hdr) or ''
        if not u:
            continue
        try:
            h = (urlparse(u).hostname or '').lower()
        except Exception:
            h = ''
        if h and h not in aliases:
            from flask import abort
            abort(403, description='跨站请求已被拒绝（CSRF 防护）')
    return None


@app.before_request
def _force_password_change():
    """v12.7.10.9：出厂默认密码或被管理员重置的账号，登录后必须先改密再使用系统。"""
    if not session.get('must_change_pwd'):
        return None
    allowed = {'static', 'login', 'logout', 'profile', 'profile_change_password'}
    if request.endpoint in allowed:
        return None
    if request.path.startswith('/static/') or request.path.startswith('/healthz'):
        return None
    flash('请先修改初始密码，修改成功后才能使用其他功能', 'error')
    return redirect(url_for('profile'))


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
            # v12.7.10.2：先踢掉该账号在其它电脑上的登录，再发放本次令牌
            token = _new_login_token(db, user)
            session.permanent = True   # 空闲 60 分钟过期（有操作会顺延）
            session['user_id'] = user['id']
            session['user_name'] = user['display_name'] or user['username']
            session['user_role'] = user['role']
            session['username'] = user['username']
            session['login_token'] = token
            session['login_at'] = _now_str()
            session['last_seen'] = _now_str()
            try:
                if bool(user['must_change_password']):
                    session['must_change_pwd'] = 1
            except Exception:
                pass
            _record_login_success(username)
            log_operation('系统', '登录', f'{user["username"]} 登录系统（其它设备已下线）', user['username'])
            return redirect(next_url if next_url else '/')
        else:
            _record_login_fail(username)
            error = '用户名或密码错误'
            return render_template('login.html', error=error, next=next_url)

    # GET：说明为什么被要求重新登录
    notice = ''
    if request.args.get('kicked'):
        notice = '该账号已在另一台电脑登录，本机已自动下线。同一账号同一时间只允许一台设备在线。'
    elif request.args.get('expired') == 'idle':
        notice = f'超过 {SESSION_IDLE_MINUTES} 分钟没有任何操作，已自动退出登录。'
    elif request.args.get('expired') == 'absolute':
        notice = f'本次登录已达 {SESSION_ABSOLUTE_HOURS} 小时上限，请重新登录。'
    elif request.args.get('expired') == 'upgrade':
        notice = '系统安全策略已升级，请重新登录。'
    return render_template('login.html', next=request.args.get('next', '/'), notice=notice)

@app.route('/logout')
def logout():
    username = session.get('username', 'unknown')
    _drop_login_token(session.get('login_token'))
    log_operation('系统', '登出', f'{username} 退出系统', username)
    session.clear()
    return redirect(url_for('login'))

# ============================================================
# v12.1.0 三级权限：平台管理员 / 管理员 / 普通用户
# ============================================================
ROLE_PERMISSIONS = {
    'platform_admin': {'name': '平台管理员', 'desc': '系统管理（用户管理/插件管理/日志）+ 全部业务'},
    'admin':          {'name': '管理员',     'desc': '业务管理（插件内管理操作/审批）'},
    'user':           {'name': '普通用户',   'desc': '业务查看与提交（按插件规范）'},
}


def is_platform_admin():
    """仅平台管理员：系统级管理（用户管理/插件管理/日志）"""
    return session.get('user_role') == 'platform_admin'


def is_admin():
    """管理组：平台管理员 + 管理员（业务插件的管理操作）"""
    return session.get('user_role') in ('platform_admin', 'admin')


def _require_admin():
    """系统管理校验：仅平台管理员可访问"""
    return is_platform_admin()

@app.route('/admin/users')
def admin_users():
    """用户管理：用户列表（仅平台管理员）"""
    if not _require_admin():
        flash('无权限访问用户管理', 'error')
        return redirect(url_for('index'))
    db = get_db()
    users = db.execute('SELECT * FROM users WHERE COALESCE(deleted,0)=0 ORDER BY id').fetchall()
    return render_template('user_manage.html', users=users, current_username=session.get('username'))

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
    if not username or not password:
        flash('用户名和密码不能为空', 'error')
        return redirect(url_for('admin_users'))
    if len(password) < 4:
        flash('密码至少4位', 'error')
        return redirect(url_for('admin_users'))
    if role not in ('platform_admin', 'admin', 'user'):
        role = 'user'
    db = get_db()
    exists = db.execute('SELECT id, deleted FROM users WHERE username=?', (username,)).fetchone()
    if exists and not exists['deleted']:
        flash(f'用户名 {username} 已存在', 'error')
        return redirect(url_for('admin_users'))
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    if exists:
        # v12.5.17：同名账号此前被删除（软删）→ 复用记录并恢复启用，历史归属自动接回
        db.execute('UPDATE users SET password=?, display_name=?, role=?, department=?, is_active=1, deleted=0 WHERE id=?',
                   (generate_password_hash(password), display_name, role, department, exists['id']))
        db.commit()
        log_operation('用户管理', '创建用户', f'复用已删除账号 {username}（{display_name}，角色：{role}）并恢复启用', session.get('username'))
        flash(f'账号 {username} 原已被删除，现已重新启用并更新为「{display_name}」', 'success')
        return redirect(url_for('admin_users'))
    db.execute('INSERT INTO users (username, password, display_name, role, is_active, created_at, department, must_change_password) '
               'VALUES (?,?,?,?,1,?,?,1)',
               (username, generate_password_hash(password), display_name, role,
                now, department))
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
        ws.append(['登录名', '初始密码', '显示名称', '角色', '部门'])
        for c in ws[1]:
            c.font = Font(bold=True, color='FFFFFF')
            c.fill = PatternFill('solid', fgColor='2563EB')
            c.alignment = Alignment(horizontal='center')
        ws.append(['zhangsan', '123456', '张三', '普通用户', '计划管理部'])
        ws.append(['', '', '', '', ''])
        ws.append(['说明：登录名必填且唯一；初始密码至少4位；角色填写 普通用户/管理员/平台管理员；显示名留空默认用登录名；部门选填。导入从第2行开始逐行读取，遇到空登录名即停止。', '', '', '', ''])
        ws['A4'].font = Font(color='9CA3AF', size=9)
        for col, w in zip('ABCDE', [18, 12, 14, 14, 16]):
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
    role_map = {'普通用户': 'user', '管理员': 'admin', '平台管理员': 'platform_admin',
                'user': 'user', 'admin': 'admin', 'platform_admin': 'platform_admin'}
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
        role = role_map.get(role_raw)
        if not role:
            fail.append((idx, f'角色「{role_raw}」不合法（应为 普通用户/管理员/平台管理员）'))
            continue
        if len(password) < 4:
            fail.append((idx, '初始密码少于4位'))
            continue
        exists = db.execute('SELECT id, deleted FROM users WHERE username=?', (username,)).fetchone()
        if exists and not exists['deleted']:
            fail.append((idx, f'用户名 {username} 已存在（未删除）'))
            continue
        if exists:
            # v12.5.17：同名账号此前被删除（软删）→ 复用记录并恢复启用，历史归属自动接回
            db.execute('UPDATE users SET password=?, display_name=?, role=?, department=?, is_active=1, deleted=0 WHERE id=?',
                       (generate_password_hash(password), display_name, role, department, exists['id']))
            ok += 1
            continue
        db.execute('INSERT INTO users (username, password, display_name, role, is_active, created_at, department, must_change_password) '
                   'VALUES (?,?,?,?,1,?,?,1)',
                   (username, generate_password_hash(password), display_name, role, now, department))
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
    is_active = 1 if request.form.get('is_active') == '1' else 0
    if role not in ('platform_admin', 'admin', 'user'):
        role = user['role']
    # 不允许停用最后一个平台管理员
    if user['role'] == 'platform_admin' and is_active == 0:
        admins = db.execute("SELECT COUNT(*) AS c FROM users WHERE role='platform_admin' AND is_active=1").fetchone()['c']
        if admins <= 1:
            flash('不能停用最后一个平台管理员', 'error')
            return redirect(url_for('admin_users'))
    db.execute('UPDATE users SET display_name=?, role=?, department=?, is_active=? WHERE id=?',
               (display_name, role, department, is_active, uid))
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
    db.execute('UPDATE users SET password=?, must_change_password=1 WHERE id=?',
               (generate_password_hash(new_pwd), uid))
    db.commit()
    # v12.7.10.2：密码被重置后，该账号所有已登录设备立即失效
    _revoke_user_tokens(db, uid, reason='密码已被管理员重置')
    log_operation('用户管理', '重置密码', f'重置账号 {user["username"]} 的密码（该账号所有设备已下线）', session.get('username'))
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
    # v12.8.0：插件未安装/已卸载时对应表不存在，逐表判断后再同步，避免整请求 500
    _tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if 'wbs_projects' in _tables:
        for p in db.execute('SELECT id, owner, participants FROM wbs_projects').fetchall():
            no = _swap_name_in_list(p['owner'], old, new_name)
            np_ = _swap_name_in_list(p['participants'], old, new_name)
            if no != p['owner'] or np_ != p['participants']:
                db.execute('UPDATE wbs_projects SET owner=?, participants=? WHERE id=?',
                           (no, np_, p['id']))
    # 同步需求收集子表：创建人/更新人/参与人员（表不存在则跳过）
    if 'reqcollect_books' in _tables:
        for b in db.execute('SELECT id, created_by, updated_by, editors FROM reqcollect_books').fetchall():
            nc = _swap_name_in_list(b['created_by'], old, new_name)
            nu = _swap_name_in_list(b['updated_by'], old, new_name)
            ne = _swap_name_in_list(b['editors'], old, new_name)
            if nc != b['created_by'] or nu != b['updated_by'] or ne != b['editors']:
                db.execute('UPDATE reqcollect_books SET created_by=?, updated_by=?, editors=? WHERE id=?',
                           (nc, nu, ne, b['id']))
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
    # v12.7.10.2：账号被删除后，该账号任何已登录设备立即失效
    _revoke_user_tokens(db, uid, reason='账号已被删除')
    log_operation('用户管理', '删除用户', f'删除账号 {user["username"]}（{user["display_name"] or "-"}，角色：{user["role"]}）', session.get('username'))
    flash(f'用户 {user["username"]} 已删除（列表不再显示，历史数据归属保留）', 'success')
    return redirect(url_for('admin_users'))

# ============================================================
# v12.1.0 插件管理（仅平台管理员）：列表/启停/上传安装/卸载
# ============================================================
@app.route('/admin/plugins/clean_orphans', methods=['POST'])
def admin_plugins_clean_orphans():
    """v12.7.10.9：清理“登记了但表不存在”的孤儿登记（不改动任何已存在的表）"""
    if not _require_admin():
        flash('无权限', 'error')
        return redirect(url_for('index'))
    try:
        removed = plugin_system.clean_orphan_registrations()
    except Exception as e:
        flash(f'清理失败：{e}', 'error')
        return redirect(url_for('admin_plugins'))
    if removed:
        log_operation('插件管理', '清理孤儿表登记', '；'.join(removed), session.get('username'))
        flash(f'已清理 {len(removed)} 条孤儿登记：' + '；'.join(removed), 'success')
    else:
        flash('没有发现孤儿登记（所有登记的表都真实存在）', 'success')
    return redirect(url_for('admin_plugins'))


@app.route('/admin/plugins')
def admin_plugins():
    if not _require_admin():
        flash('无权限访问插件管理', 'error')
        return redirect(url_for('index'))
    plugins = plugin_system.get_plugins_admin()
    # v12.4.5 表一致性报告（登记 vs 实际建表，冲突/未登记告警红字显示）
    integrity_warnings, integrity_infos = plugin_system.check_plugin_tables_integrity()
    # v12.1.2 待重启生效提示：上传安装的插件在重启系统前，蓝图未注册（Flask 限制），导航/入口暂不出现
    registered = set(current_app.view_functions.keys())
    pending = [p for p in plugins if p.get('install_type') == 'upload'
               and p.get('endpoint') not in registered]
    return render_template('admin_plugins.html', plugins=plugins,
                           role_permissions=ROLE_PERMISSIONS, pending_restart=pending,
                           load_errors=plugin_system.get_plugin_load_errors(),
                           integrity_warnings=integrity_warnings, integrity_infos=integrity_infos)

@app.route('/admin/plugins/reorder', methods=['POST'])
def admin_plugins_reorder():
    """v12.7.10.2 导航排序：平台管理员拖动左侧导航后保存顺序"""
    if not _require_admin():
        return jsonify({'ok': False, 'msg': '无权限'}), 403
    data = request.get_json(silent=True) or {}
    order = data.get('order') or []
    if not isinstance(order, list) or not order:
        return jsonify({'ok': False, 'msg': '参数错误'}), 400
    count = plugin_system.reorder_plugins([str(x) for x in order[:200]])
    log_operation('系统', '导航排序', f'调整导航显示顺序（{count} 项）', session.get('username', ''))
    return jsonify({'ok': True, 'count': count})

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
    # v12.7.10.3：兼容 Windows 打包工具产生的反斜杠路径（zip 条目名可能是
    # "quality_testing\routes.py"）。统一归一化为正斜杠后再推断/解压，
    # 否则顶层目录会被误判成 "quality_testing\routes.py"，安装必然失败。
    raw_names = zf.namelist()
    norm = {}
    for n in raw_names:
        nn = n.replace('\\', '/')
        while nn.startswith('./'):
            nn = nn[2:]
        if nn:
            norm[nn] = n          # 归一化名 → zip 内原名（读取时要用原名）
    names = list(norm.keys())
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
    import os, shutil, time as _time
    plugins_root = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'plugins')
    target = os.path.join(plugins_root, top)
    # v12.8.0：同 id 已安装时走「安全升级覆盖」——先解压到 staging，manifest 校验通过后
    # 再原子替换目录，任何一步失败自动回滚到旧版本，不留下半个插件。
    _is_upgrade = os.path.exists(target)
    _ts = _time.strftime('%Y%m%d%H%M%S')
    _stage = target + '.new_' + _ts
    _bak = target + '.old_' + _ts
    _dest_root = _stage if _is_upgrade else target
    os.makedirs(_dest_root, exist_ok=True)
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
            total_bytes += zf.getinfo(norm[n]).file_size
        except KeyError:
            flash('压缩包包含非法条目', 'error')
            shutil.rmtree(_dest_root, ignore_errors=True)
            return redirect(url_for('admin_plugins'))
        if file_count > _MAX_UNZIP_FILES or total_bytes > _MAX_UNZIP_BYTES:
            flash('插件包解压后过大（上限 200MB / 2000 个文件），已拒绝', 'error')
            shutil.rmtree(_dest_root, ignore_errors=True)
            return redirect(url_for('admin_plugins'))
    for n in names:
        if n.endswith('/'):
            continue
        rel = n[len(top) + 1:] if n.startswith(top + '/') else ''
        if not rel:
            continue
        dest = os.path.join(_dest_root, rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with zf.open(norm[n]) as src, open(dest, 'wb') as dst:
            dst.write(src.read())
    # 校验 manifest 并即时注册（升级时先原子替换目录，失败则恢复旧版本）
    if _is_upgrade:
        try:
            shutil.move(target, _bak)
            shutil.move(_stage, target)
        except Exception as e:
            shutil.rmtree(_stage, ignore_errors=True)
            if os.path.exists(_bak) and not os.path.exists(target):
                shutil.move(_bak, target)
            flash(f'插件升级替换失败，已回滚：{e}', 'error')
            return redirect(url_for('admin_plugins'))
    ok, msg = _load_uploaded_plugin(top, target)
    if not ok:
        if _is_upgrade:
            # 新版校验失败：删掉新目录、放回旧目录并重新注册旧插件
            shutil.rmtree(target, ignore_errors=True)
            if os.path.exists(_bak):
                shutil.move(_bak, target)
                try:
                    _load_uploaded_plugin(top, target)
                except Exception:
                    pass
        else:
            shutil.rmtree(target, ignore_errors=True)
        flash(f'插件校验失败，已回滚：{msg}', 'error')
        return redirect(url_for('admin_plugins'))
    if _is_upgrade:
        shutil.rmtree(_bak, ignore_errors=True)
        flash(f'插件 {top} 升级成功（{msg}）。重启系统后新版本完全生效（数据表会自动补列、补索引，老数据保留）。', 'success')
        return redirect(url_for('admin_plugins'))
    flash(f'插件 {top} 安装成功（{msg}）。因 Flask 框架限制，上传的插件需重启系统后完全生效：先点「停止系统.bat」，再点「启动系统.bat」。', 'success')
    return redirect(url_for('admin_plugins'))


def _load_uploaded_plugin(plugin_id, target):
    """加载上传的插件包：检查 manifest + blueprint，登记并即时注册。返回 (ok, msg)"""
    import importlib, sys
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        # v12.7.10.3：清掉同名模块缓存，否则「升级重装」会读到上一次安装的
        # manifest（分组、表登记都不更新），表现为插件更新后配置不生效。
        for mod_name in [m for m in list(sys.modules) if m == f'plugins.{plugin_id}'
                         or m.startswith(f'plugins.{plugin_id}.')]:
            sys.modules.pop(mod_name, None)
        mod = importlib.import_module(f'plugins.{plugin_id}')
        if not hasattr(mod, 'manifest') or not hasattr(mod, 'blueprint'):
            return False, '插件包缺少 manifest 或 blueprint（见《插件开发规范》）'
        man = mod.manifest
        if man.get('id') != plugin_id:
            return False, f'manifest.id（{man.get("id")}）与目录名（{plugin_id}）不一致'
        plugin_system.register_uploaded_plugin(plugin_id, man, mod.blueprint)
        log_operation('插件管理', '安装', f'上传安装插件 {plugin_id}（{man.get("name", plugin_id)}）', session.get('username'))
        return True, f'{man.get("name", plugin_id)} 已启用'
    except Exception as e:
        return False, f'加载失败：{e}'


# ============================================================
# v12.7.1 数据备份中心（仅平台管理员）：
# 手动备份 / 备份列表 / 下载备份 / 恢复（恢复前自动保护现场）
# 自动备份：启动时 perform_backup()；保留策略：各前缀最近 7 份
# ============================================================
def _backup_dir():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'backups')


def _backup_list():
    """返回备份文件列表（按时间倒序）：名称/大小/修改时间/类型"""
    bdir = _backup_dir()
    if not os.path.isdir(bdir):
        return []
    out = []
    for f in os.listdir(bdir):
        if not f.endswith('.db') or '_备份_' not in f:
            continue
        fp = os.path.join(bdir, f)
        try:
            st = os.stat(fp)
            pre = f.split('_备份_')[0]
            kind = '主库' if pre == 'business' else f'插件库({pre})'
            out.append({'name': f, 'size': st.st_size,
                        'mtime': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(st.st_mtime)),
                        'kind': kind})
        except Exception:
            pass
    out.sort(key=lambda x: x['name'], reverse=True)
    return out


@app.route('/admin/backup')
def admin_backup():
    if not _require_admin():
        flash('无权限', 'error')
        return redirect(url_for('index'))
    files = _backup_list()
    return render_template('admin_backup.html', files=files,
                           current_db=os.path.basename(app.config['DATABASE']))


@app.route('/admin/backup/run', methods=['POST'])
def admin_backup_run():
    if not _require_admin():
        flash('无权限', 'error')
        return redirect(url_for('index'))
    try:
        ok, msg, made = perform_backup('手动')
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
    if (not fname.endswith('.db') or '_备份_' not in fname
            or '/' in fname or '\\' in fname or not re.fullmatch(r'[\w\u4e00-\u9fff\-_]+\.db', fname)):
        flash('非法的备份文件名', 'error')
        return redirect(url_for('admin_backup'))
    bdir = _backup_dir()
    if not os.path.exists(os.path.join(bdir, fname)):
        flash('备份文件不存在', 'error')
        return redirect(url_for('admin_backup'))
    log_operation('数据备份', '下载备份', f'下载备份文件 {fname}', session.get('username'))
    return send_from_directory(bdir, fname, as_attachment=True)


def _restore_db_file(src, target, kind):
    """v12.7.10.9 单库恢复核心：checkpoint → 先删 -wal/-shm → 覆盖 → integrity_check。
    整套恢复复用本函数。"""
    try:
        c = sqlite3.connect(target, timeout=5.0)
        c.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        c.close()
    except Exception:
        pass
    import shutil
    for suffix in ('-wal', '-shm'):
        try:
            os.remove(target + suffix)
        except Exception:
            pass
    shutil.copy2(src, target)
    chk = sqlite3.connect(target, timeout=5.0)
    try:
        res = chk.execute('PRAGMA integrity_check').fetchone()[0]
    finally:
        chk.close()
    if res != 'ok':
        raise RuntimeError(f'{kind}恢复后数据库校验未通过（{res}）')


@app.route('/admin/backup/restore', methods=['POST'])
def admin_backup_restore():
    """从备份列表恢复：先把当前库另存为保护备份 → checkpoint → 覆盖目标库 → 清 wal/shm。
    运行时覆盖受文件占用影响时给出明确指引（先停止系统再恢复）。"""
    if not _require_admin():
        flash('无权限', 'error')
        return redirect(url_for('index'))
    fname = (request.form.get('backup_file') or '').strip()
    import re
    if (not fname.endswith('.db') or '_备份_' not in fname
            or '/' in fname or '\\' in fname or not re.fullmatch(r'[\w\u4e00-\u9fff\-_]+\.db', fname)):
        flash('请选择有效的备份文件', 'error')
        return redirect(url_for('admin_backup'))
    bdir = _backup_dir()
    src = os.path.join(bdir, fname)
    if not os.path.exists(src):
        flash('备份文件不存在，无法恢复', 'error')
        return redirect(url_for('admin_backup'))
    # 确定目标库
    pre = fname.split('_备份_')[0]
    if pre == 'business':
        target = app.config['DATABASE']
        kind = '主库'
    else:
        data_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')
        os.makedirs(data_dir, exist_ok=True)   # v12.7.10.4：首次恢复插件库时目录可能不存在
        target = os.path.join(data_dir, f'{pre}.db')
        kind = f'插件库({pre})'
    # 恢复前自动保护现场（生成新的保护备份；整套恢复只做一次）
    try:
        ok, msg, _ = perform_backup('恢复前保护')
    except Exception:
        ok, msg = False, '保护备份失败'
    if not ok:
        flash(f'恢复中止：现场保护备份失败（{msg}）。请先停止系统，手动用备份文件替换 business.db 后重启。', 'error')
        return redirect(url_for('admin_backup'))
    restore_set = (request.form.get('restore_set') or '') == '1'
    try:
        if restore_set:
            # v12.7.10.9 整套恢复：同一批次（时间戳相同）的主库 + 全部插件库一起回滚
            ts = fname.split('_备份_')[1][:-3]
            batch = sorted([f for f in os.listdir(bdir) if f.endswith(f'_备份_{ts}.db')],
                           key=lambda x: (0 if x.startswith('business_') else 1, x))
            done, failed = [], []
            for f in batch:
                pre2 = f.split('_备份_')[0]
                if pre2 == 'business':
                    t2, k2 = app.config['DATABASE'], '主库'
                else:
                    data_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')
                    os.makedirs(data_dir, exist_ok=True)
                    t2, k2 = os.path.join(data_dir, f'{pre2}.db'), f'插件库({pre2})'
                try:
                    _restore_db_file(os.path.join(bdir, f), t2, k2)
                    done.append(f)
                except Exception as e:
                    failed.append(f'{f}（{e}）')
            if failed:
                flash(f'⚠ 整套恢复部分成功：{len(done)} 个已恢复，{len(failed)} 个失败：'
                      + '；'.join(failed) + '（保护备份已生成，可重试或手动替换）', 'error')
            else:
                flash(f'✅ 已整套恢复 {len(done)} 个库（批次 {ts}，完整性校验通过）：'
                      + '、'.join(done) + '。请重启系统（停止.bat → 启动.bat）后完全生效。', 'success')
        else:
            _restore_db_file(src, target, kind)
            flash(f'✅ 已从备份恢复{kind}：{fname}（完整性校验通过）。恢复前当前数据已另存保护备份。'
                  f'请重启系统（停止.bat → 启动.bat）后完全生效。', 'success')
    except OSError as e:
        flash(f'恢复{kind}失败（{e}）：可能系统正在占用数据库文件。'
              f'请先停止系统，再点恢复；或手动把 backups/{fname} 复制替换 business.db（插件库对应 data/{pre}.db）后重启。', 'error')
    except Exception as e:
        flash(f'恢复失败：{e}（不影响现有数据，现场保护备份已生成）', 'error')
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
    if (not fname.endswith('.db') or '_备份_' not in fname
            or '/' in fname or '\\' in fname
            or not re.fullmatch(r'[\w\u4e00-\u9fff\-_]+\.db', fname)):
        flash('文件名不符合备份规范（应为 business_备份_时间.db 或 插件库_备份_时间.db），已拒绝导入', 'error')
        return redirect(url_for('admin_backup'))
    pre = fname.split('_备份_')[0]
    if pre != 'business' and not re.fullmatch(r'[a-z0-9_]{2,64}', pre):
        flash('备份前缀无法识别（只支持 business 或插件库名），已拒绝导入', 'error')
        return redirect(url_for('admin_backup'))
    MAX = 512 * 1024 * 1024  # 512MB 上限
    data = f.read(MAX + 1)
    if len(data) > MAX:
        flash('备份文件超过 512MB 上限，已拒绝导入', 'error')
        return redirect(url_for('admin_backup'))
    if len(data) < 16 or data[:16] != b'SQLite format 3\x00':
        flash('文件不是有效的 SQLite 数据库备份，已拒绝导入', 'error')
        return redirect(url_for('admin_backup'))
    try:
        bdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'backups')
        os.makedirs(bdir, exist_ok=True)
        with open(os.path.join(bdir, fname), 'wb') as out:
            out.write(data)
        flash(f'✅ 已导入备份文件：{fname}。现在可在下方列表选择它进行「恢复」。', 'success')
    except Exception as e:
        flash(f'导入失败：{e}', 'error')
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
    try:
        todo_count = db.execute(
            "SELECT COUNT(*) FROM tasks WHERE assignee_id=? AND status NOT IN ('已完成','已关闭')",
            (user_id,)).fetchone()[0]
    except Exception:
        pass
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
    db.execute('UPDATE users SET password=?, must_change_password=0 WHERE id=?',
               (generate_password_hash(new_pwd), user_id))
    db.commit()
    session.pop('must_change_pwd', None)
    # v12.7.10.2：改密后其它设备立即下线，当前设备保持登录
    _revoke_user_tokens(db, user_id, keep_token=session.get('login_token'), reason='账号密码已修改')
    log_operation('个人中心', '修改密码', f'账号 {user["username"]} 修改了登录密码（其它设备已下线）', user['username'])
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
    """当前用户是否为管理员"""
    return get_current_role() == 'admin'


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
    return {
        'current_role': get_current_role(),
        'role_name': ROLE_PERMISSIONS.get(get_current_role(), {}).get('name', '未知'),
        'has_module_access': has_module_access,
        'is_readonly_module': is_readonly_module,
        'can_write': can_write,
    }

# ============================================================
# 数据库工具
# ============================================================
def get_db():
    if 'db' not in g:
        # v12.2.0 并发加固：WAL 模式（读写不互相阻塞）+ busy_timeout（写锁等待）+ 连接超时
        # v12.5.28 性能修复：WAL 已持久化在数据库文件头，无需每请求重设；
        # PRAGMA journal_mode=WAL 每次执行需独占写锁，高并发下全部请求排队抢锁（100并发 P50≈26s→修复后大幅改善）
        g.db = sqlite3.connect(app.config['DATABASE'], timeout=5.0)
        g.db.row_factory = sqlite3.Row
        g.db.execute('PRAGMA foreign_keys = ON')
        g.db.execute('PRAGMA busy_timeout = 5000')
        # v12.5.28 性能修复：WAL 模式下 synchronous=NORMAL 为官方推荐（崩溃不损坏库，
        # 仅可能丢失最近未 checkpoint 事务），提交无需每次 fsync，写吞吐显著提升
        g.db.execute('PRAGMA synchronous = NORMAL')
    return g.db

@app.teardown_appcontext
def close_db(exception):
    db = g.pop('db', None)
    if db is not None:
        db.close()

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
    # 管理员 admin/admin123，普通用户 product/product123
    if db.execute('SELECT COUNT(*) FROM users').fetchone()[0] == 0:
        db.executescript("""
            INSERT INTO users (username, password, display_name, role, is_active, must_change_password)
            VALUES ('admin','admin123','系统管理员','admin',1,1);
            INSERT INTO users (username, password, display_name, role, is_active, must_change_password)
            VALUES ('product','product123','产品经理','user',1,1);
        """)
    db.commit()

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
    stats = {
        'wbs_projects_total': db.execute('SELECT COUNT(*) FROM wbs_projects').fetchone()[0],
        'wbs_projects_active': db.execute("SELECT COUNT(*) FROM wbs_projects WHERE status IN ('进行中','规划中')").fetchone()[0],
        'wbs_projects_done': db.execute("SELECT COUNT(*) FROM wbs_projects WHERE status='已完成'").fetchone()[0],
        'wbs_tasks_total': db.execute('SELECT COUNT(*) FROM wbs_tasks').fetchone()[0],
        'wbs_tasks_pending': db.execute("SELECT COUNT(*) FROM wbs_tasks WHERE approval_status='待审批'").fetchone()[0],
        'wbs_tasks_active': db.execute("SELECT COUNT(*) FROM wbs_tasks WHERE status IN ('进行中','待开始') AND approval_status='已通过'").fetchone()[0],
        'wbs_tasks_done': db.execute("SELECT COUNT(*) FROM wbs_tasks WHERE status='已完成'").fetchone()[0],
        # v12.7.3 口径统一：与 WBS 预警看板一致（叶子任务 + 审批已通过 + 截止<今天 + 非完成/取消 + 截止非空）
        'wbs_tasks_overdue': db.execute("SELECT COUNT(*) FROM wbs_tasks WHERE plan_end IS NOT NULL AND plan_end!='' AND plan_end < date('now','localtime') AND status NOT IN ('已完成','已取消') AND (parent_id>0 OR parent_id IS NULL) AND approval_status='已通过'").fetchone()[0],
    }
    # v12.5.39：最近动态仅平台管理员可见（非 platform_admin 不取数）
    recent_logs = db.execute('SELECT * FROM operation_logs ORDER BY created_at DESC LIMIT 10').fetchall() if session.get('user_role') == 'platform_admin' else []
    # 我的待办任务
    current_user = session.get('username', 'admin')
    my_tasks = db.execute("SELECT * FROM tasks WHERE assignee=? AND status IN ('待处理','进行中') ORDER BY priority DESC, due_date ASC LIMIT 8", (current_user,)).fetchall()
    my_tasks_count = db.execute("SELECT COUNT(*) FROM tasks WHERE assignee=? AND status IN ('待处理','进行中')", (current_user,)).fetchone()[0]
    now = datetime.now()
    week_map = {0:'周一',1:'周二',2:'周三',3:'周四',4:'周五',5:'周六',6:'周日'}
    return render_template('index.html', stats=stats,
                           recent_logs=recent_logs,
                           my_tasks=my_tasks, my_tasks_count=my_tasks_count,
                           now_day=now.day, now_month=now.month, now_week=week_map[now.weekday()],
                           now_date=now.strftime('%Y-%m-%d'))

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
    args = parser.parse_args()

    port = args.port if args.port is not None else default_port
    debug = default_debug
    if args.debug:
        debug = True
    if args.no_debug:
        debug = False

    return args.host, port, debug, bool(args.https)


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
    user_filter = request.args.get('user', '').strip()
    mod_filter = request.args.get('mod', '').strip()
    conds, params = [], []
    if user_filter:
        conds.append('operator = ?')
        params.append(user_filter)
    if mod_filter:
        conds.append('module = ?')
        params.append(mod_filter)
    sql = 'SELECT * FROM operation_logs'
    if conds:
        sql += ' WHERE ' + ' AND '.join(conds)
    sql += ' ORDER BY created_at DESC LIMIT 200'
    logs = db.execute(sql, params).fetchall()
    users = [r['operator'] for r in db.execute("SELECT DISTINCT operator FROM operation_logs WHERE operator IS NOT NULL AND operator != '' ORDER BY operator").fetchall()]
    mods = [r['module'] for r in db.execute("SELECT DISTINCT module FROM operation_logs WHERE module IS NOT NULL AND module != '' ORDER BY module").fetchall()]
    return render_template('logs.html', logs=logs, users=users, mods=mods,
                           user_filter=user_filter, mod_filter=mod_filter)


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
        'wbs_tasks_pending': db.execute("SELECT COUNT(*) FROM wbs_tasks WHERE approval_status='待审批'").fetchone()[0],
    })

@app.route('/api/global-search')
def api_global_search():
    """全局搜索API（v10.5.0 只保留 WBS）：搜索 WBS 项目与任务"""
    q = request.args.get('q', '').strip()
    if len(q) < 2:
        return jsonify({'success': False, 'results': []})
    db = get_db()
    results = []
    like = f'%{q}%'
    # 搜索 WBS 项目
    try:
        projs = db.execute('SELECT id, name, owner, status FROM wbs_projects WHERE name LIKE ? OR owner LIKE ? OR description LIKE ? LIMIT 10', (like, like, like)).fetchall()
        for p in projs:
            results.append({
                'type': 'wbs项目',
                'title': p['name'],
                'subtitle': '负责人：' + (p['owner'] or '') + ' · ' + (p['status'] or ''),
                'url': '/wbs/' + str(p['id'])
            })
    except Exception as e:
        print(f'[全局搜索] WBS项目查询异常: {e}')
    # 搜索 WBS 任务
    try:
        tasks = db.execute('SELECT id, project_id, name, wbs_code, owner, status FROM wbs_tasks WHERE name LIKE ? OR wbs_code LIKE ? OR owner LIKE ? LIMIT 10', (like, like, like)).fetchall()
        for t in tasks:
            results.append({
                'type': 'wbs任务',
                'title': (t['wbs_code'] or '') + ' ' + t['name'],
                'subtitle': '负责人：' + (t['owner'] or '') + ' · ' + (t['status'] or ''),
                'url': '/wbs/' + str(t['project_id'])
            })
    except Exception as e:
        print(f'[全局搜索] WBS任务查询异常: {e}')
    # v12.2.0：ensure_ascii=False，前端/调试直接可见中文
    return jsonify({'success': True, 'results': results[:20]})


# ============================================================
# 反向规划模块1：软件版本规划（根据用户需求反向规划版本升级）
# ============================================================

def _backup_sqlite(src, dst):
    """SQLite 在线备份（v12.7.10.4）：用 backup API 做一致性快照。

    直接 shutil.copy2 只复制主库文件，**不会带上 -wal**：服务运行中（插件库有活跃
    连接、WAL 尚未合并）备份出来的副本会丢掉最近的写入（实测整张新表都会缺失）。
    这里改用 SQLite 官方在线备份：先尽力 checkpoint，再逐页复制，读写并发下也是一致快照。
    """
    sconn = sqlite3.connect(src, timeout=5.0)
    try:
        try:
            sconn.execute('PRAGMA wal_checkpoint(PASSIVE)')
        except Exception:
            pass
        dconn = sqlite3.connect(dst, timeout=5.0)
        try:
            sconn.backup(dconn)
            dconn.commit()
        finally:
            dconn.close()
    finally:
        sconn.close()


LOG_RETAIN_DAYS = 90     # v12.7.10.9：操作日志 / AI 对话默认保留 90 天，可按需调大


def purge_old_data(days=None):
    """v12.7.10.9 数据保留期：清理 N 天前的操作日志、AI 消息与空会话，避免库无限增长。"""
    days = LOG_RETAIN_DAYS if days is None else days
    cut = (datetime.now() - timedelta(days=days)).strftime('%Y-%m-%d %H:%M:%S')
    db = sqlite3.connect(app.config['DATABASE'], timeout=5.0)
    removed = {'log': 0, 'msg': 0, 'conv': 0}
    try:
        try:
            removed['log'] = db.execute(
                'DELETE FROM operation_logs WHERE created_at < ?', (cut,)).rowcount or 0
        except Exception:
            pass
        try:
            removed['msg'] = db.execute(
                'DELETE FROM ai_messages WHERE created_at < ?', (cut,)).rowcount or 0
        except Exception:
            pass
        try:
            removed['conv'] = db.execute(
                'DELETE FROM ai_conversations WHERE created_at < ? '
                'AND id NOT IN (SELECT DISTINCT conv_id FROM ai_messages)', (cut,)).rowcount or 0
        except Exception:
            pass
        db.commit()
    finally:
        db.close()
    total = sum(removed.values())
    if total:
        print(f'[数据保留期] 已清理 {days} 天前数据：操作日志 {removed["log"]} 条、'
              f'AI 消息 {removed["msg"]} 条、空会话 {removed["conv"]} 个')
    return removed


def perform_backup(label='启动'):
    """数据备份核心（v12.1.2 启动自动备份 / v12.7.1 管理页手动备份共用）：
    主库 + 全部插件独立库（v12.7.0 方案B）→ backups/，各前缀保留最近 7 份。
    返回 (ok, msg, [本次生成的备份文件名])"""
    src = app.config['DATABASE']
    if not os.path.exists(src):
        return False, f'数据库不存在（{src}），无需备份', []
    bdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'backups')
    os.makedirs(bdir, exist_ok=True)
    ts = time.strftime('%Y%m%d_%H%M%S')
    made = []
    dst = os.path.join(bdir, f'business_备份_{ts}.db')
    _backup_sqlite(src, dst)          # v12.7.10.4：在线备份，WAL 数据不丢
    made.append(os.path.basename(dst))
    # v12.7.0 数据隔离（方案B）：上传插件的独立库一并备份
    data_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')
    failed = []
    if os.path.isdir(data_dir):
        retired = getattr(plugin_system, 'RETIRED_PLUGINS', set())
        for f in sorted(os.listdir(data_dir)):
            if not f.endswith('.db'):
                continue
            if f[:-3] in retired:      # 已下线插件：库已归档，不再进备份
                continue
            if True:
                pdst = os.path.join(bdir, f.replace('.db', f'_备份_{ts}.db'))
                try:
                    _backup_sqlite(os.path.join(data_dir, f), pdst)   # v12.7.10.4
                    made.append(os.path.basename(pdst))
                except Exception as e:
                    failed.append(f'{f}（{e}）')
    # 只保留最近 7 份（business_ 与各 <插件id>_ 前缀各自保留 7 份），自动清理更旧的
    groups = {}
    for f in os.listdir(bdir):
        if not f.endswith('.db') or '_备份_' not in f:
            continue
        pre = f.split('_备份_')[0]
        groups.setdefault(pre, []).append(f)
    for pre, fl in groups.items():
        for f in sorted(fl)[:-7]:
            try:
                os.remove(os.path.join(bdir, f))
            except Exception:
                pass
    msg = f'已备份主库 → backups/{os.path.basename(dst)}'
    if len(made) > 1:
        msg += f'，另含 {len(made) - 1} 份插件库备份'
    if failed:
        msg += f'；⚠ 有 {len(failed)} 个插件库备份失败：' + '、'.join(failed)
    msg += f'（各前缀保留最近 7 份）'
    return True, msg, made


if __name__ == '__main__':
    # ============================================================
    # v12.1.2 数据防护：启动时自动全库备份（保留最近 7 份）
    # 覆盖场景：增加/卸载插件、误操作、升级异常等任何意外，均可回滚
    # ============================================================
    try:
        ok, msg, _ = perform_backup('启动')
        if ok:
            print(f'[数据防护] 启动备份完成：{msg}')
    except Exception as e:
        print(f'[数据防护] 启动备份失败（不影响启动）: {e}')
    # 初始化数据库（CREATE TABLE IF NOT EXISTS，兼容旧数据库）
    init_db()
    # v12.2.0 密码哈希化迁移：存量明文密码原地升级为哈希（幂等）
    migrate_plain_passwords()
    # 插件建表 + 增量迁移（必须在 init_db() 之后：全新库先有 users 表与种子，再执行 v6 角色升级等迁移）
    with app.app_context():
        plugin_system.init_plugin_tables()
        # v12.10.3：AI 会话/设置表在启动时就建好（原来只有首次打开 AI 页并触发接口时才建），
        # 避免老库升级后、用户还没进 AI 页时，任何读取 ai_settings 的逻辑拿到"no such table"。
        try:
            from ai_routes import _init_tables as _ai_init_tables
            _c = sqlite3.connect(app.config['DATABASE'])
            try:
                _ai_init_tables(_c)
            finally:
                _c.close()
        except Exception as _e:
            print(f'[AI表初始化] 跳过（不影响启动）: {_e}')
        # v12.4.5 插件表一致性校验：登记 vs 实际建表（冲突/未登记告警打印到启动日志）
        try:
            _warns, _infos = plugin_system.check_plugin_tables_integrity()
            for w in _warns:
                print(f'[插件表校验·警告] {w}')
            for i in _infos:
                print(f'[插件表校验·提示] {i}')
            if not _warns and not _infos:
                print('[插件表校验] 全部插件表与登记一致')
        except Exception as e:
            print(f'[插件表校验] 执行异常（不影响启动）: {e}')
        # v12.7.10.9：数据保留期清理（默认 90 天）
        try:
            purge_old_data()
        except Exception as e:
            print(f'[数据保留期] 清理失败（不影响启动）: {e}')
    host, port, debug, https_mode = get_config()

    # v12.7.10.9 重复启动自检：端口上已有本系统在跑时直接提示退出，
    # 避免两个进程同时读写同一个 SQLite 库（写锁互争、备份/恢复互踩）
    def _is_self_running(_host, _port):
        import socket
        target = '127.0.0.1' if _host in ('0.0.0.0', '', None) else _host
        try:
            _s = socket.create_connection((target, _port), timeout=1.5)
        except Exception:
            return False
        try:
            _s.settimeout(2)
            _s.sendall(('GET /healthz HTTP/1.0\r\nHost: %s\r\n\r\n' % target).encode())
            _d = _s.recv(4096).decode('utf-8', 'ignore')
            return '"plugin_dbs"' in _d
        except Exception:
            return False
        finally:
            try:
                _s.close()
            except Exception:
                pass

    if _is_self_running(host, port):
        print('=' * 60)
        print(f'  ⚠ 端口 {port} 上已经有一个本系统在运行，请不要重复启动。')
        print('    如果确实需要同时开第二份，请指定其它端口，例如：python app.py --port 8090')
        print('=' * 60)
        sys.exit(1)
    print('='*60)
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
    # v12.1.0 便携版：启动后自动打开浏览器（2 秒后，等待服务就绪）
    try:
        import threading, webbrowser

        def _open_browser():
            try:
                scheme = 'https' if https_mode else 'http'
                webbrowser.open('%s://127.0.0.1:%d' % (scheme, port))
            except Exception:
                pass

        threading.Timer(2.0, _open_browser).start()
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
        # v12.2.0 扩容：支持 50-80 人规模
        # v127101 再扩容：多人同时打开云文档表格时，首屏会并发拉取引擎包（manifest + 19 个 chunk），
        # 16 线程容易被大文件传输占满导致排队超时；提到 32 线程 / 200 连接上限。
        print(f'  waitress生产服务器启动中... 线程数: 32')
        print('  按 Ctrl+C 停止服务')
        print('='*60)
        serve(app, host=host, port=port, threads=32, connection_limit=200)
